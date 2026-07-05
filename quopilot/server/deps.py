"""Cross-cutting request helpers shared by every blueprint.

`_resolve_org_id` returns the caller's organization_id as resolved by the
before_request auth gate (from the verified session token) — every cache call
and SF API call downstream needs that org_id, so funnel it through here.
`_check_subscription` is the subscription gate, returning the early-out
(response, status) tuple endpoints use. Warmup state (_warmup_lock,
_warmup_in_progress, _do_warmup_sync, _ensure_org_warmup) lives here because
both the OAuth callback and /api/auth/me trigger it and they must see the same
lock — duplicating it across blueprints would let two cold orgs race into
parallel Tooling-API floods.
"""

import logging
import threading

from flask import jsonify, request

from quopilot import config
from quopilot.rules.validation import sync_field_metadata, sync_validation_rules
from quopilot.storage import cache
from quopilot.subscription import get_org_subscription, is_active, subscription_info

log = logging.getLogger("quopilot.server")


def _bearer_token():
    """Return the token from an 'Authorization: Bearer <token>' header, or None."""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[len("Bearer "):].strip() or None
    return None


def _resolve_org_id():
    """Return the caller's organization_id as resolved by the before_request
    auth gate (server/__init__.py:_authenticate).

    Identity comes from a verified session token - not re-read from the request
    here, so a client can't name an org it didn't authenticate as. g.org_id is a
    real org for any request past the auth gate (a null-org token is rejected
    with 401 no_org). getattr guards the rare path where a handler runs outside
    the gate (e.g. a test that doesn't set g)."""
    from flask import g
    return getattr(g, "org_id", None)


def _resolve_sf_user_id():
    """Return the caller's Salesforce user id as resolved by the before_request
    auth gate. Used to attribute error events / feedback to a specific rep.
    None only when a handler runs outside the gate (see _resolve_org_id)."""
    from flask import g
    return getattr(g, "sf_user_id", None)


def _check_subscription(org_id):
    """Return a 403 response if the org's subscription is not active, else None."""
    sub = get_org_subscription(org_id) if org_id else None
    if not is_active(sub):
        status = subscription_info(sub)["status"]
        log.warning("Subscription check failed for org=%s (status=%s)", org_id, status)
        return jsonify({"error": "subscription_inactive", "status": status}), 403
    return None


_warmup_lock = threading.Lock()
_warmup_in_progress: set = set()


def _do_warmup_sync(org_id):
    """Best-effort pre-warm of validation rules + field metadata for any cold
    object types in this org. Idempotent: per-object cache check skips
    already-warm entries.

    NON-AUTHORITATIVE (PR2): this only warms the cache to shave first-request
    latency. It is NOT the source of correctness — the request path
    (validation._lazy_sync_load) does its own synchronous, failure-propagating
    load, so a warmup that fails here (or never finishes) cannot make a later
    request return a silent "all clear": that request re-syncs and, on failure,
    returns the `degraded`/`sync_failed` marker itself. We therefore swallow
    failures at WARNING and keep going — masking is structurally impossible, and
    one cold object's failure must not stop warming the others.
    """
    for object_type in config.SYNC_OBJECT_TYPES:
        if cache.load_validation_rules(object_type, org_id=org_id):
            log.debug("Cache already warm for org=%s objectType=%s — skipping", org_id, object_type)
            continue
        try:
            # Warm BOTH facets the request path needs (rules + field metadata).
            rule_count = sync_validation_rules(object_type, org_id=org_id)
            meta_count = sync_field_metadata(object_type, org_id=org_id)
            log.info("Warmup sync complete for org=%s objectType=%s: %d rule(s), %d field(s)",
                     org_id, object_type, rule_count, meta_count)
        except Exception as e:
            # Best-effort: the authoritative request-path load will retry and
            # surface any real failure. Never re-raise from the warmup thread.
            log.warning("Warmup pre-sync failed for org=%s objectType=%s (non-authoritative; "
                        "request path will retry): %s", org_id, object_type, e)


def _ensure_org_warmup(org_id):
    """Spawn a background best-effort pre-warm if any SYNC_OBJECT_TYPES is cold
    for this org. Deduped per-org so a burst of concurrent /api/auth/me hits
    doesn't fan out to N parallel Tooling-API floods. Safe to call from every
    authenticated request — the precheck uses the in-process L1 cache and
    short-circuits when everything is warm.

    Latency optimization only: it is fire-and-forget and NON-AUTHORITATIVE. The
    request path never waits on this thread and re-syncs authoritatively on its
    own (see _do_warmup_sync), so a slow or failed warmup can neither block a
    request nor mask a request-time could-not-sync.
    """
    if not org_id:
        return
    cold = [obj for obj in config.SYNC_OBJECT_TYPES
            if not cache.load_validation_rules(obj, org_id=org_id)]
    if not cold:
        return
    with _warmup_lock:
        if org_id in _warmup_in_progress:
            return
        _warmup_in_progress.add(org_id)

    log.info("Cold cache for org=%s, objects=%s — triggering background sync", org_id, cold)

    def _run():
        try:
            _do_warmup_sync(org_id)
        finally:
            with _warmup_lock:
                _warmup_in_progress.discard(org_id)

    threading.Thread(target=_run, daemon=True).start()
