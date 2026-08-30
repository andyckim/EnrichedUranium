"""Manual cache-refresh endpoints. Validation, product, and pricing sync each
reach Salesforce, fetch the current ruleset, and overwrite the org-scoped cache.

Routes:
    POST /api/sync-validation-rules   — rules + field_metadata + field_types
    POST /api/sync-product-rules
    POST /api/sync-pricing-rules
    POST /api/resync                  - user-facing, rate-limited "resync now"

The three sync-* routes are OPS endpoints: an admin force-resyncs a named object
from a CLI / curl, with no rate limit and no subscription gate (the lazy per-org
warmup in deps.py handles the common case). /api/resync is the REP-facing
counterpart - same underlying sync, but it takes no client input at all, covers
the whole org, and is rate-limited per org (see below).
"""

import logging

from flask import Blueprint, jsonify, request

from quopilot import config, sanitize
from quopilot.rules.pricing import sync_pricing_rules
from quopilot.rules.product import sync_product_rules
from quopilot.rules.validation import (
    purge_org_eval_cache,
    sync_field_metadata,
    sync_validation_rules,
)
from quopilot.storage import cache

from .deps import _resolve_org_id

log = logging.getLogger("quopilot.server")

bp = Blueprint("sync", __name__, url_prefix="/api")

# Name of the per-org cooldown slot /api/resync claims (storage/cache.py).
_RESYNC_COOLDOWN = "resync"

# Cooldown re-armed after a TOTAL failure - nothing refreshed at all - in
# seconds (capped at the full window). A full release would leave a
# deterministically-failing org - a revoked refresh token, a missing FLS grant -
# completely unthrottled, hammering Salesforce once per button press. A short
# window still honours "a transient failure must not cost the rep a full window".
# A PARTIAL refresh keeps the full window instead (see _sync_failed_response).
_RESYNC_FAILURE_COOLDOWN = 30


@bp.route("/sync-product-rules", methods=["POST", "OPTIONS"])
def sync_product():
    """Fetch all CPQ product rules from Salesforce and cache them."""
    if request.method == "OPTIONS":
        return "", 204
    if not config.PRODUCT_RULES_ENABLED:
        return jsonify({"error": "feature_disabled"}), 404

    log.info("POST /api/sync-product-rules — triggered")

    try:
        org_id = _resolve_org_id()
        count = sync_product_rules(org_id=org_id)
        log.info("POST /api/sync-product-rules — synced %d rule(s) (org=%s)", count, org_id or "global")
        return jsonify({"synced": count})
    except Exception as e:
        log.exception("POST /api/sync-product-rules — failed")
        return jsonify({"error": str(e)}), 500


@bp.route("/sync-pricing-rules", methods=["POST", "OPTIONS"])
def sync_pricing():
    """Fetch all CPQ price rules + their conditions/actions from Salesforce and cache them."""
    if request.method == "OPTIONS":
        return "", 204
    if not config.PRICING_RULES_ENABLED:
        return jsonify({"error": "feature_disabled"}), 404

    log.info("POST /api/sync-pricing-rules — triggered")

    try:
        org_id = _resolve_org_id()
        count = sync_pricing_rules(org_id=org_id)
        log.info("POST /api/sync-pricing-rules — synced %d rule(s) (org=%s)", count, org_id or "global")
        return jsonify({"synced": count})
    except Exception as e:
        log.exception("POST /api/sync-pricing-rules — failed")
        return jsonify({"error": str(e)}), 500


