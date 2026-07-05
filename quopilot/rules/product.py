"""
Sync CPQ Product Rules from Salesforce into the cache, then look them up
locally to explain error toast messages from the browser extension.

Two-phase design:
  1. sync_product_rules() — called at startup and on demand via
     /api/sync-product-rules. Fetches all active validation-type product
     rules, their error conditions, and field labels from Salesforce,
     then stores them in the configured cache backend.
  2. process_product_error() — called per toast from the extension.
     Reads rules from cache (no Salesforce round-trip), matches by error
     message, and returns explanations with fixes.
"""

import logging
import re

import requests

from quopilot.rules.formula import _humanize_field
from quopilot.salesforce.api import API_VERSION
from quopilot.salesforce.auth import get_org_auth
from quopilot.storage import cache
from quopilot.storage.events import record_error_event

log = logging.getLogger("quopilot.rules.product")


# ── Salesforce fetchers (used only during sync) ──

def _sf_auth(org_id=None):
    """Return cached Salesforce credentials, refreshing if expired."""
    return get_org_auth(org_id)


def _sf_headers(access_token):
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }


def _sanitize_soql_id(value):
    """Strip anything that isn't a valid Salesforce ID character."""
    return re.sub(r'[^a-zA-Z0-9]', '', value or '')


def _fetch_all_product_rules(instance_url, access_token):
    """Fetch all active validation-type CPQ product rules via SOQL."""
    query = (
        "SELECT Id, Name, SBQQ__ErrorMessage__c, SBQQ__Type__c, "
        "SBQQ__ConditionsMet__c, SBQQ__Scope__c "
        "FROM SBQQ__ProductRule__c "
        "WHERE SBQQ__Active__c = true AND SBQQ__Type__c = 'Validation'"
    )
    url = f"{instance_url}/services/data/{API_VERSION}/query/"
    log.debug("Fetching product rules from %s", instance_url)
    resp = requests.get(
        url, headers=_sf_headers(access_token), params={"q": query}, timeout=30
    )
    if resp.status_code != 200:
        log.error("Product rule query failed (%d): %s", resp.status_code, resp.text)
        raise RuntimeError(f"Product rule query failed ({resp.status_code}): {resp.text}")
    records = resp.json().get("records", [])
    log.debug("Fetched %d product rule(s)", len(records))
    return records


def _fetch_error_conditions(instance_url, access_token, rule_id):
    """Fetch the error conditions for a specific product rule."""
    safe_id = _sanitize_soql_id(rule_id)
    query = (
        "SELECT Id, SBQQ__TestedField__c, SBQQ__Operator__c, "
        "SBQQ__FilterValue__c, SBQQ__TestedObject__c, SBQQ__FilterType__c "
        "FROM SBQQ__ErrorCondition__c "
        f"WHERE SBQQ__Rule__c = '{safe_id}'"
    )
    url = f"{instance_url}/services/data/{API_VERSION}/query/"
    resp = requests.get(
        url, headers=_sf_headers(access_token), params={"q": query}, timeout=30
    )
    if resp.status_code != 200:
        log.error("Error condition query failed for rule %s (%d): %s", rule_id, resp.status_code, resp.text)
        raise RuntimeError(f"Error condition query failed ({resp.status_code}): {resp.text}")
    records = resp.json().get("records", [])
    log.debug("Fetched %d error condition(s) for rule %s", len(records), rule_id)
    return records


def _fetch_field_labels(instance_url, access_token, object_type):
    """Fetch api_name -> label map for an object via the Describe API."""
    url = f"{instance_url}/services/data/{API_VERSION}/sobjects/{object_type}/describe"
    log.debug("Fetching field labels for %s", object_type)
    resp = requests.get(url, headers=_sf_headers(access_token), timeout=30)
    if resp.status_code != 200:
        log.warning("Describe failed for %s (%d) — skipping field labels", object_type, resp.status_code)
        return {}
    labels = {f["name"]: f["label"] for f in resp.json().get("fields", [])}
    log.debug("Fetched %d field label(s) for %s", len(labels), object_type)
    return labels


