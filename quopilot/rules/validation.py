"""
Sync validation rules and field metadata from Salesforce into the cache,
then use the cached data to explain validation errors from the browser extension.

Two-phase design (same pattern as product.py):
  1. sync_validation_rules() / sync_field_metadata() — called at startup and
     on demand via /api/sync-validation-rules. Fetches from Salesforce and
     stores in the configured cache backend.
  2. process_payload() — called per error from the extension. Reads rules and
     metadata from cache (no Salesforce round-trip), evaluates the formula
     against the record, and returns explanations with fixes.
"""

import logging

import requests

from quopilot import config
from quopilot.salesforce.api import API_VERSION
from quopilot.salesforce.auth import get_cached_auth, get_org_auth
from quopilot.storage import cache
from quopilot.metrics import rule_triggers, explain_duration, sync_duration
from quopilot.rules.formula import (
    explain_validation_errors,
    get_validation_error_details,
    get_at_risk_details,
    fetch_validation_rules,
    fetch_validation_rules_tooling,
)

log = logging.getLogger("quopilot.rules.validation")


# ── Salesforce fetchers (used only during sync) ──

def _fetch_label_map(instance_url, access_token, object_type):
    """Fetch the object's Describe metadata and return a label -> API-name map."""
    url = f"{instance_url}/services/data/{API_VERSION}/sobjects/{object_type}/describe"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    log.debug("Fetching field metadata for %s from %s", object_type, instance_url)
    resp = requests.get(url, headers=headers, timeout=30)
    if resp.status_code != 200:
        log.error("Describe failed for %s (%d): %s", object_type, resp.status_code, resp.text)
        raise RuntimeError(f"Describe failed ({resp.status_code}): {resp.text}")

    label_map = {}
    for field in resp.json()["fields"]:
        label_map[field["label"]] = field["name"]
    log.debug("Fetched %d field(s) for %s", len(label_map), object_type)
    return label_map


# ── Sync ──

def sync_validation_rules(object_type=None, org_id=None):
    """Fetch validation rules from Salesforce and store in the cache.

    If object_type is provided, syncs only that object. Otherwise syncs
    all object types that have been previously cached.

    Returns the number of rules synced.
    """
    access_token, instance_url = get_org_auth(org_id)

    object_types = [object_type] if object_type else cache.get_cached_object_types(org_id=org_id)
    if not object_types:
        log.debug("No object types to sync validation rules for (org=%s)", org_id or "global")
        return 0

    log.info("Starting validation rule sync for %s (org=%s)", object_types, org_id or "global")
    _org_label = org_id or "global"

    total = 0
    source = getattr(config, "VALIDATION_RULE_SOURCE", "tooling")

    for obj in object_types:

        # Increment Prometheus metric for sync duration
        with sync_duration.labels(sync_type="validation_rules", org_id=_org_label).time():
            if source == "github":
                log.debug("Fetching validation rules for %s from GitHub", obj)
                github_token = getattr(config, "GITHUB_TOKEN", None)
                rules = fetch_validation_rules(config.GITHUB_REPO_URL, obj, github_token)
            else:
                log.debug("Fetching validation rules for %s from Tooling API", obj)
                rules = fetch_validation_rules_tooling(instance_url, access_token, obj)

        cache.store_validation_rules(obj, rules, org_id=org_id)
        log.info("Synced %d validation rule(s) for %s (org=%s)", len(rules), obj, org_id or "global")
        total += len(rules)

    return total


def sync_field_metadata(object_type=None, org_id=None):
    """Fetch field metadata (label -> API name) from the Describe API and cache it.

    If object_type is provided, syncs only that object. Otherwise syncs
    all object types that have been previously cached.

    Returns the number of object types synced.
    """
    access_token, instance_url = get_org_auth(org_id)

    object_types = [object_type] if object_type else cache.get_cached_object_types(org_id=org_id)
    if not object_types:
        log.debug("No object types to sync field metadata for (org=%s)", org_id or "global")
        return 0

    log.info("Starting field metadata sync for %s (org=%s)", object_types, org_id or "global")

    for obj in object_types:
        label_map = _fetch_label_map(instance_url, access_token, obj)
        cache.store_field_metadata(obj, label_map, org_id=org_id)
        log.info("Synced %d field(s) for %s (org=%s)", len(label_map), obj, org_id or "global")

    return len(object_types)


# ── Cached lookups ──

def _get_cached_rules(object_type, org_id=None):
    """Load validation rules for an object type from the cache.

    If no rules are cached for this object type, syncs from Salesforce first.
    """
    rules = cache.load_validation_rules(object_type, org_id=org_id)
    if not rules:
        log.info("Validation rule cache miss for %s — triggering lazy sync (org=%s)", object_type, org_id or "global")
        sync_validation_rules(object_type, org_id=org_id)
        rules = cache.load_validation_rules(object_type, org_id=org_id)
    else:
        log.debug("Validation rule cache hit for %s: %d rule(s) (org=%s)", object_type, len(rules), org_id or "global")
    return rules