@bp.route("/sync-validation-rules", methods=["POST", "OPTIONS"])
def sync_validation():
    """Fetch validation rules and field metadata from Salesforce and cache them."""
    if request.method == "OPTIONS":
        return "", 204

    object_type = request.args.get("objectType")
    if object_type:
        try:
            object_type = sanitize.object_type(object_type)
        except ValueError as e:
            log.warning("POST /api/sync-validation-rules — invalid objectType: %s", e)
            return jsonify({"error": str(e)}), 400
    log.info("POST /api/sync-validation-rules — objectType=%s", object_type or "all cached")

    try:
        org_id = _resolve_org_id()
        rule_count = sync_validation_rules(object_type, org_id=org_id)
        meta_count = sync_field_metadata(object_type, org_id=org_id)
        log.info("POST /api/sync-validation-rules — synced %d rule(s), %d object(s) (org=%s)", rule_count, meta_count, org_id or "global")
        return jsonify({"rules_synced": rule_count, "objects_synced": meta_count})
    except Exception as e:
        log.exception("POST /api/sync-validation-rules — failed")
        return jsonify({"error": str(e)}), 500


def _resync_window():
    """Cooldown length for /api/resync, in seconds: the rule-poll interval.

    The two are deliberately the same knob - a manual resync exists to close the
    window between an admin's Setup-UI rule edit and the next scheduled poll, so
    "you may resync again once a poll would have run anyway" is the natural
    limit. RULE_POLL_INTERVAL=0 means "background watcher disabled", NOT "no rate
    limit", so a non-positive/unparseable value falls back to the 300s default
    rather than leaving the endpoint unlimited.
    """
    try:
        window = int(getattr(config, "RULE_POLL_INTERVAL", "300"))
    except (TypeError, ValueError):
        window = 0
    return window if window > 0 else 300


def _resync_object_types(org_id):
    """Object types a resync refreshes: this org's cached set UNIONed with the
    configured default set.

    A union, not a "cached else default" fallback, because an EMPTY cached set
    does not mean "cold org". get_cached_object_types reads the field_metadata
    facet, which also comes back empty once CACHE_TTL (default 3600s) expires it,
    and on a worker degraded to its empty in-process backend during a Redis
    outage. Under `or`, an org whose rules live on SBQQ__QuoteLine__c would then
    silently narrow to SYNC_OBJECT_TYPES (default ["Account"]) and still report
    status "synced" - the exact rule the rep pressed the button for never gets
    refreshed, and nothing about the response says so. That contradicts this
    endpoint's own "a partial or failed refresh is reported as sync_failed, never
    as synced" spirit, so the two sets are merged instead. Sorted so
    synced_objects is deterministic.
    """
    cached = cache.get_cached_object_types(org_id=org_id)
    return sorted(set(cached) | set(config.SYNC_OBJECT_TYPES))


def _rearm_failure_cooldown(org_id, window):
    """Swap the full window for a SHORT one after a TOTAL failure, returning the
    seconds the caller should advertise.

    Not a plain release: a full release would leave an org that fails
    DETERMINISTICALLY - a revoked refresh token, a missing FLS grant - completely
    unthrottled, hammering Salesforce once per button press. A short window still
    honours "a transient failure must not cost the rep a full window".

    Best-effort: an unreachable Redis can't have its marker rewritten, so the
    returned value is an estimate and a prompt retry may still come back 429. If
    the cooldown store raises outright the endpoint stays fail-open and reports
    0 ("retry now") rather than 500ing - the rate limiter is not the feature.
    """
    retry_in = min(_RESYNC_FAILURE_COOLDOWN, window)
    try:
        cache.release_cooldown(_RESYNC_COOLDOWN, org_id)
        cache.acquire_cooldown(_RESYNC_COOLDOWN, org_id, retry_in)
    except Exception:
        log.exception("POST /api/resync - cooldown re-arm failed (org=%s)", org_id)
        return 0
    return retry_in


def _sync_failed_response(org_id, window, synced, failed):
    """The single sync_failed exit, shared by the hard-failure and partial paths
    so the two can never drift in shape or in cooldown semantics.

    The cooldown choice lives here because it is the one thing that separates
    them. A TOTAL failure - nothing refreshed at all - is most likely transient
    (creds, network, a Salesforce blip), so it re-arms the SHORT
    _RESYNC_FAILURE_COOLDOWN and invites a prompt retry. A PARTIAL refresh keeps
    the FULL window that the successful acquire at the top of the handler already
    armed: the partial shape is the org-without-CPQ one, which fails
    deterministically forever, so a permanent short cooldown would multiply this
    org's Tooling/Describe traffic ~10x for a resync whose rules DID refresh.
    Nothing is released and re-acquired for that - the marker is already correct.

    Both stay fail-loud: status is sync_failed either way, and failed_objects
    names exactly what the rep did not get.
    """
    next_available_in = window if synced else _rearm_failure_cooldown(org_id, window)
    return jsonify({
        "status": "sync_failed",
        "synced_objects": synced,
        "failed_objects": failed,
        "next_available_in": next_available_in,
    }), 200


