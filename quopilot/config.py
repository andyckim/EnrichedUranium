"""Load and validate configuration from environment variables (.env file)."""

import os
import re
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / ".env")


def _require(name):
    """Return an env var's value or exit with an error if it's missing."""
    value = os.getenv(name, "")
    if not value:
        print(f"ERROR: Required environment variable {name} is not set.", file=sys.stderr)
        print("       Copy .env.example to .env and fill in your values.", file=sys.stderr)
        sys.exit(1)
    return value


def _optional(name, default=""):
    """Return an env var's value, falling back to a default."""
    return os.getenv(name, default)


# ── Salesforce connected app ──
# SF_CLIENT_ID is the connected-app consumer key; it doubles as the default
# SF_OAUTH_CLIENT_ID below. SF_LOGIN_URL is the login endpoint a refresh-token
# exchange falls back to when the stored per-org login_url is absent (legacy
# docs). The single-org service-JWT bootstrap (SF_USERNAME / SF_PRIVATE_KEY_FILE
# / SF_ACCESS_TOKEN) has been retired; every auth is now a per-org OAuth refresh.
SF_CLIENT_ID = _require("SF_CLIENT_ID")
SF_LOGIN_URL = _optional("SF_LOGIN_URL", "https://login.salesforce.com")

# ── GitHub (fallback rule source) ──
GITHUB_TOKEN = _optional("GITHUB_TOKEN")
GITHUB_REPO_URL = _optional("GITHUB_REPO_URL")

# ── Validation rule source ──
VALIDATION_RULE_SOURCE = _optional("VALIDATION_RULE_SOURCE", "tooling")

# ── Jira ──
JIRA_BASE_URL = _require("JIRA_BASE_URL")
JIRA_PROJECT_KEY = _require("JIRA_PROJECT_KEY")
JIRA_EMAIL = _require("JIRA_EMAIL")
JIRA_API_TOKEN = _require("JIRA_API_TOKEN")
JIRA_ISSUE_TYPE = _optional("JIRA_ISSUE_TYPE", "Bug")

# ── MongoDB ──
MONGO_URI = _optional("MONGO_URI", "mongodb://localhost:27017")
MONGO_DB_NAME = _optional("MONGO_DB_NAME", "quopilot")

# ── Data retention (Mongo TTL windows, seconds) ──
# Retention limits for the three previously-unbounded collections. Each is a
# Mongo TTL `expireAfterSeconds` value, config-driven so the defaults are
# testable and tunable per deploy. See docs/deploy.md.
#   - escalations: TTL on `created_at` (the Mongo row is a pointer to the Jira
#     ticket, which persists at Atlassian regardless).
#   - users: inactivity TTL on `last_login`; a purged inactive user is
#     transparently re-created by the next login.
#   - org_credentials: inactivity TTL on `last_used_at`. The window exists here
#     now, but the TTL INDEX is deliberately deferred to a follow-up (these rows
#     hold live refresh tokens; see ensure_org_credentials_indexes).
ESCALATION_RETENTION_SECONDS = int(
    _optional("ESCALATION_RETENTION_SECONDS", str(180 * 24 * 60 * 60))  # 180 days
)
USER_RETENTION_SECONDS = int(
    _optional("USER_RETENTION_SECONDS", str(730 * 24 * 60 * 60))  # 24 months inactivity
)
ORG_CREDENTIALS_RETENTION_SECONDS = int(
    _optional("ORG_CREDENTIALS_RETENTION_SECONDS", str(180 * 24 * 60 * 60))  # 180 days inactivity
)

# ── Cache ──
CACHE_BACKEND = _optional("CACHE_BACKEND", "memory")
CACHE_TTL = _optional("CACHE_TTL", "3600")
REDIS_URL = _optional("REDIS_URL", "redis://localhost:6379/0")

# ── App environment ──
# Drives "fail fast in prod" checks. Set QUOPILOT_ENV=production in the deploy
# env (see fly.toml). Anything else (default) is treated as local/dev.
QUOPILOT_ENV = _optional("QUOPILOT_ENV", "development").lower()
IS_PRODUCTION = QUOPILOT_ENV == "production"

# ── Flask secret key (signed/encrypted cookies) ──
# Used as app.secret_key and to derive the encryption key for the OAuth PKCE
# state cookie (see salesforce/oauth.py + server/auth.py). The app runs under
# gunicorn with multiple workers and no shared memory, so PKCE state can't live
# in a per-process dict - it travels in a cookie keyed off this secret instead.
# REQUIRED in production (fail fast). A fixed dev default keeps local
# `python -m quopilot` zero-config; it must NOT be used in production.
if IS_PRODUCTION:
    FLASK_SECRET_KEY = _require("FLASK_SECRET_KEY")
