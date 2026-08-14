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
from quopilot.rules.validation import sync_field_metadata, sync_validation_rules
from quopilot.storage import cache

from .deps import _resolve_org_id

log = logging.getLogger("quopilot.server")

bp = Blueprint("sync", __name__, url_prefix="/api")

# Name of the per-org cooldown slot /api/resync claims (storage/cache.py).
_RESYNC_COOLDOWN = "resync"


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
    """Object types a resync refreshes: whatever this org has cached, else the
    configured default set (a cold org has nothing cached yet)."""
    return cache.get_cached_object_types(org_id=org_id) or list(config.SYNC_OBJECT_TYPES)


def _purge_org_eval_cache(org_id):
    """Drop this org's entries from the in-process eval cache after a successful
    resync, so the fresh ruleset is actually visible to the rep who asked for it.

    The eval cache is keyed (org_id, object_type, record_fingerprint) with a 60s
    TTL and no rule-version component, so re-saving the same unchanged quote
    right after a resync would otherwise replay the pre-resync answer. Only this
    org's keys are dropped - a resync is a per-tenant action. _prior_cache is
    deliberately left alone: it caches persisted Salesforce field VALUES, which a
    validation-rule resync does not invalidate, so purging it would only buy a
    pointless extra SF round-trip.

    This covers THIS worker only. Under gunicorn --workers 2 the other worker's
    process-local Redis L1 (_L1_TTL 300s) keeps serving the pre-resync ruleset
    for up to 5 minutes; cross-worker invalidation (a pub/sub or rule-version
    marker) is out of scope here and belongs to the future freshness/watcher work.
    """
    from quopilot.rules.validation import _eval_cache

    stale = [key for key in list(_eval_cache) if key[0] == org_id]
    for key in stale:
        _eval_cache.pop(key, None)
    return len(stale)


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
    cooldown marker so the limit holds across gunicorn workers. Only a SUCCESSFUL
    sync arms the cooldown - a failed one releases the slot so the rep can retry.
    That release is BEST-EFFORT: if Redis was reachable at acquire time but not
    at release (plausible when the same outage failed the sync), the Redis marker
    survives the full window, so the sync_failed next_available_in: 0 is an
    estimate and a prompt retry may still come back 429.

    Responses (all carry next_available_in = seconds until the next resync is
    allowed, so the extension can render a countdown / disabled button):
        200 {"status": "synced", "synced_objects": [...], "next_available_in": N}
        429 {"status": "rate_limited", "next_available_in": N}
        200 {"status": "sync_failed", "next_available_in": 0}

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

    try:
        # Inside the try: resolving the object list is a cache read, and a
        # backend failure there is a could-not-resync like any other. Leaving it
        # outside would 500 AFTER the cooldown was armed - the worst combination,
        # a full window burnt on zero work.
        object_types = _resync_object_types(org_id)
        for obj in object_types:
            sync_validation_rules(obj, org_id=org_id)
            sync_field_metadata(obj, org_id=org_id)
    except Exception:
        # Fail loud: never report "synced" for a sync that didn't happen. Release
        # the slot so a transient SF/creds failure doesn't lock the rep out for a
        # full window - only a real refresh arms the cooldown. Best-effort: an
        # unreachable Redis can't have its marker deleted, so next_available_in: 0
        # is an estimate, not a guarantee (see release_cooldown).
        log.exception("POST /api/resync - sync failed (org=%s), releasing cooldown", org_id)
        try:
            cache.release_cooldown(_RESYNC_COOLDOWN, org_id)
        except Exception:
            log.exception("POST /api/resync - cooldown release failed (org=%s)", org_id)
        return jsonify({"status": "sync_failed", "next_available_in": 0}), 200

    try:
        purged = _purge_org_eval_cache(org_id)
        log.debug("POST /api/resync - purged %d eval-cache entr(ies) (org=%s)", purged, org_id)
    except Exception:
        # An invalidation failure only costs freshness for the eval-cache TTL -
        # it must never turn a real refresh into an error response.
        log.warning("POST /api/resync - eval-cache purge failed (org=%s)", org_id, exc_info=True)

    log.info("POST /api/resync - synced %s (org=%s)", object_types, org_id)
    return jsonify({
        "status": "synced",
        "synced_objects": object_types,
        "next_available_in": window,
    }), 200
