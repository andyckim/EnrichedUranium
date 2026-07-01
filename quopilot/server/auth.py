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

from flask import Blueprint, jsonify, make_response, redirect, request

from quopilot import config, sanitize
from quopilot.salesforce.oauth import (
    OAUTH_STATE_COOKIE,
    OAUTH_STATE_TTL_SECONDS,
    create_authorize_url,
    decode_oauth_state,
    encode_oauth_state,
    exchange_code,
    upsert_user,
)
from quopilot.subscription import get_org_subscription, subscription_info

from .deps import _ensure_org_warmup

log = logging.getLogger("quopilot.server")

bp = Blueprint("auth", __name__, url_prefix="/api/auth")


@bp.route("/login", methods=["GET"])
def auth_login():
    """Redirect the user to the Salesforce OAuth authorization page.

    Accepts ?env=production (default) or ?env=sandbox. The choice - along with
    the PKCE code_verifier and CSRF state - is carried in a short-lived,
    encrypted cookie so the callback (which may land on a different gunicorn
    worker) can finish the exchange against the same endpoint and persist the
    login URL to the org's credentials doc.
    """
    env = request.args.get("env") or "production"
    log.info("GET /api/auth/login — initiating OAuth flow (env=%s)", env)
    try:
        url, state, code_verifier, login_url = create_authorize_url(env=env)
    except ValueError as e:
        log.warning("GET /api/auth/login — invalid env %r: %s", env, e)
        return jsonify({"error": str(e)}), 400

    resp = redirect(url)
    resp.set_cookie(
        OAUTH_STATE_COOKIE,
        encode_oauth_state(state, code_verifier, login_url),
        max_age=OAUTH_STATE_TTL_SECONDS,
        httponly=True,
        secure=config.OAUTH_COOKIE_SECURE,
        samesite="Lax",
        path="/api/auth",
    )
    return resp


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

    # PKCE state travels in an encrypted, single-use cookie set on /login.
    # Decode it, then require the returned ?state to match the cookie's state -
    # that equality is the CSRF binding. A missing/expired/tampered cookie or a
    # mismatched state are all rejected as "invalid or expired state".
    stored = decode_oauth_state(request.cookies.get(OAUTH_STATE_COOKIE))
    if not stored or not state or stored.get("state") != state:
        log.warning("GET /api/auth/callback — invalid or expired state cookie")
        resp = jsonify({"error": "Invalid or expired state parameter"})
        resp.delete_cookie(OAUTH_STATE_COOKIE, path="/api/auth")
        return resp, 400

    log.info("GET /api/auth/callback — exchanging code (state=%s)", state)

    try:
        result = exchange_code(
            code, stored["code_verifier"], stored.get("login_url")
        )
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
        resp = make_response(f"""
        <html><body><script>
            window.opener?.postMessage({{
                type: "sfx-login",
                user: {user_json}
            }}, "*");
            window.close();
        </script><p>Logged in. You can close this window.</p></body></html>
        """)
        # Single-use: clear the state cookie now that the exchange succeeded.
        resp.delete_cookie(OAUTH_STATE_COOKIE, path="/api/auth")
        return resp
    except Exception as e:
        log.exception("GET /api/auth/callback — failed")
        resp = jsonify({"error": str(e)})
        resp.delete_cookie(OAUTH_STATE_COOKIE, path="/api/auth")
        return resp, 500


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