def _get_cached_label_map(object_type, org_id=None):
    """Load field metadata for an object type from the cache.

    If no metadata is cached for this object type, syncs from Salesforce first.
    """
    label_map = cache.load_field_metadata(object_type, org_id=org_id)
    if not label_map:
        log.info("Field metadata cache miss for %s — triggering lazy sync (org=%s)", object_type, org_id or "global")
        sync_field_metadata(object_type, org_id=org_id)
        label_map = cache.load_field_metadata(object_type, org_id=org_id)
    else:
        log.debug("Field metadata cache hit for %s: %d field(s) (org=%s)", object_type, len(label_map), org_id or "global")
    return label_map


# ── Payload processing (reads from cache only) ──

def payload_to_record(payload):
    """Convert a content.js payload into a Salesforce record dict."""
    object_type = payload.get("objectType")
    record_id = payload.get("recordId")

    record = {
        "attributes": {
            "type": object_type,
            "url": f"/services/data/{API_VERSION}/sobjects/{object_type}/{record_id}",
        },
        "Id": record_id,
    }

    for field in payload.get("allFields", []):
        label = field.get("label")
        if label:
            record[label] = field.get("value")

    return record


def process_payload(payload, org_id=None):
    """Take a content.js validation-error payload, convert it to a
    Salesforce record, and return the validation error explanation.

    Reads validation rules and field metadata from the cache.

    Returns:
        A dict with 'explanation' (string) and 'errors' (structured list).
    """
    object_type = payload.get("objectType")
    if not object_type:
        log.warning("Payload missing objectType")
        return "Error: payload is missing objectType."

    record_id = payload.get("recordId")
    field_count = len(payload.get("allFields", []))
    is_new = record_id is None
    log.info("Processing validation error: objectType=%s recordId=%s fields=%d isNew=%s (org=%s)",
             object_type, record_id, field_count, is_new, org_id or "global")

    label_map = _get_cached_label_map(object_type, org_id=org_id)
    record = payload_to_record(payload)

    for label, api_name in label_map.items():
        if label in record and api_name not in record:
            record[api_name] = record[label]

    api_to_label = {v: k for k, v in label_map.items()}

    error_messages = set(m.strip() for m in payload.get("errorMessages", []) if m and m.strip())
    candidate_rules = cache.load_rules_by_messages(object_type, error_messages, org_id=org_id)
    if candidate_rules:
        log.info("Matched %d rule(s) by error message — skipping full rule scan (org=%s)", len(candidate_rules), org_id or "global")
        rules = candidate_rules
    else:
        rules = _get_cached_rules(object_type, org_id=org_id)

    log.debug("Evaluating %d validation rule(s) against record", len(rules))

    # Increment Prometheus metric for explanation request time
    with explain_duration.labels(object_type=object_type).time():
        errors = get_validation_error_details(record, rules, is_new=is_new, label_map=api_to_label)
        explanation = explain_validation_errors(errors, object_type=object_type, rule_count=len(rules))

    for error in errors:
        for field in error['fields']:
            field['label'] = api_to_label.get(field['api_name'], field['api_name'])

        # Increment Prometheus metric
        rule_triggers.labels(
            rule_name=error.get("rule", "unknown"),
            object_type=object_type,
            org_id=org_id or "global",
        ).inc()

    if not errors:
        raw_messages = [m for m in payload.get("errorMessages", []) if m]
        if raw_messages:
            log.warning("No rules matched for %s/%s — returning unmatched fallback", object_type, record_id)
            errors = [{
                'rule': None,
                'message': ' '.join(raw_messages),
                'triggered_branches': [],
                'fields': [],
                'unmatched': True,
            }]

    log.info("Validation analysis complete: %d triggered rule(s) for %s/%s", len(errors), object_type, record_id)

    return {
        'explanation': explanation,
        'errors': errors,
    }


def process_health_payload(payload, org_id=None):
    """Evaluate current field values against all cached rules and return health status.

    Returns:
        Dict with:
          - 'status': 'green' | 'yellow' | 'red'
          - 'failing': list of rules currently firing (would fail on save)
          - 'at_risk': list of rules one field change away from firing
    """
    object_type = payload.get("objectType")
    if not object_type:
        return {"status": "green", "failing": [], "at_risk": []}

    record_id = payload.get("recordId")
    is_new = record_id is None
    log.info("Health check: objectType=%s recordId=%s (org=%s)", object_type, record_id, org_id or "global")

    label_map = _get_cached_label_map(object_type, org_id=org_id)
    record = payload_to_record(payload)

    for label, api_name in label_map.items():
        if label in record and api_name not in record:
            record[api_name] = record[label]

    api_to_label = {v: k for k, v in label_map.items()}
    rules = _get_cached_rules(object_type, org_id=org_id)

    failing = get_validation_error_details(record, rules, is_new=is_new, label_map=api_to_label)
    for error in failing:
        for field in error['fields']:
            field['label'] = api_to_label.get(field['api_name'], field['api_name'])

    at_risk = get_at_risk_details(record, rules, is_new=is_new, label_map=api_to_label)

    if failing:
        status = 'red'
    elif at_risk:
        status = 'yellow'
    else:
        status = 'green'

    log.info("Health check result: status=%s failing=%d at_risk=%d", status, len(failing), len(at_risk))

    return {
        'status': status,
        'failing': failing,
        'at_risk': at_risk,
    }