else:
    FLASK_SECRET_KEY = _optional(
        "FLASK_SECRET_KEY", "dev-insecure-secret-key-change-me-in-prod"
    )

# ── Logging ──
LOG_LEVEL = _optional("LOG_LEVEL", "INFO")

# ── Webhooks / cache invalidation ──
WEBHOOK_SECRET = _optional("WEBHOOK_SECRET")
RULE_POLL_INTERVAL = _optional("RULE_POLL_INTERVAL", "300")

# ── Sync ──
_raw_object_types = _optional("SYNC_OBJECT_TYPES", "Account")
SYNC_OBJECT_TYPES = [t.strip() for t in _raw_object_types.split(",") if t.strip()]

# ── Anthropic (LLM fallback for formula explanations) ──
ANTHROPIC_API_KEY = _optional("ANTHROPIC_API_KEY")

# ── Disagreement record redaction (privacy) ──
# Controls how storage/disagreements.py minimizes the persisted record_state.
# Three modes:
#   "rule-fields" (default, redact-on): dynamic allowlist — keep only the values
#       of the fields the involved rule(s) reference (supplied by the caller);
#       every other field is retained by name but its value collapses to a shape
#       token. Privacy-by-default: SF errors fire on the user's UNSAVED page
#       edits, so the rule-referenced values are the diagnostic signal and are
#       irrecoverable from the saved SF record — keep them; the unrelated
#       scraped fields (customer/billing/shipping) are the sensitive bulk — mask.
#   "<comma,separated,API,names>": static allowlist — keep exactly those values.
#   "off": legacy truncate-only (no masking), for local debugging.
DISAGREEMENT_FIELD_REDACTION = _optional("DISAGREEMENT_FIELD_REDACTION", "rule-fields")

# ── LLM-fallback observability log (storage/llm_fallbacks.py) ──
# One row per branch where the DETERMINISTIC describer was judged inadequate,
# whether or not the LLM rewrite then succeeded. Drives the "where is the
# formula engine falling short?" backlog. 90-day retention matches error_events
# (long enough to spot a seasonal/rollout pattern, short enough to stay bounded).
LLM_FALLBACK_RETENTION_SECONDS = int(
    _optional("LLM_FALLBACK_RETENTION_SECONDS", str(90 * 24 * 60 * 60))  # 90 days
)
# Same three modes as DISAGREEMENT_FIELD_REDACTION, applied to the (already
# branch-scoped) field values. The allowlist here is narrower still: only the
# fields the ONE triggering branch references are ever collected.
LLM_FALLBACK_FIELD_REDACTION = _optional("LLM_FALLBACK_FIELD_REDACTION", "rule-fields")

# ── Feature flags ──
# Default `true` keeps dev / CI behavior unchanged. Production .env should set
# the surfaces that aren't ready for customers to `false`; gated endpoints
# return 404 (not 403) so a probing client sees "doesn't exist" not "forbidden".
QUOTE_HEALTH_ENABLED  = _optional("QUOTE_HEALTH_ENABLED",  "true").lower() == "true"
PRODUCT_RULES_ENABLED = _optional("PRODUCT_RULES_ENABLED", "true").lower() == "true"
PRICING_RULES_ENABLED = _optional("PRICING_RULES_ENABLED", "true").lower() == "true"

# ── Salesforce OAuth (end-user login) ──
SF_OAUTH_CLIENT_ID = _optional("SF_OAUTH_CLIENT_ID") or SF_CLIENT_ID
SF_OAUTH_CLIENT_SECRET = _require("SF_OAUTH_CLIENT_SECRET")
SF_OAUTH_REDIRECT_URI = _optional("SF_OAUTH_REDIRECT_URI", "http://localhost:5001/api/auth/callback")

# ── Refresh-token encryption at rest ──
# Fernet key (or comma-separated list, newest first, for rotation) used to
# encrypt org_credentials.refresh_token. Generate: Fernet.generate_key().
# Production MUST set this; if unset the token is stored PLAINTEXT with a loud
# warning (dev/CI convenience only). See docs/deploy.md. When a require-in-prod
# guard is wanted, elevate to _require under QUOPILOT_ENV == "production" the
# same way FLASK_SECRET_KEY is handled above.
SF_TOKEN_ENC_KEY = _optional("SF_TOKEN_ENC_KEY")

