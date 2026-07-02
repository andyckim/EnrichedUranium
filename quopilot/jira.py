"""Create and track Jira tickets for escalated validation errors."""

import base64
import json
import logging
from datetime import datetime, timezone

import requests

from quopilot import config
from quopilot.metrics import escalations_total
from quopilot.storage.db import get_escalations

log = logging.getLogger("quopilot.jira")


def ensure_escalation_indexes():
    """Create indexes for the escalations collection. Idempotent — Mongo's
    create_index is a no-op if the index already exists with matching spec.

    TTL on `created_at` bounds retention (config.ESCALATION_RETENTION_SECONDS,
    180 days by default). The Mongo row is only a pointer to the Jira ticket,
    which persists at Atlassian regardless, so expiring it just trims the
    extension's "my escalations" list. The composite index backs the read path
    (get_user_escalations filters on salesforce_id, sorts created_at desc)."""
    coll = get_escalations()
    coll.create_index("created_at", expireAfterSeconds=config.ESCALATION_RETENTION_SECONDS)
    coll.create_index([("salesforce_id", 1), ("created_at", -1)])
    log.debug("Ensured escalations indexes (TTL %ds)", config.ESCALATION_RETENTION_SECONDS)


def _build_description(record_id, rule, all_fields, error_message=None):
    """Build an Atlassian Document Format description."""
    table_rows = []
    for f in all_fields:
        label = f.get("label")
        if not label:
            continue
        value = f.get("value")
        table_rows.append({
            "type": "tableRow",
            "content": [
                {"type": "tableCell", "content": [
                    {"type": "paragraph", "content": [
                        {"type": "text", "text": label}
                    ]}
                ]},
                {"type": "tableCell", "content": [
                    {"type": "paragraph", "content": [
                        {"type": "text", "text": str(value) if value is not None else ""}
                    ]}
                ]},
            ],
        })

    table_header = {
        "type": "tableRow",
        "content": [
            {"type": "tableHeader", "content": [
                {"type": "paragraph", "content": [
                    {"type": "text", "text": "Field", "marks": [{"type": "strong"}]}
                ]}
            ]},
            {"type": "tableHeader", "content": [
                {"type": "paragraph", "content": [
                    {"type": "text", "text": "Value", "marks": [{"type": "strong"}]}
                ]}
            ]},
        ],
    }

    content = []

    if rule:
        content.append({"type": "paragraph", "content": [
            {"type": "text", "text": "Validation Rule: ", "marks": [{"type": "strong"}]},
            {"type": "text", "text": rule},
        ]})

    content.append({"type": "paragraph", "content": [
        {"type": "text", "text": "Record ID: ", "marks": [{"type": "strong"}]},
        {"type": "text", "text": record_id or ""},
    ]})

    if error_message:
        content.append({"type": "paragraph", "content": [
            {"type": "text", "text": "Salesforce Error: ", "marks": [{"type": "strong"}]},
            {"type": "text", "text": error_message},
        ]})

    content.append({"type": "expand", "attrs": {"title": "Field Values at Time of Error"}, "content": [
        {"type": "table", "attrs": {"layout": "default"}, "content": [
            table_header,
            *table_rows,
        ]},
    ]})

    return {"version": 1, "type": "doc", "content": content}


def _basic_auth():
    """Build a Base64-encoded Basic auth string from config credentials."""
    email = config.JIRA_EMAIL
    token = config.JIRA_API_TOKEN
    return base64.b64encode(f"{email}:{token}".encode()).decode()


def create_jira_ticket(record_id, rule, all_fields, salesforce_id=None, org_id=None, error_message=None):
    """Create a Jira ticket and store the escalation in MongoDB.

    Args:
        record_id: The Salesforce record ID that failed validation.
        rule: The validation rule name that triggered.
        all_fields: List of field dicts from the browser extension payload.
        salesforce_id: The Salesforce user ID of the person reporting.

    Returns:
        Dict with 'key' (Jira issue key) and 'url' (browse link).
    """
    base_url = config.JIRA_BASE_URL.rstrip("/")
    project_key = config.JIRA_PROJECT_KEY

    log.info("Creating Jira ticket: rule='%s' recordId=%s project=%s", rule, record_id, project_key)

    summary = f"Validation error: {rule} on {record_id}" if rule else f"Unmatched validation error on {record_id}"
    payload = {
        "fields": {
            "project": {"key": project_key},
            "summary": summary,
            "description": _build_description(record_id, rule, all_fields, error_message=error_message),
            "issuetype": {"name": getattr(config, "JIRA_ISSUE_TYPE", "Bug")},
        }
    }

    api_url = f"{base_url}/rest/api/3/issue"
    log.debug("POST %s", api_url)

    resp = requests.post(
        api_url,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Basic {_basic_auth()}",
        },
        data=json.dumps(payload),
        timeout=30,
    )

    if resp.status_code not in (200, 201):
        log.error("Jira API error (%d): %s", resp.status_code, resp.text)
        raise RuntimeError(f"Jira API error ({resp.status_code}): {resp.text}")

    data = resp.json()
    jira_key = data["key"]
    jira_url = f"{base_url}/browse/{jira_key}"

    log.info("Created Jira ticket %s — %s", jira_key, jira_url)

    # Increment Prometheus metric
    escalations_total.labels(
        salesforce_id=salesforce_id or "unknown",
        org_id=org_id or "global",
    ).inc()

    get_escalations().insert_one({
        "salesforce_id": salesforce_id,
        "record_id": record_id,
        "rule": rule,
        "jira_key": jira_key,
        "jira_url": jira_url,
        "created_at": datetime.now(timezone.utc),
    })
    log.debug("Stored escalation record for %s (sf_id=%s)", jira_key, salesforce_id)

    return {
        "key": jira_key,
        "url": jira_url,
    }


def get_jira_status(jira_key):
    """Fetch the current status of a Jira issue."""
    base_url = config.JIRA_BASE_URL.rstrip("/")
    log.debug("Fetching status for %s", jira_key)
    resp = requests.get(
        f"{base_url}/rest/api/3/issue/{jira_key}?fields=status",
        headers={
            "Authorization": f"Basic {_basic_auth()}",
            "Accept": "application/json",
        },
        timeout=15,
    )
    if resp.status_code != 200:
        log.warning("Failed to fetch status for %s (%d)", jira_key, resp.status_code)
        return "Unknown"
    status = resp.json().get("fields", {}).get("status", {}).get("name", "Unknown")
    log.debug("Status for %s: %s", jira_key, status)
    return status


def get_user_escalations(salesforce_id):
    """Return all escalations for a user, enriched with current Jira status."""
    log.info("Fetching escalations for sf_id=%s", salesforce_id)
    escalations = list(
        get_escalations()
        .find({"salesforce_id": salesforce_id})
        .sort("created_at", -1)
    )

    log.debug("Found %d escalation(s) for sf_id=%s", len(escalations), salesforce_id)

    for esc in escalations:
        esc["_id"] = str(esc["_id"])
        esc["created_at"] = esc["created_at"].isoformat()
        esc["status"] = get_jira_status(esc["jira_key"])

    return escalations
