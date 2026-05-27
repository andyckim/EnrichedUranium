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

import hashlib
import json
import logging
import time

import requests

from quopilot import config
from quopilot.salesforce.api import API_VERSION, fetch_record
from quopilot.salesforce.auth import get_cached_auth, get_org_auth
from quopilot.storage import cache
from quopilot.metrics import rule_triggers, explain_duration, sync_duration
from quopilot.rules.formula import (
    explain_validation_errors,
    get_validation_error_details,
    build_trusted_rule_explanations,
    get_at_risk_details,
    fetch_validation_rules,
    fetch_validation_rules_tooling,
    parse_formula,
    extract_prior_value_fields,
    extract_fields,
    _record_display_name,
    _RECORD_TITLE_KEYS,
)

log = logging.getLogger("quopilot.rules.validation")

# Short-lived in-process cache for get_validation_error_details results.
# Keyed by (org_id, object_type, record_fingerprint). TTL keeps memory bounded
# while covering the common case of health-check → save hitting with the same fields.
_eval_cache: dict = {}
_EVAL_CACHE_TTL = 60  # seconds

# Per-record prior-value cache to avoid hammering Salesforce when health-check
# and explain fire back-to-back for the same record.
_prior_cache: dict = {}
_PRIOR_CACHE_TTL = 30  # seconds


def _record_fingerprint(record: dict) -> str:
    skip = {'attributes', 'Id', '_hydrated_fields'}
    items = []
    for k, v in record.items():
        if k in skip:
            continue
        if isinstance(v, dict):
            items.append((k, json.dumps(v, sort_keys=True, default=str)))
        else:
            items.append((k, str(v)))
    items.sort()
    return hashlib.md5(json.dumps(items).encode()).hexdigest()


def _fetch_persisted_values(record_id, object_type, fields, org_id):
    """One Salesforce REST GET for the requested fields, cached for _PRIOR_CACHE_TTL.

    Used for both PRIORVALUE/ISCHANGED context and for hydrating fields the page-scraped
    payload was missing — both come from the same persisted record state.
    """
    if not fields or not record_id:
        return {}
    key = (org_id, object_type, record_id, tuple(sorted(fields)))
    entry = _prior_cache.get(key)
    if entry and time.time() - entry['ts'] < _PRIOR_CACHE_TTL:
        log.debug("Persisted-values cache hit for %s/%s (org=%s)", object_type, record_id, org_id or "global")
        return entry['result']

    try:
        access_token, instance_url = get_org_auth(org_id)
        rec = fetch_record(instance_url, access_token, object_type, record_id, list(fields))
    except Exception as e:
        log.warning("Persisted-values fetch failed for %s/%s (org=%s): %s",
                    object_type, record_id, org_id or "global", e)
        return {}

    persisted = {f: rec.get(f) for f in fields}
    _prior_cache[key] = {'ts': time.time(), 'result': persisted}
    log.debug("Fetched persisted values for %s/%s: %d field(s)", object_type, record_id, len(persisted))
    return persisted


def _attach_persisted_state(record, object_type, record_id, org_id):
    """Hydrate the record with persisted Salesforce values for two purposes:

    - Fields referenced by PRIORVALUE/ISCHANGED → record['_prior'] (drives change detection)
    - Fields referenced by any rule but missing from the page-scraped payload → record[field]
      (closes the "field not on layout" blind spot — without this, rules that depend on
      off-layout fields silently evaluate to False)

    Both are populated from a single Salesforce GET. Hydrated fields are listed in
    record['_hydrated_fields'] so triggered errors can be flagged as unfixable in the UI:
    the user can't change a field they can't see.

    No-op for new records (record_id is None) or when no rule needs anything from SF.
    """
    if record_id is None:
        return

    prior_fields = set(cache.load_prior_field_index(object_type, org_id=org_id) or [])
    formula_fields = set(cache.load_formula_field_index(object_type, org_id=org_id) or [])
    missing_from_payload = sorted(formula_fields - set(record.keys()))
    fields_to_fetch = sorted(prior_fields | set(missing_from_payload))

    if not fields_to_fetch:
        return

    persisted = _fetch_persisted_values(record_id, object_type, fields_to_fetch, org_id)
    if not persisted:
        return

    if prior_fields:
        record['_prior'] = {f: persisted.get(f) for f in prior_fields}

    hydrated = []
    for f in missing_from_payload:
        if f in persisted:
            record[f] = persisted[f]
            hydrated.append(f)

    if hydrated:
        record['_hydrated_fields'] = hydrated
        log.info("Hydrated %d field(s) from Salesforce for %s/%s (off-layout): %s",
                 len(hydrated), object_type, record_id, hydrated)


