"""Create and track Jira tickets for escalated validation errors."""

import base64
import json
import logging
from datetime import datetime, timezone

import requests

from quopilot import config
from quopilot.metrics import escalations_total
from quopilot.rules.formula import (
    extract_fields,
    extract_prior_value_fields,
    parse_formula,
)
from quopilot.storage import cache
from quopilot.storage.db import get_escalations

log = logging.getLogger("quopilot.jira")


def _resolve_rule_field_apis(rule, object_type, org_id):
    """Return the set of field API names the named validation rule references
    (formula fields ∪ PRIORVALUE/ISCHANGED fields), or None when it can't be
    resolved from cache (no rule/object_type, rule not cached, unparseable
    formula). Callers treat None as "omit the field-value table" — never as
    "ship every scraped field."""
    if not rule or not object_type:
        return None
    rules = cache.load_validation_rules(object_type, org_id=org_id)
    formula = next((r.get("formula") for r in rules if r.get("name") == rule), None)
    if not formula:
        return None
    try:
        node = parse_formula(formula)
    except Exception:
        log.warning("Jira escalation: failed to parse formula for rule='%s'", rule)
        return None
    return extract_fields(node) | extract_prior_value_fields(node)


def _filter_fields_by_allowlist(all_fields, allowlist_apis, label_map):
    """Pure label↔API reconciliation. `all_fields` are scraped {label, value}
    pairs (labels, not API names); `allowlist_apis` is the rule's referenced
    API-name set; `label_map` is the cached label→API map. Keep the entries
    whose field resolves into the allowlist (label→API via label_map, or the
    label itself when it is already an API name); drop the rest entirely."""
    kept = []
    for f in all_fields:
        label = f.get("label")
        if not label:
            continue
        api = label_map.get(label, label)
        if api in allowlist_apis or label in allowlist_apis:
            kept.append(f)
    return kept


def _scope_fields_to_rule(all_fields, rule, object_type, org_id):
    """Filter scraped {label, value} fields down to only those the fired rule
    references. Returns [] — meaning "omit the field-value table" — whenever the
    rule's referenced fields can't be resolved or none of them were scraped.
    Privacy-safe degradation: never falls back to leaking the full scraped set."""
    allowlist = _resolve_rule_field_apis(rule, object_type, org_id)
    if not allowlist:
        if all_fields:
            log.info(
                "Jira escalation: rule='%s' fields unresolved (object=%s org=%s); "
                "omitting field-value table, %d scraped field(s) dropped",
                rule, object_type, org_id or "_global", len(all_fields),
            )
        return []
    label_map = cache.load_field_metadata(object_type, org_id=org_id) or {}
    kept = _filter_fields_by_allowlist(all_fields or [], allowlist, label_map)
    if not kept and all_fields:
        log.info(
            "Jira escalation: none of %d scraped field(s) matched rule='%s' "
            "referenced fields; omitting field-value table",
            len(all_fields), rule,
        )
    return kept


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


def _build_description(record_id, rule, all_fields, object_type=None, org_id=None, error_message=None):
    """Build an Atlassian Document Format description.

    The "Field Values at Time of Error" table is scoped to ONLY the fields the
    fired `rule` references. Salesforce CPQ validation errors fire on the user's
    unsaved, in-progress page edits, so those triggering values live only in the
    scraped page data at that moment — they are NOT in the saved SF record and a
    triager cannot recover them by opening the record. The rule's referenced
    fields are therefore genuinely needed; every OTHER scraped field (customer
    name, addresses, contact email, unrelated custom fields) is dropped entirely
    so Atlassian's indefinitely-retained ticket body carries the minimum. When
    the rule's fields can't be resolved (rule/formula not cached, no object_type,
    or none were scraped), the table is omitted rather than emitted empty — and
    never falls back to the full scraped set."""
    scoped_fields = _scope_fields_to_rule(all_fields, rule, object_type, org_id)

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

    if scoped_fields:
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
        table_rows = []
        for f in scoped_fields:
            label = f.get("label")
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


def create_jira_ticket(record_id, rule, all_fields, salesforce_id=None, org_id=None,
                       object_type=None, error_message=None):
    """Create a Jira ticket and store the escalation in MongoDB.

    Args:
        record_id: The Salesforce record ID that failed validation.
        rule: The validation rule name that triggered.
        all_fields: List of field dicts from the browser extension payload.
        salesforce_id: The Salesforce user ID of the person reporting.
        org_id: Tenant namespace for resolving the rule's formula + field map.
        object_type: SF object the rule belongs to; needed (with org_id) to
            resolve the fired rule's referenced fields so the ticket's field
            table can be scoped to just those. When unavailable, the table is
            omitted (privacy-safe) rather than shipping all scraped fields.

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
            "description": _build_description(
                record_id, rule, all_fields,
                object_type=object_type, org_id=org_id, error_message=error_message,
            ),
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
