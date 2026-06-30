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

from flask import Flask
from flask_cors import CORS

from quopilot import config

from . import admin, admin_dashboard, auth, explain, feedback, sync, system, webhooks


def _allow_private_network_access(response):
    response.headers.set("Access-Control-Allow-Private-Network", "true")
    return response


def create_app() -> Flask:
    app = Flask(__name__)

    # Used by Flask for any signed cookies and as the basis for the OAuth state
    # cookie's encryption key (salesforce/oauth.py). Required in production -
    # config fails fast if it's unset there.
    app.secret_key = config.FLASK_SECRET_KEY

    # Register the PNA handler FIRST so it runs LAST (Flask runs after_request
    # in reverse-registration order). Otherwise flask_cors overrides our value.
    app.after_request(_allow_private_network_access)

    CORS(app, resources={r"/api/*": {
        "origins": "*",
        "methods": ["GET", "POST", "OPTIONS"],
        "allow_headers": ["Content-Type", "Authorization", "X-Salesforce-Id"],
    }})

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
