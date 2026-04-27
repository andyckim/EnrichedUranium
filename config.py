"""Load and validate configuration from environment variables (.env file)."""

import os
import sys
from dotenv import load_dotenv

load_dotenv()


def _require(name):
    """Return an env var's value or exit with an error if it's missing."""
    value = os.getenv(name, "")
    if not value:
        print(f"ERROR: Required environment variable {name} is not set.", file=sys.stderr)
        print(f"       Copy .env.example to .env and fill in your values.", file=sys.stderr)
        sys.exit(1)
    return value


def _optional(name, default=""):
    """Return an env var's value, falling back to a default."""
    return os.getenv(name, default)


# ── Salesforce JWT Bearer flow ──
SF_ACCESS_TOKEN = _optional("SF_ACCESS_TOKEN")
SF_INSTANCE_URL = _optional("SF_INSTANCE_URL")
SF_CLIENT_ID = _require("SF_CLIENT_ID")
SF_USERNAME = _require("SF_USERNAME")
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

# ── Salesforce OAuth (end-user login) ──
SF_OAUTH_CLIENT_ID = _optional("SF_OAUTH_CLIENT_ID") or SF_CLIENT_ID
SF_OAUTH_CLIENT_SECRET = _require("SF_OAUTH_CLIENT_SECRET")
SF_OAUTH_REDIRECT_URI = _optional("SF_OAUTH_REDIRECT_URI", "http://localhost:5001/api/auth/callback")