_TESTED_OBJECT_TO_API = {
    "Quote": "SBQQ__Quote__c",
    "Quote Line": "SBQQ__QuoteLine__c",
    "Product Option": "SBQQ__ProductOption__c",
    "Product": "Product2",
    "Pricebook Entry": "PricebookEntry",
    "Asset": "Asset",
}


def _collect_tested_objects(conditions):
    """Return the set of distinct SObject API names from error conditions."""
    objects = set()
    for cond in conditions:
        obj = cond.get("SBQQ__TestedObject__c", "")
        mapped = _TESTED_OBJECT_TO_API.get(obj)
        if mapped:
            objects.add(mapped)
    return objects


# ── Sync ──

def sync_product_rules(org_id=None):
    """Fetch all product rules + conditions + field labels from Salesforce
    and store them in the configured cache backend.

    Returns the number of rules synced.
    """
    log.info("Starting product rule sync (org=%s)", org_id or "global")
    access_token, instance_url = _sf_auth(org_id)
    rules = _fetch_all_product_rules(instance_url, access_token)

    all_conditions_by_rule = {}
    all_tested_objects = set()

    for rule in rules:
        conditions = _fetch_error_conditions(instance_url, access_token, rule["Id"])
        all_conditions_by_rule[rule["Id"]] = conditions
        all_tested_objects |= _collect_tested_objects(conditions)

    log.debug("Fetching field labels for %d tested object(s): %s", len(all_tested_objects), all_tested_objects)
    label_map = {}
    for obj_api in all_tested_objects:
        label_map.update(_fetch_field_labels(instance_url, access_token, obj_api))

    docs = []
    for rule in rules:
        conditions = all_conditions_by_rule[rule["Id"]]
        docs.append({
            "rule_id": rule["Id"],
            "name": rule.get("Name", ""),
            "error_message": (rule.get("SBQQ__ErrorMessage__c") or "").strip(),
            "type": rule.get("SBQQ__Type__c", ""),
            "conditions_met": rule.get("SBQQ__ConditionsMet__c", "All"),
            "scope": rule.get("SBQQ__Scope__c", ""),
            "conditions": [
                {
                    "condition_id": c.get("Id", ""),
                    "tested_object": c.get("SBQQ__TestedObject__c", ""),
                    "tested_field": c.get("SBQQ__TestedField__c", ""),
                    "operator": c.get("SBQQ__Operator__c", ""),
                    "filter_value": c.get("SBQQ__FilterValue__c", ""),
                    "filter_type": c.get("SBQQ__FilterType__c", ""),
                }
                for c in conditions
            ],
            "field_labels": {
                name: label_map[name]
                for c in conditions
                if c.get("SBQQ__TestedField__c", "") in label_map
                for name in [c["SBQQ__TestedField__c"]]
            },
        })

    cache.store_product_rules(docs, org_id=org_id)
    log.info("Product rule sync complete: %d rule(s) cached (org=%s)", len(docs), org_id or "global")
    return len(docs)


# ── Matching & explanation (reads from cache only) ──

_OPERATOR_MAP = {
    "equals": "is",
    "not equals": "is not",
    "less than": "is less than",
    "greater than": "is greater than",
    "less or equals": "is at most",
    "greater or equals": "is at least",
    "starts with": "starts with",
    "ends with": "ends with",
    "contains": "contains",
}


def _describe_operator(operator):
    """Convert a CPQ condition operator to plain English."""
    return _OPERATOR_MAP.get((operator or "").lower(), operator or "is")


def _match_rule(error_text, rules):
    """Find the rule whose error message best matches the toast text.

    CPQ toasts are formatted as "<ProductCode> <ErrorMessage>", so we check
    that the toast ends with the rule's error message and pick the longest
    match to avoid partial overlaps.
    """
    candidates = []
    for rule in rules:
        msg = rule.get("error_message", "")
        if msg and error_text.endswith(msg):
            candidates.append((len(msg), rule))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def _describe_conditions(conditions, conditions_met="All", label_map=None):
    """Generate a plain-English explanation from product rule error conditions."""
    if not conditions:
        return "No specific conditions could be determined for this rule."

    parts = []
    for cond in conditions:
        obj = cond.get("tested_object", "")
        field = _humanize_field(cond.get("tested_field", ""), label_map)
        op = _describe_operator(cond.get("operator", ""))
        value = cond.get("filter_value", "")
        prefix = f"{obj} " if obj else ""
        parts.append(f'{prefix}{field} {op} "{value}"')

    joiner = ", and " if conditions_met == "All" else ", or "
    return f"This rule triggers when {joiner.join(parts)}."


