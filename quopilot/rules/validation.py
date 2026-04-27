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

import requests

from quopilot import config
from quopilot.salesforce.api import API_VERSION
from quopilot.salesforce.auth import get_cached_auth
from quopilot.storage import cache
from quopilot.rules.formula import (
    explain_validation_errors,
    get_validation_error_details,
    fetch_validation_rules,
    fetch_validation_rules_tooling,
)


# ── Salesforce fetchers (used only during sync) ──

def _fetch_label_map(instance_url, access_token, object_type):
    """Fetch the object's Describe metadata and return a label -> API-name map."""
    url = f"{instance_url}/services/data/{API_VERSION}/sobjects/{object_type}/describe"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    resp = requests.get(url, headers=headers, timeout=30)
    if resp.status_code != 200:
        raise RuntimeError(f"Describe failed ({resp.status_code}): {resp.text}")

    label_map = {}
    for field in resp.json()["fields"]:
        label_map[field["label"]] = field["name"]
    return label_map


# ── Sync ──

def sync_validation_rules(object_type=None):
    """Fetch validation rules from Salesforce and store in the cache.

    If object_type is provided, syncs only that object. Otherwise syncs
    all object types that have been previously cached.

    Returns the number of rules synced.
    """
    access_token, instance_url = get_cached_auth()

    object_types = [object_type] if object_type else cache.get_cached_object_types()
    if not object_types:
        return 0

    total = 0
    source = getattr(config, "VALIDATION_RULE_SOURCE", "tooling")

    for obj in object_types:
        if source == "github":
            github_token = getattr(config, "GITHUB_TOKEN", None)
            rules = fetch_validation_rules(config.GITHUB_REPO_URL, obj, github_token)
        else:
            rules = fetch_validation_rules_tooling(instance_url, access_token, obj)

        cache.store_validation_rules(obj, rules)
        total += len(rules)

    return total


def sync_field_metadata(object_type=None):
    """Fetch field metadata (label -> API name) from the Describe API and cache it.

    If object_type is provided, syncs only that object. Otherwise syncs
    all object types that have been previously cached.

    Returns the number of object types synced.
    """
    access_token, instance_url = get_cached_auth()

    object_types = [object_type] if object_type else cache.get_cached_object_types()
    if not object_types:
        return 0

    for obj in object_types:
        label_map = _fetch_label_map(instance_url, access_token, obj)
        cache.store_field_metadata(obj, label_map)

    return len(object_types)


# ── Cached lookups ──

def _get_cached_rules(object_type):
    """Load validation rules for an object type from the cache.

    If no rules are cached for this object type, syncs from Salesforce first.
    """
    rules = cache.load_validation_rules(object_type)
    if not rules:
        sync_validation_rules(object_type)
        rules = cache.load_validation_rules(object_type)
    return rules


def _get_cached_label_map(object_type):
    """Load field metadata for an object type from the cache.

    If no metadata is cached for this object type, syncs from Salesforce first.
    """
    label_map = cache.load_field_metadata(object_type)
    if not label_map:
        sync_field_metadata(object_type)
        label_map = cache.load_field_metadata(object_type)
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


def update_record_with_error(record, highlighted_fields):
    """Overwrite record values with the highlighted (errored) field values."""
    for field in highlighted_fields:
        name = field.get("name")
        if name and name in record:
            record[name] = field.get("value")
    return record


def process_payload(payload):
    """Take a content.js validation-error payload, convert it to a
    Salesforce record, and return the validation error explanation.

    Reads validation rules and field metadata from the cache.

    Returns:
        A dict with 'explanation' (string) and 'errors' (structured list).
    """
    object_type = payload.get("objectType")
    if not object_type:
        return "Error: payload is missing objectType."

    label_map = _get_cached_label_map(object_type)
    record = payload_to_record(payload)

    for label, api_name in label_map.items():
        if label in record and api_name not in record:
            record[api_name] = record[label]

    highlighted_fields = payload.get("highlightedFields")
    if highlighted_fields:
        record = update_record_with_error(record, highlighted_fields)

    api_to_label = {v: k for k, v in label_map.items()}
    is_new = payload.get("recordId") is None

    rules = _get_cached_rules(object_type)

    errors = get_validation_error_details(record, rules, is_new=is_new, label_map=api_to_label)

    for error in errors:
        for field in error['fields']:
            field['label'] = api_to_label.get(field['api_name'], field['api_name'])

    explanation = explain_validation_errors(record, rules, is_new=is_new, label_map=api_to_label)

    return {
        'explanation': explanation,
        'errors': errors,
    }
