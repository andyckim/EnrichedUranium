"""Cross-cutting request helpers shared by every blueprint.

`_resolve_org_id` is THE single place that maps an X-Salesforce-Id header to
the caller's organization_id — every cache call and SF API call downstream
needs that org_id, so funnel it through here. `_check_subscription` is the
subscription gate, returning the early-out (response, status) tuple endpoints
use. Warmup state (_warmup_lock, _warmup_in_progress, _do_warmup_sync,
_ensure_org_warmup) lives here because both the OAuth callback and /api/auth/me
trigger it and they must see the same lock — duplicating it across blueprints
would let two cold orgs race into parallel Tooling-API floods.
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

    Identity now comes from a verified session token (or, during dual-accept,
    the legacy X-Salesforce-Id header) - not re-read from the request here, so a
    client can't name an org it didn't authenticate as. g.org_id may be None
    (the valid _global namespace). getattr guards the rare path where a handler
    runs outside the gate (e.g. a test that doesn't set g)."""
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
    """Sync validation rules + field metadata for any cold object types in this org.
    Idempotent: per-object cache check skips already-warm entries."""
    for object_type in config.SYNC_OBJECT_TYPES:
        if cache.load_validation_rules(object_type, org_id=org_id):
            log.debug("Cache already warm for org=%s objectType=%s — skipping", org_id, object_type)
            continue
        try:
            rule_count = sync_validation_rules(object_type, org_id=org_id)
            meta_count = sync_field_metadata(object_type, org_id=org_id)
            log.info("Warmup sync complete for org=%s objectType=%s: %d rule(s), %d field(s)",
                     org_id, object_type, rule_count, meta_count)
        except Exception as e:
            log.error("Warmup sync failed for org=%s objectType=%s: %s", org_id, object_type, e)


def _ensure_org_warmup(org_id):
    """Spawn a background sync if any SYNC_OBJECT_TYPES is cold for this org.
    Deduped per-org so a burst of concurrent /api/auth/me hits doesn't fan out to N
    parallel Tooling-API floods. Safe to call from every authenticated request — the
    precheck uses the in-process L1 cache and short-circuits when everything is warm.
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
