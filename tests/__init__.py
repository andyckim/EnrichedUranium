"""Test package init.

`quopilot.config` calls `sys.exit(1)` at import time for any missing required
env var (SF_CLIENT_ID, the Jira creds, the OAuth secret). The unittest suite is
hermetic - it mocks Salesforce/Jira/network - so it has no real credentials and
no `.env` in CI. Seed placeholder values here, before any test module imports
config, so the suite is importable. `setdefault` means a real environment or
`.env` still wins; these only fill gaps.
"""

import os

for _name in (
    "SF_CLIENT_ID",
    "JIRA_BASE_URL",
    "JIRA_PROJECT_KEY",
    "JIRA_EMAIL",
    "JIRA_API_TOKEN",
    "SF_OAUTH_CLIENT_SECRET",
):
    os.environ.setdefault(_name, "test-placeholder")
