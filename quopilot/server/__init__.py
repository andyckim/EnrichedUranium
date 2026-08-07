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

from quopilot import config
from quopilot.salesforce.session_token import verify_session_token

from . import admin, admin_dashboard, auth, explain, feedback, sync, system, webhooks
from .deps import _bearer_token


def _allow_private_network_access(response):
    response.headers.set("Access-Control-Allow-Private-Network", "true")
    return response


# Routes reachable WITHOUT a session token: the OAuth bootstrap (login/callback),
# the refresh endpoint that self-validates its own bearer, and the machine
# endpoints that keep their own WEBHOOK_SECRET gate. /metrics is not under /api/
# (so it short-circuits before the allowlist anyway) but is listed for clarity -
# it's network-restricted at the edge, not by this credential.
_AUTH_ALLOWLIST = frozenset({
    "/api/auth/login",
    "/api/auth/callback",
    "/api/auth/refresh",
    "/api/webhook/rule-change",
    "/api/admin/activate-org",
    "/api/admin/cache-clear",
    "/metrics",
})


def _authenticate():
    """before_request gate: verify the bearer session token and stash the
    verified identity on `g`, replacing per-endpoint trust in a client header.

    Order: let CORS preflight through, skip non-/api/ paths and the explicit
    allowlist, then require a valid bearer token - 401 otherwise. This is a
    first-prod release with no legacy clients, so the gate is token-only: there
    is no X-Salesforce-Id fallback. The identity on `g` is what every downstream
    helper (deps._resolve_org_id / _resolve_sf_user_id, the admin guard,
    escalations) reads - so no endpoint can be spoofed by a client naming a
    different user than it authenticated as.
    """
    if request.method == "OPTIONS":
        return None  # CORS preflight - flask_cors answers it; never gate it
    path = request.path
    if not path.startswith("/api/"):
        return None  # /admin/dashboard (HTML), /metrics handled separately
    if path in _AUTH_ALLOWLIST:
        return None

    claims = verify_session_token(_bearer_token())
    if claims is None:
        return jsonify({"error": "unauthenticated"}), 401

    g.sf_user_id = claims["sf_user_id"]
    g.org_id = claims["org_id"]

    # A real Salesforce login always carries an organization_id, so a verified
    # token whose `org` claim is null is not a real user - and it was the exact
    # source of the cache-namespace-mismatch false negative. A real org is now
    # strictly required at the cache boundary (cache._ns raises on a falsy org,
    # the `_global` fallback having been retired), so a null-org request could
    # never silently return "no validation errors"; reject it up front here with
    # a clean 401 rather than let it reach - and raise at - a namespaced cache
    # read. The bootstrap allowlist (auth/webhook/metrics) already returned
    # above, so this only gates the product/sync endpoints.
    if g.org_id is None:
        return jsonify({"error": "no_org"}), 401

    # Same argument one level down, for the same reason. A real Salesforce login
    # always carries a user_id, and $User / $Profile now resolve the REQUESTING
    # rep off this claim; globals_hydrator reads a falsy sf_user_id as "we are
    # off the request path" and falls back to the org's credential holder, which
    # on a request means answering `$Profile.Name != "System Administrator"` for
    # the wrong person - under evaluation_status "ok", with only a WARN log. The
    # per-rep correctness guarantee rests on this claim being present, so require
    # it here rather than let it degrade into someone else's identity.
    if g.sf_user_id is None:
        return jsonify({"error": "no_user"}), 401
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
    # defaults to False). Auth is token-only, so the only auth header we accept
    # is Authorization.
    CORS(app, resources={r"/api/*": {
        "origins": config.CORS_ALLOWED_ORIGINS,
        "methods": ["GET", "POST", "OPTIONS"],
        "allow_headers": ["Content-Type", "Authorization"],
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