def _suggest_fixes(conditions, label_map=None):
    """Generate suggested fixes based on the rule's error conditions."""
    suggestions = []
    for cond in conditions:
        field = _humanize_field(cond.get("tested_field", ""), label_map)
        op = (cond.get("operator") or "").lower()
        value = cond.get("filter_value", "")

        if op == "equals":
            suggestions.append(f'Change {field} to a value other than "{value}"')
        elif op == "not equals":
            suggestions.append(f'Set {field} to "{value}"')
        elif op in ("less than", "less or equals"):
            suggestions.append(f"Increase {field} above {value}")
        elif op in ("greater than", "greater or equals"):
            suggestions.append(f"Decrease {field} below {value}")
        else:
            suggestions.append(f'Modify {field} so it does not {op} "{value}"')

    return suggestions


def process_product_error(payload, org_id=None, salesforce_user_id=None):
    """Match a product rule error toast against cached rules and return
    an explanation with fixes.

    If the cache is empty (first request before any sync has run),
    performs a one-time sync from Salesforce to populate it.

    Args:
        payload: Dict with 'errorMessage' (toast text) and optional context.
        org_id: Salesforce organization ID for tenant isolation.
        salesforce_user_id: Caller's SF user id for the admin dashboard's
            top-reps aggregation. None if unauthenticated.

    Returns:
        Dict with 'errors' list, each containing rule info, explanation, and fixes.
    """
    error_message = (payload.get("errorMessage") or "").strip()
    if not error_message:
        log.debug("Empty errorMessage in payload — returning no errors")
        return {"errors": []}

    log.info("Processing product error: '%s' (org=%s)", error_message[:80], org_id or "global")

    # Fail loud, never silent: reading cached rules requires a real org. The
    # cache boundary (cache._ns) raises on a falsy org_id; this guard returns a
    # graceful degraded result instead of a 500. Unreachable once the auth gate
    # rejects no-org tokens; defense-in-depth. (See the evaluation_status
    # contract in rules/validation.py.)
    if not org_id:
        log.warning("Degraded /api/explain-product-error: no org — cache access requires a real org")
        return {"errors": [], "evaluation_status": "degraded", "degraded_reason": "no_org"}

    rules = cache.load_product_rules(org_id=org_id)

    if not rules:
        log.info("Product rule cache empty — triggering lazy sync (org=%s)", org_id or "global")
        sync_product_rules(org_id=org_id)
        rules = cache.load_product_rules(org_id=org_id)

    log.debug("Matching error against %d cached product rule(s)", len(rules))
    matched = _match_rule(error_message, rules)
    if not matched:
        log.info("No matching product rule found for: '%s'", error_message[:80])
        return {"errors": []}

    log.info("Matched product rule: '%s' (rule_id=%s)", matched.get("name"), matched.get("rule_id"))

    record_error_event(
        org_id=org_id,
        rule_name=matched.get("name") or "",
        kind="product",
        object_type=None,
        salesforce_user_id=salesforce_user_id,
        record_id=None,
        error_message=error_message,
    )

    conditions = matched.get("conditions", [])
    conditions_met = matched.get("conditions_met", "All")
    label_map = matched.get("field_labels", {})

    description = _describe_conditions(conditions, conditions_met, label_map)
    fixes = _suggest_fixes(conditions, label_map)

    rule_msg = matched.get("error_message", "")
    product_code = error_message[: -len(rule_msg)].strip() if rule_msg else ""

    return {
        "errors": [{
            "rule": matched.get("name", ""),
            "message": description,
            "error_message": rule_msg,
            "product_code": product_code,
            "conditions": [
                {
                    "tested_object": c.get("tested_object", ""),
                    "tested_field": _humanize_field(
                        c.get("tested_field", ""), label_map),
                    "operator": c.get("operator", ""),
                    "value": c.get("filter_value", ""),
                }
                for c in conditions
            ],
            "suggestions": fixes,
        }],
    }
