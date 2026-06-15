"""Load and validate configuration from environment variables (.env file)."""

import os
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


# ── Salesforce JWT Bearer flow ──
SF_ACCESS_TOKEN = _optional("SF_ACCESS_TOKEN")
SF_INSTANCE_URL = _optional("SF_INSTANCE_URL")
SF_CLIENT_ID = _require("SF_CLIENT_ID")
SF_USERNAME = _optional("SF_USERNAME")
SF_PRIVATE_KEY_FILE = _optional("SF_PRIVATE_KEY_FILE", "private.pem")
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

# ── Cache ──
CACHE_BACKEND = _optional("CACHE_BACKEND", "memory")
CACHE_TTL = _optional("CACHE_TTL", "3600")
REDIS_URL = _optional("REDIS_URL", "redis://localhost:6379/0")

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