def _hydrate_record_title(record, object_type, record_id, org_id):
    """Fetch Name (quote number, etc.) when the page scrape did not include the title field."""
    if record_id is None or _record_display_name(record, object_type):
        return
    api_fields = list(_RECORD_TITLE_KEYS.get(object_type, ['Name']))
    label_map = cache.load_field_metadata(object_type, org_id=org_id) or {}
    for api in api_fields:
        if record.get(api):
            continue
        for label, mapped_api in label_map.items():
            if mapped_api == api and record.get(label):
                record[api] = record[label]
                break
    if _record_display_name(record, object_type):
        return
    missing = [f for f in api_fields if not record.get(f)]
    if not missing:
        return
    persisted = _fetch_persisted_values(record_id, object_type, missing, org_id)
    for api in api_fields:
        val = persisted.get(api)
        if val is not None and str(val).strip():
            record[api] = val
            for label, mapped_api in label_map.items():
                if mapped_api == api:
                    record[label] = val


def _mark_unfixable_errors(errors, record):
    """Flag each error that depends on a field hydrated from Salesforce — i.e., a field
    not present on the user's current page layout. These errors can be EXPLAINED but
    not fixed inline: the user has no control over fields they can't see. Idempotent:
    tags or untags based on the request's current `_hydrated_fields`, so cached errors
    from a prior request with a different layout get re-tagged correctly.
    """
    hydrated = set(record.get('_hydrated_fields') or [])
    for error in errors:
        error_field_names = {f.get('api_name') for f in error.get('fields') or [] if f.get('api_name')}
        hidden = error_field_names & hydrated
        if hidden:
            error['unfixable'] = True
            error['hidden_fields'] = sorted(hidden)
        else:
            error.pop('unfixable', None)
            error.pop('hidden_fields', None)


def _get_cached_eval(org_id, object_type, record):
    key = (org_id, object_type, _record_fingerprint(record))
    entry = _eval_cache.get(key)
    if entry and time.time() - entry['ts'] < _EVAL_CACHE_TTL:
        log.debug("Eval cache hit for %s (org=%s)", object_type, org_id or "global")
        return entry['result']
    return None


def _set_cached_eval(org_id, object_type, record, result):
    key = (org_id, object_type, _record_fingerprint(record))
    _eval_cache[key] = {'ts': time.time(), 'result': result}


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

        for rule in rules:
            try:
                ast = parse_formula(rule.get("formula", ""))
                rule["prior_fields"] = sorted(extract_prior_value_fields(ast))
                rule["formula_fields"] = sorted(extract_fields(ast))
            except Exception:
                rule["prior_fields"] = []
                rule["formula_fields"] = []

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

def _fuzzy_map_labels(record, label_map):
    """Map leftover label keys to API names when Lightning labels differ slightly."""
    skip = {'attributes', 'Id', '_prior', '_hydrated_fields'}
    known_apis = set(label_map.values())
    for key in list(record):
        if key in skip or key in known_apis or key.startswith('_'):
            continue
        key_norm = key.lower().replace(' ', '')
        for label, api_name in label_map.items():
            if api_name in record:
                continue
            label_norm = label.lower().replace(' ', '')
            if key_norm == label_norm or key_norm.endswith(label_norm) or label_norm.endswith(key_norm):
                record[api_name] = record[key]
                break


