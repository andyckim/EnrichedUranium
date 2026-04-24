"""
Create a Jira ticket when a validation error is reported.
"""

import json
import requests
import config


def create_jira_ticket(record_id, rule, all_fields):
    """Create a Jira ticket for a reported validation error.

    Args:
        record_id: The Salesforce record ID that failed validation.
        rule: The validation rule name that triggered.
        all_fields: List of field dicts from the browser extension payload.

    Returns:
        Dict with 'key' (Jira issue key) and 'url' (browse link).
    """
    base_url = config.JIRA_BASE_URL.rstrip("/")
    project_key = config.JIRA_PROJECT_KEY

    fields_table = "\n".join(
        f"| {f.get('label', '')} | {f.get('value', '')} |"
        for f in all_fields
        if f.get("label")
    )
    description = (
        f"*Validation Rule:* {rule}\n"
        f"*Record ID:* {record_id}\n\n"
        f"h3. Field Values at Time of Error\n"
        f"|| Field || Value ||\n{fields_table}"
    )

    payload = {
        "fields": {
            "project": {"key": project_key},
            "summary": f"Validation error: {rule} on {record_id}",
            "description": description,
            "issuetype": {"name": getattr(config, "JIRA_ISSUE_TYPE", "Bug")},
        }
    }

    resp = requests.post(
        f"{base_url}/rest/api/2/issue",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Basic {_basic_auth()}",
        },
        data=json.dumps(payload),
        timeout=30,
    )

    if resp.status_code not in (200, 201):
        raise RuntimeError(f"Jira API error ({resp.status_code}): {resp.text}")

    data = resp.json()
    return {
        "key": data["key"],
        "url": f"{base_url}/browse/{data['key']}",
    }


def _basic_auth():
    """Build a Base64-encoded Basic auth string from config credentials."""
    import base64

    email = config.JIRA_EMAIL
    token = config.JIRA_API_TOKEN
    return base64.b64encode(f"{email}:{token}".encode()).decode()
