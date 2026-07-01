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

from quopilot import config, sanitize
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
    """Look up the caller's organization_id from the X-Salesforce-Id header."""
    sf_id = request.headers.get("X-Salesforce-Id")
    if not sf_id:
        log.debug("No X-Salesforce-Id header — using global namespace")
        return None
    try:
        sf_id = sanitize.salesforce_id(sf_id)
    except ValueError:
        log.warning("Invalid X-Salesforce-Id header format — using global namespace")
        return None
    from quopilot.storage.db import get_users
    user = get_users().find_one({"salesforce_id": sf_id}, {"organization_id": 1})
    org_id = user.get("organization_id") if user else None
    if org_id:
        log.debug("Resolved org_id=%s from sf_id=%s", org_id, sf_id)
    else:
        log.warning("Could not resolve org_id for sf_id=%s (user not found)", sf_id)
    return org_id


def _resolve_sf_user_id():
    """Return the sanitized X-Salesforce-Id header, or None if absent/invalid.

    Used to attribute error events to a specific rep for the admin dashboard.
    Distinct from _resolve_org_id which does an extra Mongo lookup for the org.
    """
    sf_id = request.headers.get("X-Salesforce-Id")
    if not sf_id:
        return None
    try:
        return sanitize.salesforce_id(sf_id)
    except ValueError:
        return None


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