def payload_to_record(payload, label_map=None):
    """Convert a content.js payload into a Salesforce record dict."""
    object_type = payload.get("objectType")
    record_id = payload.get("recordId")

    record = {
        "attributes": {
            "type": object_type,
            "url": f"/services/data/{API_VERSION}/sobjects/{object_type}/{record_id}",
        },
    }
    if record_id:
        record["Id"] = record_id

    for field in payload.get("allFields", []):
        value = field.get("value")
        api = field.get("apiName") or field.get("api_name")
        if api:
            record[api] = value
        label = field.get("label")
        if label:
            record[label] = value

    if label_map:
        for label, api_name in label_map.items():
            if label in record and api_name not in record:
                record[api_name] = record[label]
        _fuzzy_map_labels(record, label_map)

    return record


def _formula_fields_for_rules(rules):
    """Union of field API names referenced across the given rules' formulas."""
    fields = set()
    for rule in rules:
        try:
            fields |= extract_fields(parse_formula(rule.get("formula", "")))
        except Exception:
            pass
    return sorted(fields)


def _merge_record_title_fields(target, source, object_type, api_to_label=None):
    """Copy display title fields onto target so explain text can name the record."""
    if not source or not target:
        return
    title_apis = set(_RECORD_TITLE_KEYS.get(object_type, ['Name']))
    title_apis.add('Name')
    for api in title_apis:
        val = source.get(api)
        if val is not None and str(val).strip() and not target.get(api):
            target[api] = val
    if api_to_label:
        for api in title_apis:
            label = api_to_label.get(api)
            if not label:
                continue
            val = source.get(label)
            if val is not None and str(val).strip() and not target.get(api):
                target[api] = val