# The OAuth state cookie is marked Secure only when the redirect URI is HTTPS
# (i.e. production). Local dev runs over http://localhost, where a Secure cookie
# would never be sent back on the callback - so we relax it there automatically.
OAUTH_COOKIE_SECURE = SF_OAUTH_REDIRECT_URI.lower().startswith("https")

# ── Session tokens (request authentication) ──
# HS256 JWT session tokens are minted at the OAuth callback and verified in the
# /api before_request gate (salesforce/session_token.py, server/__init__.py).
# The signing key derives from FLASK_SECRET_KEY (domain-separated via HKDF) so
# any gunicorn worker can verify a token any other minted; SESSION_SIGNING_KEY
# overrides that derivation when a dedicated key is preferred.
SESSION_TTL_SECONDS = int(_optional("SESSION_TTL_SECONDS", "43200"))  # 12h
SESSION_SIGNING_KEY = _optional("SESSION_SIGNING_KEY")

# ── CORS allowlist ──
# The extension calls this API from three cross-origin surfaces: Salesforce
# Lightning pages (*.lightning.force.com), the CPQ Visualforce iframe
# (*.vf.force.com / *.visualforce.com), and the extension's own pages
# (chrome-extension://<id>). We use bearer tokens, not cookies, so credentials
# are never sent cross-origin and Access-Control-Allow-Credentials stays unset;
# the allowlist is defense-in-depth against arbitrary pages scripting the API.
# The extension id is pinned at deploy via CORS_EXTENSION_ORIGIN. The default is
# the current dev (unpacked) extension id; the published Web Store id may differ
# and is swapped in at deploy. CORS has no wildcard-subdomain syntax, so the
# force.com surfaces are compiled anchored regexes.
CORS_EXTENSION_ORIGIN = _optional(
    "CORS_EXTENSION_ORIGIN", "chrome-extension://jkijpemmbfceabieioemplggcgcpbfci"
)
CORS_ALLOWED_ORIGINS = [
    re.compile(r"^https://[a-z0-9.-]+\.lightning\.force\.com$"),
    re.compile(r"^https://[a-z0-9.-]+\.vf\.force\.com$"),
    re.compile(r"^https://[a-z0-9.-]+\.visualforce\.com$"),
    CORS_EXTENSION_ORIGIN,
]


# ── Production posture guard (fail closed) ──
# Refuse to boot in production when the security posture is misconfigured in a
# way _require() cannot catch. Scoped to genuine, zero-false-positive security
# misconfigurations so it never blocks a legitimate deploy. Pure + inspectable
# so it can be unit-tested without env/import gymnastics.
_INSECURE_SECRET_DEFAULT = "dev-insecure-secret-key-change-me-in-prod"


def production_posture_errors(
    *,
    is_production,
    flask_secret_key,
    oauth_cookie_secure,
    on_fly,  # bool: are we running on Fly (FLY_APP_NAME present)?
):
    """Return a list of fail-closed posture problems. Empty == safe to boot."""
    problems = []

    # Belt-and-suspenders for this guard's exact worry: deployed to Fly but the
    # prod posture never engaged because QUOPILOT_ENV wasn't set to production.
    if on_fly and not is_production:
        problems.append(
            "Running on Fly (FLY_APP_NAME set) but QUOPILOT_ENV is not "
            "'production' - the production security posture is not engaged. "
            "Set QUOPILOT_ENV=production."
        )

    if not is_production:
        return problems  # dev/local: nothing else is enforced

    # _require catches an *unset* secret; it cannot catch someone pasting the
    # known in-repo dev-default literal, which makes signed/encrypted cookies
    # forgeable. No escape hatch - this is never legitimate in production.
    if flask_secret_key == _INSECURE_SECRET_DEFAULT:
        problems.append(
            "FLASK_SECRET_KEY is the insecure dev default - set a fresh "
            "random value (openssl rand -hex 32)."
        )

    # A non-Secure auth-state cookie in production is a real downgrade.
    if not oauth_cookie_secure:
        problems.append(
            "OAUTH_COOKIE_SECURE is False (SF_OAUTH_REDIRECT_URI is not https) "
            "- the OAuth state cookie would be sent without the Secure flag."
        )

    return problems


_posture_problems = production_posture_errors(
    is_production=IS_PRODUCTION,
    flask_secret_key=FLASK_SECRET_KEY,
    oauth_cookie_secure=OAUTH_COOKIE_SECURE,
    on_fly=bool(os.getenv("FLY_APP_NAME")),
)
if _posture_problems:
    print(
        "ERROR: insecure production configuration - refusing to start:",
        file=sys.stderr,
    )
    for _p in _posture_problems:
        print(f"       - {_p}", file=sys.stderr)
    sys.exit(1)
