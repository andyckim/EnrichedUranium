"""
Append-only error-event log.

Every error returned by /api/explain (validation rules) and /api/explain-product-error
(CPQ product rules) is recorded here as `{org_id, rule_name, object_type, kind,
salesforce_user_id, record_id, error_message, timestamp}`. Drives the admin dashboard's
aggregations: top-rules, top-users, per-rule time-series.

Writes are fire-and-forget on a small thread pool — never block the explain hot path.
Reads use MongoDB aggregation pipelines, scoped per org.

TTL-purged after 90 days via an index on `timestamp` so the collection stays bounded
without a cron job.
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from quopilot.storage.db import get_error_events

log = logging.getLogger("quopilot.storage.events")

# A pair of background workers is enough — writes are a single insert each, and
# the executor's queue absorbs short bursts without spinning up new threads per
# error. Pool persists for the process lifetime.
_event_executor = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix='event-writer',
)

_TTL_SECONDS = 90 * 24 * 60 * 60  # 90 days

# Which describer produced a branch's text. Anything else is normalized to None
# rather than stored verbatim - a typo'd value would silently skew the
# fallback-rate denominator instead of failing visibly.
_BRANCH_SOURCES = frozenset({"deterministic", "llm"})


# ── Indexes ──

def ensure_error_event_indexes():
    """Create indexes for the error_events collection. Idempotent — Mongo's
    create_index is a no-op if the index already exists with matching spec.

    TTL is enforced by a single-field index on `timestamp` with expireAfterSeconds.
    Composite indexes back the dashboard aggregations: each query filters on
    org_id + a time range, optionally narrowed by rule_name or salesforce_user_id.
    """
    coll = get_error_events()
    coll.create_index("timestamp", expireAfterSeconds=_TTL_SECONDS)
    coll.create_index([("org_id", 1), ("timestamp", -1)])
    coll.create_index([("org_id", 1), ("rule_name", 1), ("timestamp", -1)])
    coll.create_index([("org_id", 1), ("salesforce_user_id", 1), ("timestamp", -1)])
    # Multikey index for (rule, branch_index) aggregations. Mongo unwraps the
    # array under the hood; a single index entry is created per element of
    # `branches`, which is what the $unwind aggregation traverses.
    coll.create_index([("org_id", 1), ("rule_name", 1), ("branches.index", 1), ("timestamp", -1)])
    log.debug("Ensured error_events indexes (TTL %ds)", _TTL_SECONDS)


# ── Writes ──

def record_error_event(*, org_id, rule_name, kind, object_type=None,
                       salesforce_user_id=None, record_id=None, error_message=None,
                       branches=None):
    """Fire-and-forget insert into error_events.

    No-ops without an org_id — events without an org are not attributable to any
    customer's dashboard, and recording them would just bloat the collection.

    `branches` is an optional list of {index, description, source} dicts
    identifying the OR-branches that fired for this error. Branch identity is
    the integer index (position in flatten_or(ast)); description is a
    point-in-time snapshot for display only. Aggregations group by
    (rule_name, branches.index) — never by description, which is
    non-deterministic across LLM rewrites.

    `source` is 'deterministic' | 'llm' (or absent - older callers omit it) and
    records which describer produced this branch's text. Captured here, at the
    response site, it survives every cache layer, so top_branches can report the
    exact per-branch LLM-fallback rate. It is a RATE signal only: the reason a
    fallback happened belongs to the llm_fallback_events log.

    Returns immediately; the actual MongoDB insert runs on a background thread.
    Any pymongo exception is logged at WARNING and swallowed — a write failure
    must never propagate into the explain response path.
    """
    if not org_id or not rule_name:
        return

    # Defensively normalize branches: drop entries without an integer index, cap
    # description length so a runaway LLM output can't bloat the document, and
    # none-out an unrecognized `source` so the fallback-rate aggregation can
    # only ever divide known values.
    normalized_branches = []
    for b in (branches or []):
        idx = b.get("index") if isinstance(b, dict) else None
        if not isinstance(idx, int):
            continue
        desc = (b.get("description") or "")[:500] or None
        src = b.get("source")
        if src not in _BRANCH_SOURCES:
            src = None
        normalized_branches.append({"index": idx, "description": desc, "source": src})

    doc = {
        "org_id": org_id,
        "rule_name": rule_name,
        "kind": kind,  # 'validation' | 'product'
        "object_type": object_type,
        "salesforce_user_id": salesforce_user_id,
        "record_id": record_id,
        # Keep error_message bounded — it can be long when SF concatenates multiple messages.
        "error_message": (error_message or "")[:1000] or None,
        "branches": normalized_branches if normalized_branches else None,
        "timestamp": datetime.now(timezone.utc),
    }
    _event_executor.submit(_write_event, doc)


def _write_event(doc):
    try:
        get_error_events().insert_one(doc)
    except Exception as e:
        log.warning("Failed to record error event (rule=%s, org=%s): %s",
                    doc.get("rule_name"), doc.get("org_id"), e)


# ── Reads (aggregations) ──

def _since(days):
    """Return the cutoff datetime for queries with a `days` window."""
    return datetime.now(timezone.utc) - timedelta(days=int(days))


def top_rules(org_id, days=30, limit=20):
    """Rules ordered by event count over the window, with distinct-rep count.

    Returns: [{rule_name, count, unique_users, last_seen}, ...]
    """
    if not org_id:
        return []
    pipeline = [
        {"$match": {"org_id": org_id, "timestamp": {"$gte": _since(days)}}},
        {"$group": {
            "_id": "$rule_name",
            "count": {"$sum": 1},
            "unique_users": {"$addToSet": "$salesforce_user_id"},
            "last_seen": {"$max": "$timestamp"},
        }},
        {"$project": {
            "_id": 0,
            "rule_name": "$_id",
            "count": 1,
            "unique_users": {"$size": {"$setDifference": ["$unique_users", [None]]}},
            "last_seen": 1,
        }},
        {"$sort": {"count": -1}},
        {"$limit": int(limit)},
    ]
    return list(get_error_events().aggregate(pipeline))


def top_users(org_id, days=30, limit=20):
    """Reps ordered by error count over the window, with distinct-rule count.

    Hydrates the username/display_name/email from the users collection so the
    dashboard can show humans, not opaque IDs.

    Returns: [{salesforce_user_id, count, unique_rules, last_seen, display_name, email}, ...]
    """
    if not org_id:
        return []
    pipeline = [
        {"$match": {
            "org_id": org_id,
            "timestamp": {"$gte": _since(days)},
            "salesforce_user_id": {"$ne": None},
        }},
        {"$group": {
            "_id": "$salesforce_user_id",
            "count": {"$sum": 1},
            "unique_rules": {"$addToSet": "$rule_name"},
            "last_seen": {"$max": "$timestamp"},
        }},
        {"$project": {
            "_id": 0,
            "salesforce_user_id": "$_id",
            "count": 1,
            "unique_rules": {"$size": "$unique_rules"},
            "last_seen": 1,
        }},
        {"$sort": {"count": -1}},
        {"$limit": int(limit)},
    ]
    rows = list(get_error_events().aggregate(pipeline))

    if rows:
        from quopilot.storage.db import get_users
        sf_ids = [r["salesforce_user_id"] for r in rows]
        user_lookup = {
            u["salesforce_id"]: u
            for u in get_users().find(
                {"salesforce_id": {"$in": sf_ids}},
                {"salesforce_id": 1, "username": 1, "display_name": 1, "email": 1},
            )
        }
        for r in rows:
            u = user_lookup.get(r["salesforce_user_id"]) or {}
            r["display_name"] = u.get("display_name") or u.get("username")
            r["email"] = u.get("email")

    return rows


def top_branches(org_id, days=30, limit=20):
    """Branches ordered by event count over the window.

    Groups by (rule_name, branch.index) — the stable identity contract.
    Description is selected via $last for display only and must NEVER be
    used as a grouping key (LLM rewrites can vary across runs).

    `llm_count` / `fallback_rate` are the exact per-branch LLM-fallback rate:
    how often this branch's explanation had to come from the LLM rather than
    the deterministic describer. Branches with a high rate are the ones worth
    teaching the describer next; the WHY lives in llm_fallback_events.
    Events written before `source` was captured count as non-LLM (source None),
    which understates the rate over a window spanning the rollout.

    Returns: [{rule_name, branch_index, description, count, unique_users,
               llm_count, fallback_rate, last_seen}, ...]
    """
    if not org_id:
        return []
    pipeline = [
        {"$match": {
            "org_id": org_id,
            "timestamp": {"$gte": _since(days)},
            "branches": {"$ne": None},
        }},
        # One doc per branch fired. Events without a `branches` array are
        # filtered above ($ne None); $unwind on a missing field would drop
        # them anyway, but the explicit match keeps intent clear.
        {"$unwind": "$branches"},
        {"$group": {
            "_id": {"rule": "$rule_name", "index": "$branches.index"},
            "count": {"$sum": 1},
            "unique_users": {"$addToSet": "$salesforce_user_id"},
            "last_seen": {"$max": "$timestamp"},
            # Most recent description we saw — for display only. Two events of
            # the same (rule, index) may carry slightly different descriptions
            # if the LLM rewrote them differently; this picks one to show.
            "description": {"$last": "$branches.description"},
            # Exact fallback numerator: branches whose text the LLM produced.
            "llm_count": {"$sum": {"$cond": [{"$eq": ["$branches.source", "llm"]}, 1, 0]}},
        }},
        {"$project": {
            "_id": 0,
            "rule_name": "$_id.rule",
            "branch_index": "$_id.index",
            "description": 1,
            "count": 1,
            "unique_users": {"$size": {"$setDifference": ["$unique_users", [None]]}},
            "llm_count": 1,
            # $group guarantees count >= 1, but divide defensively - a zero
            # denominator would surface as a Mongo error, not a bad number.
            "fallback_rate": {"$cond": [
                {"$gt": ["$count", 0]},
                {"$divide": ["$llm_count", "$count"]},
                0,
            ]},
            "last_seen": 1,
        }},
        {"$sort": {"count": -1}},
        {"$limit": int(limit)},
    ]
    return list(get_error_events().aggregate(pipeline))


def branch_timeseries(org_id, rule_name, branch_index, days=30):
    """Daily event counts for a single (rule, branch) pair over the window.

    Returns: [{date: 'YYYY-MM-DD', count: int}, ...] in ascending date order.
    """
    if not org_id or not rule_name or not isinstance(branch_index, int):
        return []
    pipeline = [
        {"$match": {
            "org_id": org_id,
            "rule_name": rule_name,
            "timestamp": {"$gte": _since(days)},
            "branches.index": branch_index,
        }},
        # Unwind so we count one row per fire of THIS specific branch, not
        # one per save-failure-that-included-this-branch. Without unwind we'd
        # double-count when two branches of the same rule fire in one event.
        {"$unwind": "$branches"},
        {"$match": {"branches.index": branch_index}},
        {"$group": {
            "_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$timestamp"}},
            "count": {"$sum": 1},
        }},
        {"$project": {"_id": 0, "date": "$_id", "count": 1}},
        {"$sort": {"date": 1}},
    ]
    return list(get_error_events().aggregate(pipeline))


def rule_timeseries(org_id, rule_name, days=30):
    """Daily event counts for a single rule over the window.

    Returns: [{date: 'YYYY-MM-DD', count: int}, ...] in ascending date order.
    Days with zero events are omitted (caller fills gaps if needed).
    """
    if not org_id or not rule_name:
        return []
    pipeline = [
        {"$match": {
            "org_id": org_id,
            "rule_name": rule_name,
            "timestamp": {"$gte": _since(days)},
        }},
        {"$group": {
            "_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$timestamp"}},
            "count": {"$sum": 1},
        }},
        {"$project": {"_id": 0, "date": "$_id", "count": 1}},
        {"$sort": {"date": 1}},
    ]
    return list(get_error_events().aggregate(pipeline))
