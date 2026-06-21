"""OAuth login flow + session lookup.

Routes:
    GET /api/auth/login      — redirect to Salesforce's authorize page
    GET /api/auth/callback   — exchange code → tokens, upsert user, notify popup
    GET /api/auth/me         — return the current user's profile from MongoDB

Both /auth/callback and /auth/me call _ensure_org_warmup so a freshly
authenticated org doesn't pay the cold-cache penalty on its first /api/explain.
"""

import json
import logging

from flask import Blueprint, jsonify, redirect, request

from quopilot import sanitize
from quopilot.salesforce.oauth import create_authorize_url, exchange_code, upsert_user
from quopilot.subscription import get_org_subscription, subscription_info

from .deps import _ensure_org_warmup

log = logging.getLogger("quopilot.server")

bp = Blueprint("auth", __name__, url_prefix="/api/auth")


@bp.route("/login", methods=["GET"])
def auth_login():
    """Redirect the user to the Salesforce OAuth authorization page.

    Accepts ?env=production (default) or ?env=sandbox. The choice round-trips
    through OAuth state so the callback exchanges against the same endpoint
    that issued the auth code, and is persisted to the org's credentials doc
    so subsequent refresh-token exchanges hit the right endpoint too.
    """
    env = request.args.get("env") or "production"
    log.info("GET /api/auth/login — initiating OAuth flow (env=%s)", env)
    try:
        url, _ = create_authorize_url(env=env)
    except ValueError as e:
        log.warning("GET /api/auth/login — invalid env %r: %s", env, e)
        return jsonify({"error": str(e)}), 400
    return redirect(url)


@bp.route("/callback", methods=["GET"])
def auth_callback():
    """Handle the OAuth callback: exchange code for tokens, upsert user, notify popup."""
    code = request.args.get("code")
    state = request.args.get("state")
    if not code:
        log.warning("GET /api/auth/callback — missing authorization code")
        return jsonify({"error": "Missing authorization code"}), 400

    try:
        code = sanitize.oauth_token(code)
        if state:
            state = sanitize.oauth_token(state)
    except ValueError as e:
        log.warning("GET /api/auth/callback — invalid token: %s", e)
        return jsonify({"error": str(e)}), 400

    log.info("GET /api/auth/callback — exchanging code (state=%s)", state)

    try:
        result = exchange_code(code, state)
        user = upsert_user(result["user"])
        log.info("GET /api/auth/callback — authenticated user %s (org=%s)",
                 user.get("username"), user.get("organization_id"))

        org_id = user.get("organization_id")
        if org_id:
            _ensure_org_warmup(org_id)
        sub = get_org_subscription(org_id) if org_id else None
        user_json = json.dumps({
            "salesforce_id": user["salesforce_id"],
            "display_name": user.get("display_name", ""),
            "email": user.get("email", ""),
            "subscription": subscription_info(sub),
        })
        return f"""
        <html><body><script>
            window.opener?.postMessage({{
                type: "sfx-login",
                user: {user_json}
            }}, "*");
            window.close();
        </script><p>Logged in. You can close this window.</p></body></html>
        """
    except Exception as e:
        log.exception("GET /api/auth/callback — failed")
        return jsonify({"error": str(e)}), 500


@bp.route("/me", methods=["GET", "OPTIONS"])
def auth_me():
    """Return the current user's profile from MongoDB using the X-Salesforce-Id header."""
    if request.method == "OPTIONS":
        return "", 204

    sf_id = request.headers.get("X-Salesforce-Id")
    if not sf_id:
        log.debug("GET /api/auth/me — no X-Salesforce-Id header")
        return jsonify({"error": "Not authenticated"}), 401

    try:
        sf_id = sanitize.salesforce_id(sf_id)
    except ValueError as e:
        log.warning("GET /api/auth/me — invalid X-Salesforce-Id: %s", e)
        return jsonify({"error": str(e)}), 400

    log.info("GET /api/auth/me — sf_id=%s", sf_id)

    from quopilot.storage.db import get_users
    user = get_users().find_one({"salesforce_id": sf_id}, {"_id": 0})
    if not user:
        log.warning("GET /api/auth/me — user not found for sf_id=%s", sf_id)
        return jsonify({"error": "User not found"}), 404

    user["created_at"] = user["created_at"].isoformat()
    user["last_login"] = user["last_login"].isoformat()
    org_id = user.get("organization_id")
    user["subscription"] = subscription_info(get_org_subscription(org_id) if org_id else None)
    if org_id:
        _ensure_org_warmup(org_id)
    return jsonify(user)
