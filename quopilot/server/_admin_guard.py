"""Admin authentication for the org-insights dashboard.

Auth model (V1): manual `is_admin: true` flag on the user doc in MongoDB.
Admins identify themselves via `?sf_id=<their salesforce_id>` on the dashboard
URL; the embedded JS re-uses that sf_id as X-Salesforce-Id when calling the
JSON endpoints, so each fetch independently re-validates admin. Future: derive
is_admin from the SF Profile ("System Administrator") at OAuth time.
"""

from flask import jsonify

from quopilot import sanitize


def _resolve_user(sf_id):
    """Return the user document for a given salesforce_id, or None.
    Centralized so the admin gate has a single source of truth."""
    if not sf_id:
        return None
    try:
        sf_id = sanitize.salesforce_id(sf_id)
    except ValueError:
        return None
    from quopilot.storage.db import get_users
    return get_users().find_one({"salesforce_id": sf_id})


def _require_admin(sf_id):
    """Validate the caller is an admin. Returns (user, None) on success or
    (None, (response, status)) on failure — mirrors the pattern used by
    _check_subscription so endpoints can early-out cleanly.
    """
    user = _resolve_user(sf_id)
    if not user:
        return None, (jsonify({"error": "unauthenticated"}), 401)
    if not user.get("is_admin"):
        return None, (jsonify({"error": "forbidden", "reason": "admin_only"}), 403)
    if not user.get("organization_id"):
        return None, (jsonify({"error": "no_org", "reason": "user has no organization_id"}), 400)
    return user, None