def _purge_org_eval_cache(org_id):
    """Drop this org's entries from the in-process eval cache after a resync, so
    the fresh ruleset is actually visible to the rep who asked for it. Runs on the
    failure path too: a resync that refreshed some object types before raising has
    already invalidated their cached rulesets.

    The key layout lives with the cache itself (validation.purge_org_eval_cache),
    so this module never has to know it. Only this org's keys are dropped - a
    resync is a per-tenant action.

    This covers THIS worker only. Under gunicorn --workers 2 the other worker's
    process-local Redis L1 (_L1_TTL 300s) keeps serving the pre-resync ruleset
    for up to 5 minutes; cross-worker invalidation (a pub/sub or rule-version
    marker) is out of scope here and belongs to the future freshness/watcher work.
    """
    return purge_org_eval_cache(org_id)


@bp.route("/resync", methods=["POST", "OPTIONS"])
def resync():
    """User-initiated "resync now": re-pull this org's validation rules + field
    metadata from Salesforce.

    The manual escape hatch for the rule-freshness gap - a ValidationRule edit in
    the Setup UI emits no push event, so the cache is otherwise only refreshed on
    TTL expiry, the webhook, or the (currently disabled) watcher poll. A rep who
    just had an admin fix a rule can force the refresh instead of waiting.

    Auth: the standard bearer gate only - any logged-in user, NO admin flag. The
    org is the caller's own verified g.org_id; the endpoint takes NO client input
    (any request body is ignored), so there is nothing to sanitize and no way to
    aim it at another tenant.

    Rate limit: once per _resync_window() seconds per org, via a shared (Redis)
    cooldown marker so the limit holds across gunicorn workers. The FULL window
    is armed up front and kept by any resync that refreshed at least one object
    type - a success, and also a PARTIAL refresh, whose usual shape (a
    SYNC_OBJECT_TYPES default this org cannot query) fails deterministically
    forever and would otherwise sit on a permanent short cooldown. Only a TOTAL
    failure - nothing refreshed at all - re-arms the SHORT cooldown
    (_RESYNC_FAILURE_COOLDOWN, capped at the window), so a transient SF/creds
    failure doesn't lock the rep out for a full window while an org that fails
    deterministically still can't hammer Salesforce once per button press.
    That re-arm is BEST-EFFORT: if Redis was reachable at acquire time but not at
    release (plausible when the same outage failed the sync), the Redis marker
    survives the full window, so a total failure's next_available_in is an
    estimate and a prompt retry may still come back 429.

    A rate-limit-store failure fails OPEN, with two DIFFERENT countdowns, and the
    difference is deliberate: when the ACQUIRE raises no marker was armed, yet the
    response still advertises the full window (conservative - the extension
    over-throttles itself rather than hammering SF on every press), whereas
    next_available_in: 0 is specifically the case where the post-failure cooldown
    RE-ARM could not be written.

    A per-object failure does NOT abort the resync: every object type is
    attempted, and failed_objects names the ones that couldn't be refreshed.
    Since the object set is a union with SYNC_OBJECT_TYPES it can include a
    deployment-wide default this org cannot query, which would otherwise make its
    resync a permanent sync_failed. Any failure still yields sync_failed - a
    partial refresh is never reported as a plain "synced" - but it keeps the full
    window, because that org's rules DID refresh.

    Responses (all carry next_available_in = seconds until the next resync is
    allowed, so the extension can render a countdown / disabled button):
        200 {"status": "synced", "synced_objects": [...], "next_available_in": N}
        429 {"status": "rate_limited", "next_available_in": N}
        200 {"status": "sync_failed", "synced_objects": [...],
             "failed_objects": [...], "next_available_in": the full window when
             something synced, else <= 30}

    Scope is validation rules + field metadata only; product/pricing rules stay
    on their own ops endpoints for now.
    """
    if request.method == "OPTIONS":
        return "", 204

    org_id = _resolve_org_id()
    window = _resync_window()
    log.info("POST /api/resync - org=%s window=%ds", org_id, window)

    try:
        acquired, next_available_in = cache.acquire_cooldown(_RESYNC_COOLDOWN, org_id, window)
    except Exception:
        # The rate limiter is not the feature - losing it must never cost the rep
        # their escape hatch. Fail OPEN: the worst case is one extra SF sync,
        # versus a hard failure on the button that exists to unblock people.
        log.exception("POST /api/resync - rate-limit store failed (org=%s), allowing", org_id)
        acquired, next_available_in = True, window

    if not acquired:
        log.info("POST /api/resync - rate limited (org=%s, %ds left)", org_id, next_available_in)
        return jsonify({"status": "rate_limited", "next_available_in": next_available_in}), 429

    synced, failed = [], []
    try:
        try:
            # Inside the try: resolving the object list is a cache read, and a
            # backend failure there is a could-not-resync like any other. Leaving
            # it outside would 500 AFTER the cooldown was armed - the worst
            # combination, a full window burnt on zero work.
            object_types = _resync_object_types(org_id)
            for obj in object_types:
                try:
                    sync_validation_rules(obj, org_id=org_id)
                    sync_field_metadata(obj, org_id=org_id)
                    synced.append(obj)
                except Exception:
                    # One object must not abort the rest. Since the object set is
                    # a UNION with SYNC_OBJECT_TYPES, it can now contain a
                    # deployment-wide default this org simply cannot query (CPQ
                    # not installed, no read on Opportunity); aborting there would
                    # make that org's resync a permanent sync_failed, and the
                    # sorted() ordering could drop the very object the rep pressed
                    # the button for. Same posture as deps._do_warmup_sync.
                    log.warning("POST /api/resync - %s failed (org=%s)", obj, org_id, exc_info=True)
                    failed.append(obj)
        finally:
            # Purge on BOTH outcomes. A resync that refreshed object A and then
            # failed on object B has already replaced A's cached ruleset, so
            # leaving A's pre-resync eval-cache entries alive for their full TTL
            # is exactly the staleness this purge exists to close. Purging after
            # a failure costs nothing worse than one extra re-evaluation.
            try:
                purged = _purge_org_eval_cache(org_id)
                log.debug("POST /api/resync - purged %d eval-cache entr(ies) (org=%s)", purged, org_id)
            except Exception:
                # An invalidation failure only costs freshness for the eval-cache
                # TTL - it must never turn a real refresh into an error response,
                # nor mask the sync failure it is unwinding from.
                log.warning("POST /api/resync - eval-cache purge failed (org=%s)", org_id, exc_info=True)
    except Exception:
        # Hard failure - we never got a usable object list, so nothing was
        # refreshed. Fail loud: never report "synced" for a sync that didn't
        # happen.
        log.exception("POST /api/resync - sync failed (org=%s)", org_id)
        return _sync_failed_response(org_id, window, synced, failed)

    if failed or not synced:
        # Either a partial refresh, or an object set that turned out to be empty
        # so nothing was refreshed at all. Neither may be dressed up as a plain
        # "synced": failed_objects names exactly what the rep did not get, and an
        # empty synced_objects says the button did nothing.
        log.warning("POST /api/resync - not fully synced (org=%s, synced=%s, failed=%s)",
                    org_id, synced, failed)
        return _sync_failed_response(org_id, window, synced, failed)

    log.info("POST /api/resync - synced %s (org=%s)", synced, org_id)
    return jsonify({
        "status": "synced",
        "synced_objects": synced,
        "next_available_in": window,
    }), 200
