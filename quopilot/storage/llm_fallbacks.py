"""
Append-only log of LLM-fallback events — i.e. every place the DETERMINISTIC
formula describer fell short.

One row is written each time `_adequacy_reason` rejects the deterministic
branch description, **whether or not the LLM rewrite then succeeded**. That
trigger is deliberate: keying off "the LLM produced output" would hide the
worst cases (no API key, Anthropic error, unparseable response), where the user
sees the weak deterministic text and we currently learn nothing. Keying off
"determinism was judged inadequate" makes the whole gap visible.

The point is iteration on the deterministic engine: each row answers WHERE it
fell short (rule, branch index, the rejected description, the branch's field
values) and WHY (`reason` + `reason_detail` + `feature`). Aggregating by
(reason, feature) ranks which formula construct to teach the describer next.

Reason taxonomy (first failing criterion wins, evaluated in this order):
  'unsupported_function' — the branch uses a function the describer has no
      good phrasing for (_INADEQUATE_FUNCS: ISCHANGED, PRIORVALUE, NULLVALUE,
      the math family, ...). `feature` = the primary such function.
  'too_deep'             — AST nesting deeper than 2; the describer flattens
      poorly past that. `reason_detail.depth` carries the measured depth.
  'leaked_term'          — the produced text still contains raw technical
      vocabulary (_LEAKED_TERMS, e.g. '__c'). `feature` = the leaked term.
  'missing_fix'          — multi-condition branch for which no actionable fix
      sentence could be derived.

No dedup: one row per occurrence, so a straight count reflects real LLM traffic
(and therefore real cost + real user-visible fallback rate).

Fire-and-forget writer (same pattern as disagreements.py / events.py): a small
thread pool absorbs bursts, exceptions are logged at WARNING and swallowed. The
caller additionally wraps this in its own try/except so a logging failure can
never alter the branch list returned to the user.

TTL: 90 days (config.LLM_FALLBACK_RETENTION_SECONDS).

Privacy: this is a strict subset of what `disagreements` already persists. Only
the values of the fields THIS branch references are ever collected — off-branch
scraped fields (customer name, email, addresses, unrelated custom fields) are
never gathered in the first place. Those collected values then run through
`_redact_fields`, which drops underscore-prefixed request-scope metadata and
`attributes` and applies config.LLM_FALLBACK_FIELD_REDACTION via the shared
quopilot.privacy.mask_record. The description/fix/reason/feature strings
describe the RULE, not the customer, and are truncated.

`eval_capsule` (schema_version 1) is the replay half of the row. `field_values`
alone can't reproduce the evaluation: `_redact_fields` drops every underscore-
prefixed key, so `_prior` (the entire basis of ISCHANGED / PRIORVALUE) and
`_field_types` (which gate the type-aware NULLVALUE / ISNULL paths) are gone,
and `is_new` was never recorded. Since PRIORVALUE and ISCHANGED are among the
most common reasons the describer is rejected in the first place, the largest
stratum of this log was also the least replayable. The capsule closes that gap
for tools/eval without widening the privacy surface: `prior` is branch-scoped
and passes through the SAME mask as `field_values`, and `field_types` carries
Describe SCHEMA names ("Currency", "Picklist"), not customer data.
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from quopilot import config
from quopilot.privacy import mask_record
from quopilot.storage.db import get_llm_fallback_events

log = logging.getLogger("quopilot.storage.llm_fallbacks")

_writer = ThreadPoolExecutor(max_workers=2, thread_name_prefix='llm-fallback-writer')

_MAX_TEXT_LEN = 500

# Bumped whenever the capsule's shape changes. tools/eval reads it to decide
# whether a stored row is replayable by the current extractor.
_EVAL_CAPSULE_SCHEMA_VERSION = 1


def ensure_llm_fallback_indexes():
    """Create indexes for the llm_fallback_events collection. Idempotent."""
    coll = get_llm_fallback_events()
    coll.create_index("timestamp", expireAfterSeconds=config.LLM_FALLBACK_RETENTION_SECONDS)
    # "Which branch of which rule keeps falling back?" — the stable identity.
    coll.create_index([("org_id", 1), ("rule_name", 1), ("branch_index", 1), ("timestamp", -1)])
    # "Which failure mode dominates?" — drives the engine backlog ordering.
    coll.create_index([("org_id", 1), ("reason", 1), ("timestamp", -1)])
    # "Which specific construct (function / leaked term) is the culprit?"
    coll.create_index([("org_id", 1), ("feature", 1), ("timestamp", -1)])
    # Plain recency scan per org.
    coll.create_index([("org_id", 1), ("timestamp", -1)])
    log.debug("Ensured llm_fallback_events indexes (TTL %ds)",
              config.LLM_FALLBACK_RETENTION_SECONDS)


def record_llm_fallback(*, org_id, rule_name, branch_index, reason,
                        reason_detail=None, unsupported_functions=None,
                        rejected_description=None, branch_node=None,
                        record=None, label_map=None, llm_result=None,
                        object_type=None, salesforce_user_id=None,
                        record_id=None, is_new=None):
    """Fire-and-forget insert into llm_fallback_events.

    No-ops without an org_id — same rule as error_events / disagreements: a row
    with no tenant attribution can't be aggregated or acted on.

    The doc is built and redacted on the CALLING thread (so the record dict is
    read while it's still request-scoped and stable), then handed to the pool.

    Args:
        org_id: tenant identifier (required)
        rule_name: the ValidationRule's name
        branch_index: 1-based OR-branch position — the stable identity contract
        reason: the first failing adequacy criterion (see module docstring)
        reason_detail: structured detail dict for that reason
        unsupported_functions: sorted list of matched _INADEQUATE_FUNCS names
        rejected_description: the deterministic text, snapshotted BEFORE any
            LLM rewrite overwrote it
        branch_node: the branch AST — its referenced fields are the ONLY fields
            whose values are collected
        record: the evaluation record (only branch fields are read from it)
        label_map: API name → label, unused for storage but accepted so the
            call site can stay uniform with _llm_explain_branch
        llm_result: the _llm_explain_branch return value (dict or None)
        object_type / salesforce_user_id / record_id: attribution
        is_new: the evaluation's ISNEW flag, stored in eval_capsule so the row
            can be replayed offline. None when the caller didn't supply it.
    """
    if not org_id:
        return

    branch_fields = _branch_fields(branch_node)
    llm_status, llm_description, llm_fix = _llm_outcome(llm_result)

    doc = {
        "org_id": org_id,
        "rule_name": rule_name,
        "branch_index": branch_index,
        "object_type": object_type,
        "reason": reason,
        "reason_detail": reason_detail or {},
        "unsupported_functions": list(unsupported_functions or []),
        "feature": _feature(reason, reason_detail or {}, unsupported_functions or []),
        "rejected_description": _trunc(rejected_description),
        "llm_status": llm_status,
        "llm_description": _trunc(llm_description),
        "llm_fix": _trunc(llm_fix),
        "field_values": _redact_fields(record or {}, branch_fields),
        "eval_capsule": _eval_capsule(record or {}, branch_fields, is_new),
        "salesforce_user_id": salesforce_user_id,
        "record_id": record_id,
        "timestamp": datetime.now(timezone.utc),
    }

    _writer.submit(_write_llm_fallback, doc)


# ── Reads (aggregations) ──
#
# These back the "Where determinism is weak" dashboard panel: the ranked
# backlog of what to teach the deterministic describer next. All three scope to
# one org and one `days` window, mirroring storage/events.py's aggregations.


def _since(days):
    """Return the cutoff datetime for queries with a `days` window."""
    return datetime.now(timezone.utc) - timedelta(days=int(days))


def top_fallback_branches(org_id, days=30, limit=20):
    """Branches ordered by LLM-fallback count over the window.

    THE primary "iterate on determinism" view: each row is one (rule_name,
    branch_index) the describer keeps failing on, with enough context to fix it
    — the rejected deterministic text, why it was rejected, and what the LLM
    said instead (a ready-made target for the deterministic phrasing).

    Grouping is strictly by (rule_name, branch_index), the same stable identity
    contract as events.top_branches — never by description, which varies across
    LLM runs.

    The pipeline groups twice: once by (rule, branch, reason) to get exact
    per-reason counts, then by (rule, branch) to roll those up into a
    distribution. Intermediate rows are sorted by recency before the second
    group so `$last` picks the newest sample of each display-only field.

    Returns: [{rule_name, branch_index, count, unique_users, last_seen,
               rejected_description, reasons: [{reason, count}, ...],
               top_reason, llm_status, llm_description}, ...]
    """
    if not org_id:
        return []
    pipeline = [
        {"$match": {"org_id": org_id, "timestamp": {"$gte": _since(days)}}},
        # Ascending so $last == newest within each group.
        {"$sort": {"timestamp": 1}},
        {"$group": {
            "_id": {"rule": "$rule_name", "index": "$branch_index", "reason": "$reason"},
            "reason_count": {"$sum": 1},
            "users": {"$addToSet": "$salesforce_user_id"},
            "last_seen": {"$max": "$timestamp"},
            # Display-only samples — never grouping keys.
            "rejected_description": {"$last": "$rejected_description"},
            "llm_status": {"$last": "$llm_status"},
            "llm_description": {"$last": "$llm_description"},
        }},
        {"$sort": {"last_seen": 1}},
        {"$group": {
            "_id": {"rule": "$_id.rule", "index": "$_id.index"},
            "count": {"$sum": "$reason_count"},
            "reasons": {"$push": {"reason": "$_id.reason", "count": "$reason_count"}},
            # Array of per-reason user sets; flattened to one set below.
            "user_sets": {"$push": "$users"},
            "last_seen": {"$max": "$last_seen"},
            "rejected_description": {"$last": "$rejected_description"},
            "llm_status": {"$last": "$llm_status"},
            "llm_description": {"$last": "$llm_description"},
        }},
        {"$project": {
            "_id": 0,
            "rule_name": "$_id.rule",
            "branch_index": "$_id.index",
            "count": 1,
            "reasons": 1,
            "unique_users": {"$size": {"$setDifference": [
                {"$reduce": {
                    "input": "$user_sets",
                    "initialValue": [],
                    "in": {"$setUnion": ["$$value", "$$this"]},
                }},
                [None],
            ]}},
            "last_seen": 1,
            "rejected_description": 1,
            "llm_status": 1,
            "llm_description": 1,
        }},
        {"$sort": {"count": -1}},
        {"$limit": int(limit)},
    ]
    rows = list(get_llm_fallback_events().aggregate(pipeline))
    # Rank each row's reason distribution and surface the dominant one. Done in
    # Python rather than with $sortArray so the pipeline stays portable across
    # server versions.
    for r in rows:
        r["reasons"] = sorted(r.get("reasons") or [],
                              key=lambda x: x.get("count") or 0, reverse=True)
        r["top_reason"] = r["reasons"][0]["reason"] if r["reasons"] else None
    return rows


def top_fallback_reasons(org_id, days=30, limit=20):
    """Fallback CATEGORIES ordered by count — which failure mode dominates.

    Coarser than top_fallback_branches: answers "is the backlog mostly
    unsupported functions, or mostly over-deep formulas?" before you pick a
    specific branch to work on.

    Returns: [{reason, count, unique_rules, last_seen}, ...]
    """
    if not org_id:
        return []
    pipeline = [
        {"$match": {"org_id": org_id, "timestamp": {"$gte": _since(days)}}},
        {"$group": {
            "_id": "$reason",
            "count": {"$sum": 1},
            "unique_rules": {"$addToSet": "$rule_name"},
            "last_seen": {"$max": "$timestamp"},
        }},
        {"$project": {
            "_id": 0,
            "reason": "$_id",
            "count": 1,
            "unique_rules": {"$size": {"$setDifference": ["$unique_rules", [None]]}},
            "last_seen": 1,
        }},
        {"$sort": {"count": -1}},
        {"$limit": int(limit)},
    ]
    return list(get_llm_fallback_events().aggregate(pipeline))


def top_fallback_features(org_id, days=30, limit=20):
    """Formula FUNCTIONS ordered by how often they defeat the describer.

    The single most actionable list — "PRIORVALUE 120, ISCHANGED 90" reads
    directly as the engine backlog, in priority order.

    Unwinds `unsupported_functions` (the full matched set), not the scalar
    `feature` (only the primary one), so a branch using both PRIORVALUE and
    ISCHANGED counts toward both. Rows whose reason isn't function-related have
    an empty array and drop out at the $unwind, which is correct — they belong
    in top_fallback_reasons instead.

    Returns: [{function, count, unique_rules, last_seen}, ...]
    """
    if not org_id:
        return []
    pipeline = [
        {"$match": {"org_id": org_id, "timestamp": {"$gte": _since(days)}}},
        {"$unwind": "$unsupported_functions"},
        {"$group": {
            "_id": "$unsupported_functions",
            "count": {"$sum": 1},
            "unique_rules": {"$addToSet": "$rule_name"},
            "last_seen": {"$max": "$timestamp"},
        }},
        {"$project": {
            "_id": 0,
            "function": "$_id",
            "count": 1,
            "unique_rules": {"$size": {"$setDifference": ["$unique_rules", [None]]}},
            "last_seen": 1,
        }},
        {"$sort": {"count": -1}},
        {"$limit": int(limit)},
    ]
    return list(get_llm_fallback_events().aggregate(pipeline))


def _write_llm_fallback(doc):
    try:
        get_llm_fallback_events().insert_one(doc)
    except Exception as e:
        log.warning("Failed to record LLM fallback (rule=%s, branch=%s, org=%s): %s",
                    doc.get("rule_name"), doc.get("branch_index"), doc.get("org_id"), e)


def _branch_fields(branch_node):
    """API names referenced by this branch — the ONLY fields we ever collect."""
    if branch_node is None:
        return set()
    try:
        from quopilot.rules.formula.ast import extract_fields
        return set(extract_fields(branch_node))
    except Exception as e:
        # A field-extraction failure must degrade to "collect nothing", never to
        # "collect everything" — fail closed on the privacy-relevant path.
        log.warning("Could not extract branch fields; collecting no values: %s", e)
        return set()


def _llm_outcome(llm_result):
    """Derive (status, description, fix) from the _llm_explain_branch return.

    A None result is ambiguous on its own — it means "no rewrite", which is a
    hard failure when a key is configured but merely "feature off" when it
    isn't. Splitting them keeps the failure rate honest.
    """
    if isinstance(llm_result, dict):
        return "ok", llm_result.get("description"), llm_result.get("fix")
    if config.ANTHROPIC_API_KEY:
        return "failed", None, None
    return "no_api_key", None, None


def _feature(reason, reason_detail, unsupported_functions):
    """The single most-salient construct behind this fallback, for aggregation.

    One scalar so `GROUP BY feature` ranks "teach the describer PRIORVALUE next"
    without unwinding arrays. None when the reason isn't tied to a construct
    (too_deep / missing_fix are shape problems, not vocabulary problems).
    """
    if reason == "unsupported_function":
        funcs = list(unsupported_functions or [])
        return funcs[0] if funcs else None
    if reason == "leaked_term":
        leaked = reason_detail.get("leaked_terms") or []
        return leaked[0] if leaked else None
    return None


def _trunc(text):
    """Bound a free-text field. None passes through as None."""
    if text is None:
        return None
    return str(text)[:_MAX_TEXT_LEN]


def _redact_fields(record, branch_fields):
    """Collect + minimize the branch's own field values for storage.

    Two-stage, both narrowing:
      1. Collect ONLY `branch_fields` from the record (after dropping
         underscore-prefixed request-scope metadata and `attributes`). Nothing
         off-branch is ever gathered, so no unrelated customer field can reach
         the doc regardless of the mode below.
      2. Apply config.LLM_FALLBACK_FIELD_REDACTION via privacy.mask_record —
         "rule-fields" (default) keeps the branch fields' values (strings
         truncated to 200) and shape-tokens anything else; a comma-separated
         list is a static allowlist; "off" is truncate-only for local debugging.
    """
    cleaned = {
        k: v for k, v in record.items()
        if not (isinstance(k, str) and k.startswith("_"))
        and k != "attributes"
        and k in branch_fields
    }
    return _mask(cleaned, branch_fields)


def _mask(fields, branch_fields):
    """Apply config.LLM_FALLBACK_FIELD_REDACTION to an already-narrowed dict.

    Split out of _redact_fields so the eval_capsule's `prior` values go through
    the IDENTICAL masking policy as `field_values` — the two must never drift,
    or the capsule would become a way to read values the main path redacts.
    """
    mode = (config.LLM_FALLBACK_FIELD_REDACTION or "").strip()
    if mode == "off":
        return mask_record(fields)
    if mode == "rule-fields":
        return mask_record(fields, allowlist=set(branch_fields))
    static = {f.strip() for f in mode.split(",") if f.strip()}
    return mask_record(fields, allowlist=static)


def _eval_capsule(record, branch_fields, is_new):
    """Build the branch-scoped replay capsule (see the module docstring).

    Everything here is narrowed to `branch_fields` first, exactly like
    `field_values`: nothing off-branch is gathered, so no unrelated customer
    field can reach the doc regardless of the redaction mode.

      prior       — persisted prior values for the branch's fields, masked by
                    _mask. Drives PRIORVALUE / ISCHANGED on replay.
      field_types — the branch fields' Describe types. SCHEMA metadata
                    ("Currency", "Percent"), never a customer value; drives the
                    type-aware NULLVALUE / ISNULL / percent-scaling paths.
      is_new      — the ISNEW flag, which the record dict never carried.

    Defensive by construction: a record whose `_prior` / `_field_types` aren't
    dicts (or are absent) degrades to empty sub-dicts rather than raising, so an
    observability detail can't cost us the whole row.
    """
    prior = record.get("_prior")
    prior = prior if isinstance(prior, dict) else {}
    types = record.get("_field_types")
    types = types if isinstance(types, dict) else {}

    return {
        "is_new": is_new,
        "prior": _mask({k: v for k, v in prior.items() if k in branch_fields},
                       branch_fields),
        "field_types": {k: v for k, v in types.items() if k in branch_fields},
        "schema_version": _EVAL_CAPSULE_SCHEMA_VERSION,
    }
