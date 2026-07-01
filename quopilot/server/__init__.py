"""Flask app factory + blueprint registration.

`create_app()` is the single entry point. Each blueprint lives in its own
domain module (explain, sync, feedback, auth, webhooks, admin,
admin_dashboard, system) and is registered here.

REGISTRATION ORDER MATTERS for the Private-Network-Access after_request
handler. Chrome blocks public-origin pages (the CPQ *.vf.force.com iframe)
from fetching loopback (this dev server) unless the preflight response carries
`Access-Control-Allow-Private-Network: true`. Flask runs after_request handlers
in reverse-registration order, and flask_cors's own handler writes the same
header with `false` by default — so OUR handler must register BEFORE CORS(app)
so it runs AFTER and overwrites flask_cors's value.
See https://developer.chrome.com/blog/private-network-access-preflight.
"""

from flask import Flask, g, jsonify, request
from flask_cors import CORS

from quopilot import config, sanitize
from quopilot.salesforce.session_token import verify_session_token

from . import admin, admin_dashboard, auth, explain, feedback, sync, system, webhooks
from .deps import _bearer_token


def _allow_private_network_access(response):
    response.headers.set("Access-Control-Allow-Private-Network", "true")
    return response


# Routes reachable WITHOUT a session token: the OAuth bootstrap (login/callback),
# the token endpoints that self-validate (refresh) or are the transitional
# header upgrade (token), and the machine endpoints that keep their own
# WEBHOOK_SECRET gate. /metrics is not under /api/ (so it short-circuits before
# the allowlist anyway) but is listed for clarity - it's network-restricted at
# the edge, not by this credential.
_AUTH_ALLOWLIST = frozenset({
    "/api/auth/login",
    "/api/auth/callback",
    "/api/auth/refresh",
    "/api/auth/token",
    "/api/webhook/rule-change",
    "/api/admin/activate-org",
    "/api/admin/cache-clear",
    "/metrics",
})


def _legacy_header_identity():
    """DUAL-ACCEPT (transitional): derive identity from the legacy, spoofable
    X-Salesforce-Id header when no valid bearer token is present.

    Mirrors the old deps.py resolution: sanitize the header, look up the org.
    Returns None when the header is absent or malformed (-> the gate 401s).
    Removed at the token-only cutover (S4).
    """
    sf_id = request.headers.get("X-Salesforce-Id")
    if not sf_id:
        return None
    try:
        sf_id = sanitize.salesforce_id(sf_id)
    except ValueError:
        return None
    from quopilot.storage.db import get_users
    user = get_users().find_one({"salesforce_id": sf_id}, {"organization_id": 1})
    org_id = user.get("organization_id") if user else None
    return {"sf_user_id": sf_id, "org_id": org_id}


def _authenticate():
    """before_request gate: verify the bearer session token and stash the
    verified identity on `g`, replacing per-endpoint trust in a client header.

    Order: let CORS preflight through, skip non-/api/ paths and the explicit
    allowlist, then require a valid bearer token. In DUAL_ACCEPT mode, fall back
    to the legacy header path so existing clients keep working; otherwise 401.
    The identity on `g` is what every downstream helper (deps._resolve_org_id /
    _resolve_sf_user_id, the admin guard, escalations) reads - so no endpoint
    can be spoofed by a client naming a different user than it authenticated as.
    """
    if request.method == "OPTIONS":
        return None  # CORS preflight - flask_cors answers it; never gate it
    path = request.path
    if not path.startswith("/api/"):
        return None  # /admin/dashboard (HTML), /metrics handled separately
    if path in _AUTH_ALLOWLIST:
        return None

    claims = verify_session_token(_bearer_token())
    if claims is None and config.DUAL_ACCEPT:
        claims = _legacy_header_identity()
    if claims is None:
        return jsonify({"error": "unauthenticated"}), 401

    g.sf_user_id = claims["sf_user_id"]
    g.org_id = claims["org_id"]
    return None


def create_app() -> Flask:
    app = Flask(__name__)

    # Used by Flask for any signed cookies and as the basis for the OAuth state
    # cookie's encryption key (salesforce/oauth.py) and the session-token signing
    # key (salesforce/session_token.py). Required in production - config fails
    # fast if it's unset there.
    app.secret_key = config.FLASK_SECRET_KEY

    # Register the PNA handler FIRST so it runs LAST (Flask runs after_request
    # in reverse-registration order). Otherwise flask_cors overrides our value.
    app.after_request(_allow_private_network_access)

    # CORS is locked to the Salesforce + pinned-extension origins (no "*"). We
    # use bearer tokens, not cookies, so credentials are never sent cross-origin
    # and Access-Control-Allow-Credentials stays unset (supports_credentials
    # defaults to False). X-Salesforce-Id stays in allow_headers during dual-
    # accept; drop it at the token-only cutover.
    CORS(app, resources={r"/api/*": {
        "origins": config.CORS_ALLOWED_ORIGINS,
        "methods": ["GET", "POST", "OPTIONS"],
        "allow_headers": ["Content-Type", "Authorization", "X-Salesforce-Id"],
    }})

    # Server-verified request authentication for every /api/* route (except the
    # bootstrap allowlist). See _authenticate.
    app.before_request(_authenticate)

    for module in (
        explain,
        sync,
        feedback,
        auth,
        webhooks,
        admin,
        admin_dashboard,
        system,
    ):
        app.register_blueprint(module.bp)

    return app