def _resolve_eval_mismatch(record, record_id, object_type, org_id, rules,
                          message_matched_rules, is_new, api_to_label):
    """Re-evaluate or force-explain when Salesforce reported an error but formulas did not fire."""
    trusted = message_matched_rules or rules
    if not trusted:
        return [], record

    if record_id:
        fields = _formula_fields_for_rules(trusted)
        persisted = _fetch_persisted_values(record_id, object_type, fields, org_id) if fields else {}
        if persisted:
            merged = dict(persisted)
            merged["attributes"] = record.get("attributes")
            if record.get("Id"):
                merged["Id"] = record["Id"]
            if record.get("_prior"):
                merged["_prior"] = record["_prior"]

            scraped_keys = {
                k for k, v in record.items()
                if not k.startswith("_") and k not in ("attributes", "Id")
                and v is not None and v != ""
            }
            for key in scraped_keys:
                merged[key] = record[key]

            hydrated = sorted(set(persisted) - scraped_keys)
            if hydrated:
                merged["_hydrated_fields"] = hydrated

            _merge_record_title_fields(merged, record, object_type, api_to_label)
            _hydrate_record_title(merged, object_type, record_id, org_id)

            errors = get_validation_error_details(
                merged, trusted, is_new=is_new, label_map=api_to_label,
            )
            if errors:
                log.info(
                    "Explain retry with Salesforce merge matched %d rule(s) for %s/%s",
                    len(errors), object_type, record_id,
                )
                return errors, merged

            sf_only = dict(persisted)
            sf_only["attributes"] = merged.get("attributes")
            if merged.get("Id"):
                sf_only["Id"] = merged["Id"]
            if merged.get("_prior"):
                sf_only["_prior"] = merged["_prior"]
            sf_only["_hydrated_fields"] = sorted(persisted.keys())
            _merge_record_title_fields(sf_only, record, object_type, api_to_label)
            _hydrate_record_title(sf_only, object_type, record_id, org_id)
            errors = get_validation_error_details(
                sf_only, trusted, is_new=is_new, label_map=api_to_label,
            )
            if errors:
                log.info(
                    "Explain retry with Salesforce-only values matched %d rule(s) for %s/%s",
                    len(errors), object_type, record_id,
                )
                return errors, sf_only

    if message_matched_rules:
        explain_record = record
        if record_id:
            fields = _formula_fields_for_rules(message_matched_rules)
            persisted = _fetch_persisted_values(record_id, object_type, fields, org_id) if fields else {}
            if persisted:
                explain_record = dict(persisted)
                explain_record["attributes"] = record.get("attributes")
                if record.get("Id"):
                    explain_record["Id"] = record["Id"]
        _merge_record_title_fields(explain_record, record, object_type, api_to_label)
        _hydrate_record_title(explain_record, object_type, record_id, org_id)
        errors = build_trusted_rule_explanations(
            explain_record, message_matched_rules, is_new=is_new, label_map=api_to_label,
        )
        if errors:
            log.info(
                "Forced explain for %d message-matched rule(s) for %s/%s",
                len(errors), object_type, record_id,
            )
            return errors, explain_record

    return [], record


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
    record = payload_to_record(payload, label_map=label_map)
    api_to_label = {v: k for k, v in label_map.items()}

    _attach_persisted_state(record, object_type, record_id, org_id)
    _hydrate_record_title(record, object_type, record_id, org_id)

    error_messages = set(m.strip() for m in payload.get("errorMessages", []) if m and m.strip())

    # 1. Eval cache — health check likely already evaluated these field values.
    #    Filter the cached result to what Salesforce actually reported; no rule
    #    loading or formula evaluation needed.
    errors = _get_cached_eval(org_id, object_type, record)

    # Treat stale cache entries (cached before the error_message field was added) as a
    # miss so we re-evaluate instead of dropping every error in the message-text filter.
    if errors and not any('error_message' in e for e in errors):
        log.info("Eval cache hit but stale (pre-error_message field) — re-evaluating (org=%s)",
                 org_id or "global")
        errors = None

    if errors is not None:
        log.info("Eval cache hit for explain — skipping rule evaluation (org=%s)", org_id or "global")
        if error_messages and errors:
            filtered = [e for e in errors if e.get('error_message') in error_messages]
            if filtered:
                # SF-reported text matched at least one cached error → narrow as intended.
                errors = filtered
            else:
                # Filter would empty everything: SF-scraped text drifted from the rule's
                # stored error_message (whitespace, localization, truncation). Surface the
                # full cached set rather than fall through to the "couldn't identify" path —
                # showing too much is recoverable; showing nothing isn't.
                log.warning(
                    "Eval cache filter found no message match (errorMessages=%r) — "
                    "returning all %d cached error(s) instead of dropping them",
                    list(error_messages)[:2], len(errors),
                )
        rule_count = len(errors)
    else:
        # 2. Message-index — load only the 1–2 rules matching the error message.
        message_matched_rules = cache.load_rules_by_messages(
            object_type, error_messages, org_id=org_id,
        )
        if message_matched_rules:
            log.info("Message-index hit: %d rule(s) for (org=%s)", len(message_matched_rules), org_id or "global")
            rules = message_matched_rules
        else:
            # 3. Full scan — evaluate all rules for the object type.
            rules = _get_cached_rules(object_type, org_id=org_id)

        log.debug("Evaluating %d validation rule(s) against record", len(rules))
        errors = get_validation_error_details(record, rules, is_new=is_new, label_map=api_to_label)
        for error in errors:
            for field in error['fields']:
                field['label'] = api_to_label.get(field['api_name'], field['api_name'])

        if error_messages and not errors and rules:
            retry_errors, record = _resolve_eval_mismatch(
                record, record_id, object_type, org_id, rules,
                message_matched_rules, is_new, api_to_label,
            )
            if retry_errors:
                errors = retry_errors
                for error in errors:
                    for field in error['fields']:
                        field['label'] = api_to_label.get(field['api_name'], field['api_name'])

        # Only cache non-empty results. Empty results are cheap to recompute and one
        # bad evaluation (e.g., a transient hydration miss or a pre-fix _to_num) would
        # otherwise poison the cache for the full TTL window.
        if rules and errors:
            _set_cached_eval(org_id, object_type, record, errors)
        rule_count = len(rules)

        # Diagnostic: when SF flagged an error but our evaluation found nothing, dump
        # per-branch results for the candidate rules so we can see exactly which branch
        # evaluated wrong and what record values it saw.
        if error_messages and not errors and rules:
            from quopilot.rules.formula import parse_formula, flatten_or, evaluate as _eval, _to_num
            log.warning("DIAGNOSTIC: SF reported error but evaluator found no triggered rules.")
            log.warning("  payload errorMessages (what extension scraped from SF):")
            for em in list(error_messages)[:5]:
                log.warning("    %r", em[:300])
            log.warning("  record['SBQQ__CustomerDiscount__c'] = %r (type=%s, _to_num=%r)",
                        record.get('SBQQ__CustomerDiscount__c'),
                        type(record.get('SBQQ__CustomerDiscount__c')).__name__,
                        _to_num(record.get('SBQQ__CustomerDiscount__c')))
            log.warning("  record['SBQQ__BillingCountry__c']   = %r", record.get('SBQQ__BillingCountry__c'))
            log.warning("  record['SBQQ__BillingState__c']     = %r", record.get('SBQQ__BillingState__c'))
            log.warning("  record['SBQQ__ShippingCountry__c']  = %r", record.get('SBQQ__ShippingCountry__c'))
            log.warning("  record['SBQQ__ShippingState__c']    = %r", record.get('SBQQ__ShippingState__c'))
            log.warning("  record['SBQQ__Primary__c']          = %r (prior=%r)",
                        record.get('SBQQ__Primary__c'),
                        record.get('_prior', {}).get('SBQQ__Primary__c'))
            log.warning("  record['SBQQ__Status__c']           = %r (prior=%r)",
                        record.get('SBQQ__Status__c'),
                        record.get('_prior', {}).get('SBQQ__Status__c'))
            log.warning("  rule(s) matched by message-index: %s", [r.get('name') for r in rules])
            for rule in rules[:3]:
                log.warning("  --- evaluating %s ---", rule.get('name'))
                try:
                    branches = list(flatten_or(parse_formula(rule['formula'])))
                except Exception as e:
                    log.warning("    parse failed: %s", e)
                    continue
                for i, br in enumerate(branches, 1):
                    try:
                        v = _eval(br, record, is_new=is_new)
                        if v is True:
                            log.warning("    Branch %2d: TRUE (fires)", i)
                    except Exception as e:
                        log.warning("    Branch %2d: ERROR %s", i, e)

    _mark_unfixable_errors(errors, record)

    with explain_duration.labels(object_type=object_type).time():
        explanation = explain_validation_errors(errors, object_type=object_type, rule_count=rule_count)

    for error in errors:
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
    record = payload_to_record(payload, label_map=label_map)
    api_to_label = {v: k for k, v in label_map.items()}

    _attach_persisted_state(record, object_type, record_id, org_id)
    _hydrate_record_title(record, object_type, record_id, org_id)

    rules = _get_cached_rules(object_type, org_id=org_id)

    failing = _get_cached_eval(org_id, object_type, record)
    if failing is None:
        failing = get_validation_error_details(record, rules, is_new=is_new, label_map=api_to_label)
        for error in failing:
            for field in error['fields']:
                field['label'] = api_to_label.get(field['api_name'], field['api_name'])
        # Only cache non-empty results — see process_payload for rationale.
        if rules and failing:
            _set_cached_eval(org_id, object_type, record, failing)

    _mark_unfixable_errors(failing, record)

    at_risk = get_at_risk_details(record, rules, is_new=is_new, label_map=api_to_label)

    status = 'red' if failing else 'green'

    log.info("Health check result: status=%s failing=%d at_risk=%d", status, len(failing), len(at_risk))

    return {
        'status': status,
        'failing': failing,
        'at_risk': at_risk,
    }
