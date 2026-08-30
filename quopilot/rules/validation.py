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
from dataclasses import dataclass
from typing import Optional

import requests

from quopilot import config
from quopilot.metrics import explain_duration, rule_triggers, sync_duration
from quopilot.rules.cascades import evaluate_cascades
from quopilot.rules.formula import (
    explain_validation_errors,
    extract_fields,
    extract_global_refs,
    extract_prior_value_fields,
    fetch_validation_rules,
    fetch_validation_rules_tooling,
    get_at_risk_details,
    get_validation_error_details,
    parse_formula,
)
from quopilot.rules.globals_hydrator import attach_globals, unsupported_global_paths
from quopilot.salesforce.api import API_VERSION, fetch_record
from quopilot.salesforce.auth import get_org_auth
from quopilot.storage import cache
from quopilot.storage.disagreements import record_disagreement
from quopilot.storage.events import record_error_event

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

# Last health-check prediction per (org_id, record_id). Powers the
# false-positive detector: when the extension reports "save completed cleanly"
# we look up the most recent prediction; non-empty `failing` means quopilot
# raised an alarm that didn't pan out. Each new health check overwrites the
# prior prediction for the same record — only the most-recent prediction matters
# for the FP check.
_health_predictions: dict = {}
_HEALTH_PREDICTION_TTL = 600  # 10 minutes; longer than any reasonable save delay


def _record_fingerprint(record: dict) -> str:
    skip = {'attributes', 'Id', '_hydrated_fields', '_field_types'}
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


def purge_org_eval_cache(org_id):
    """Drop one org's entries from the in-process eval cache and return how many
    were removed. Lives here, beside the two accessors above, so the key layout
    is written down exactly once - a caller that reimplemented the match would
    silently become a no-op the day the key grows a leading component.

    Callers (today: POST /api/resync) use this to make a fresh ruleset visible:
    the entries carry no rule-version component and a 60s TTL, so re-evaluating
    the same unchanged record right after a resync would otherwise replay the
    pre-resync answer. Keys are snapshotted before deleting, since a concurrent
    request may be writing to the same dict. `_prior_cache` is deliberately
    untouched - it caches persisted Salesforce field VALUES, which a rule resync
    does not invalidate.
    """
    stale = [key for key in list(_eval_cache) if key[0] == org_id]
    for key in stale:
        _eval_cache.pop(key, None)
    return len(stale)


# ── Salesforce fetchers (used only during sync) ──

def _fetch_label_map(instance_url, access_token, object_type):
    """Fetch the object's Describe metadata and return (label -> API-name,
    API-name -> Describe `type`). One round-trip, two derived maps."""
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
    type_map = {}
    for field in resp.json()["fields"]:
        label_map[field["label"]] = field["name"]
        type_map[field["name"]] = field.get("type")
    log.debug("Fetched %d field(s) for %s", len(label_map), object_type)
    return label_map, type_map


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
                # Dotted SF notation ("Setup.Bypass__c.X") — JSON-clean,
                # human-readable in cache dumps, splits 1:1 back to path tuples
                # at the hydrator. Family-aware slicing happens at hydration,
                # not here.
                rule["global_refs"] = sorted(
                    '.'.join(p) for p in extract_global_refs(ast)
                )
            except Exception:
                rule["prior_fields"] = []
                rule["formula_fields"] = []
                rule["global_refs"] = []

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
        label_map, type_map = _fetch_label_map(instance_url, access_token, obj)
        cache.store_field_metadata(obj, label_map, org_id=org_id)
        cache.store_field_types(obj, type_map, org_id=org_id)
        log.info("Synced %d field(s) for %s (org=%s)", len(label_map), obj, org_id or "global")

    return len(object_types)


# ── Cached lookups ──

# Lazy-sync outcomes. The request path treats the request-time load as
# AUTHORITATIVE (PR2): a cache miss syncs synchronously, and the caller gets an
# explicit three-way answer for each namespaced load so the degraded decision
# can tell "genuinely empty" from "couldn't sync":
#   SYNC_HIT    — served from cache; no sync attempted.
#   SYNC_OK     — a lazy sync ran to completion (data may STILL be empty, which
#                 is a genuine "0 rules / already-warm-elsewhere", not a failure).
#   SYNC_FAILED — the lazy sync raised (missing/undecryptable creds, Describe or
#                 Tooling error, network). The empty result is NOT trustworthy;
#                 the caller must surface a degraded "could-not-sync", never a
#                 silent clean pass or a raw 500.
SYNC_HIT = "hit"
SYNC_OK = "synced"
SYNC_FAILED = "failed"


def _lazy_sync_load(load_fn, sync_fn, object_type, org_id, what):
    """Load a namespaced facet from cache; on a miss, sync from Salesforce
    synchronously and report whether that sync actually succeeded.

    Returns (data, outcome) where outcome is one of SYNC_HIT / SYNC_OK /
    SYNC_FAILED. This is the authoritative request-path load: a sync failure is
    caught and reported (SYNC_FAILED) instead of propagating as a 500, so the
    caller can return the fail-loud degraded marker. A sync that completes but
    finds nothing is SYNC_OK (a trustworthy empty), which keeps a genuinely
    0-rules object out of the degraded bucket.
    """
    data = load_fn(object_type, org_id=org_id)
    if data:
        log.debug("%s cache hit for %s: %d entr(y/ies) (org=%s)",
                  what, object_type, len(data), org_id or "global")
        return data, SYNC_HIT

    log.info("%s cache miss for %s — triggering lazy sync (org=%s)",
             what, object_type, org_id or "global")
    try:
        sync_fn(object_type, org_id=org_id)
    except Exception as e:
        # Could-not-sync: missing/undecryptable creds, Describe/Tooling error,
        # network. Report it so the pipeline returns `degraded`/`sync_failed`
        # rather than a raw 500 or a silent empty "all clear".
        log.warning("Lazy %s sync failed for %s (org=%s): %s — reporting could-not-sync",
                    what, object_type, org_id or "global", e)
        return load_fn(object_type, org_id=org_id), SYNC_FAILED
    return load_fn(object_type, org_id=org_id), SYNC_OK


def _get_cached_rules(object_type, org_id=None):
    """Load validation rules for an object type, lazily syncing on a miss.

    Returns (rules, outcome); see _lazy_sync_load / the SYNC_* constants.
    """
    return _lazy_sync_load(
        cache.load_validation_rules, sync_validation_rules,
        object_type, org_id, "Validation rule",
    )


def _get_cached_label_map(object_type, org_id=None):
    """Load field metadata (label → API name) for an object type, lazily syncing
    on a miss.

    Returns (label_map, outcome); see _lazy_sync_load / the SYNC_* constants.
    """
    return _lazy_sync_load(
        cache.load_field_metadata, sync_field_metadata,
        object_type, org_id, "Field metadata",
    )


# ── Payload processing (reads from cache only) ──

@dataclass
class EvalContext:
    """Per-request evaluation context built once by _prepare_evaluation_context
    and passed through the request pipeline. Keeps every helper in the chain
    from re-deriving the same values (label maps, hydrated record, is_new flag).
    """
    object_type: str
    record_id: Optional[str]
    record: dict
    label_map: dict     # label → API name
    api_to_label: dict  # API name → label
    is_new: bool
    # Outcome of the lazy field-metadata load (SYNC_HIT / SYNC_OK / SYNC_FAILED).
    # Threaded to the degraded decision so a failed metadata sync surfaces as
    # `sync_failed` instead of masquerading as an empty (but reachable) namespace.
    meta_sync: Optional[str] = None
    # What globals_hydrator.attach_globals reported for this build:
    # {'unsupported': [dotted paths], 'failed_families': [family names]}. Set by
    # _prepare_evaluation_context; drives `globals_unavailable`.
    globals_status: Optional[dict] = None
    # Rules excluded from evaluation because they reference a $-global we cannot
    # resolve: [{'rule': name, 'paths': [...]}]. Set by _load_eval_context; drives
    # `unsupported_global_ref` + `unchecked_rules`.
    unevaluatable_rules: Optional[list] = None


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
            value = field.get("value")
            if value == "--None--":   # picklist placeholder, not a real value
                value = None
            record[label] = value
    return record


def _prepare_evaluation_context(payload, org_id, salesforce_user_id=None):
    """Build the EvalContext shared by both endpoints: load the field-label map,
    convert the payload into a record dict, mirror label-keyed entries onto their
    API-name keys, stash the cached field_types map onto the record so the
    evaluator can do type-aware NULLVALUE (SF: NULLVALUE is a no-op for text),
    and hydrate persisted Salesforce state (PRIORVALUE/ISCHANGED inputs and any
    off-layout fields the payload didn't carry).

    We DON'T blanket-coerce text-typed Nones to "" at ingress. Doing so
    silently breaks RPAD/LPAD/REVERSE-style formulas that rely on null
    propagation through the function chain (e.g. the Bill To City branch of
    Comprehensive_Quote_Stress_Test). Type-aware NULLVALUE handles the
    divergent text-no-null case in isolation without affecting null propagation.
    """
    object_type = payload.get("objectType")
    record_id = payload.get("recordId")

    label_map, meta_sync = _get_cached_label_map(object_type, org_id=org_id)
    field_types = cache.load_field_types(object_type, org_id=org_id)
    record = payload_to_record(payload)
    for label, api_name in label_map.items():
        if label in record and api_name not in record:
            record[api_name] = record[label]
    api_to_label = {v: k for k, v in label_map.items()}

    if field_types:
        record['_field_types'] = field_types

    _attach_persisted_state(record, object_type, record_id, org_id)
    # Hydrate $-references ($Setup / $User / $Profile) so 3VL operators in
    # formula.py can resolve bypass-wrapped rules instead of seeing a missing
    # _globals dict and propagating None through everything. No-op when
    # load_global_ref_index returns empty (the fast path for orgs without $-refs).
    # salesforce_user_id is the VERIFIED requesting rep (g.sf_user_id): $User and
    # $Profile must resolve THEM, not the org's credential holder, or a
    # `$Profile.Name != "System Administrator"` gate answers for the wrong person.
    globals_status = attach_globals(record, org_id, object_type,
                                    sf_user_id=salesforce_user_id)

    return EvalContext(
        object_type=object_type,
        record_id=record_id,
        record=record,
        label_map=label_map,
        api_to_label=api_to_label,
        is_new=record_id is None,
        meta_sync=meta_sync,
        globals_status=globals_status,
    )


def _load_or_evaluate_errors(ctx, evaluatable_rules, error_messages, org_id,
                             salesforce_user_id=None):
    """Three-tier resolution: eval cache → message-index lookup → full scan.

    On a fresh evaluation, fills in field labels and writes non-empty results
    to the eval cache. Empty results are NOT cached — a single bad evaluation
    (transient hydration miss, formula bug) would otherwise poison the cache
    for the full TTL window.

    `evaluatable_rules` is the partitioned set from `_load_eval_context` — rules
    referencing an unresolvable $-global are already excluded and must never be
    reintroduced here, which is why the message-index shortcut is re-partitioned
    below rather than trusted (it is a separate cache facet keyed by error text).

    Returns (errors, rules) where rules is None on cache hit (we don't have
    the rule list to report). Caller uses len(rules) for explanation rule_count
    on miss, len(errors) on hit.
    """
    cached = _get_cached_eval(org_id, ctx.object_type, ctx.record)

    # Treat stale cache entries (cached before the error_message field existed) as
    # a miss so we re-evaluate instead of dropping every error in the message-text
    # filter downstream.
    if cached and not any('error_message' in e for e in cached):
        log.info("Eval cache hit but stale (pre-error_message field) — re-evaluating (org=%s)",
                 org_id or "global")
        cached = None

    if cached is not None:
        log.info("Eval cache hit for explain — skipping rule evaluation (org=%s)", org_id or "global")
        return cached, None

    # Message-index loads only the 1–2 rules whose error_message matches what SF
    # reported; falls through to a full scan when SF text drifts or no message is
    # present (e.g., on the health-check path).
    candidate_rules = cache.load_rules_by_messages(ctx.object_type, error_messages, org_id=org_id)
    candidate_rules, _ = _partition_unevaluatable_rules(candidate_rules)
    if candidate_rules:
        log.info("Message-index hit: %d rule(s) for (org=%s)", len(candidate_rules), org_id or "global")
        rules = candidate_rules
    else:
        # Degraded/could-not-sync was already decided upstream in the entry
        # point, which also handed us the evaluatable partition — reuse it
        # rather than re-loading (and re-widening) the rule set here.
        rules = evaluatable_rules

    log.debug("Evaluating %d validation rule(s) against record", len(rules))
    errors = get_validation_error_details(
        ctx.record, rules, is_new=ctx.is_new, label_map=ctx.api_to_label, org_id=org_id,
        salesforce_user_id=salesforce_user_id, record_id=ctx.record_id,
    )
    for error in errors:
        for field in error['fields']:
            field['label'] = ctx.api_to_label.get(field['api_name'], field['api_name'])

    if rules and errors:
        _set_cached_eval(org_id, ctx.object_type, ctx.record, errors)

    return errors, rules


def _filter_errors_by_message(errors, error_messages):
    """Narrow to errors whose stored error_message text matches what SF reported.
    Falls back to returning the full set (with a warning log) when the filter
    would empty everything — text drift between SF's response and our cached
    error_message shouldn't drop the user into "couldn't identify" territory.
    """
    if not (error_messages and errors):
        return errors
    filtered = [e for e in errors if e.get('error_message') in error_messages]
    if filtered:
        return filtered
    log.warning(
        "Filter found no message match (errorMessages=%r) — "
        "returning all %d error(s) instead of dropping them",
        list(error_messages)[:2], len(errors),
    )
    return errors


def _value_shape(v):
    """Describe a value's shape for diagnostics WITHOUT emitting the value.
    Privacy (P0): raw customer field values must never reach the log sink; log
    presence + type only. Full (redacted) values live in the persisted
    disagreements row for triage."""
    if v is None:
        return "absent/None"
    return f"present(type={type(v).__name__})"


def _log_evaluator_disagreement_diagnostic(record, rules, error_messages, is_new,
                                           org_id=None, object_type=None,
                                           record_id=None, salesforce_user_id=None):
    """When SF flagged an error but our evaluator found none, dump per-branch
    eval results for the candidate rules so we can see exactly which branch
    evaluated wrong and what record values it saw. Investigative tooling —
    fires only on the rare path where CPQ-trigger state divergence or a
    formula-evaluator bug causes our pure-Python evaluator to disagree with SF.

    Also persists a `false_negative` row to the disagreements collection so
    the bug can be triaged later without re-grepping the server log.
    """
    from quopilot.rules.formula import (
        _to_num,
        extract_fields,
        extract_prior_value_fields,
        flatten_or,
        parse_formula,
    )
    from quopilot.rules.formula import evaluate as _eval
    log.warning("DIAGNOSTIC: SF reported error but evaluator found no triggered rules.")
    log.warning("  payload errorMessages (what extension scraped from SF):")
    for em in list(error_messages)[:5]:
        log.warning("    %r", em[:300])
    _prior = record.get('_prior', {})
    _diag_fields = (
        'SBQQ__CustomerDiscount__c', 'SBQQ__BillingCountry__c', 'SBQQ__BillingState__c',
        'SBQQ__ShippingCountry__c', 'SBQQ__ShippingState__c',
        'SBQQ__Primary__c', 'SBQQ__Status__c',
    )
    log.warning("  record field shapes (values redacted for privacy):")
    for f in _diag_fields:
        if f in _prior:
            log.warning("    %-30s %s (prior %s)",
                        f, _value_shape(record.get(f)), _value_shape(_prior.get(f)))
        else:
            log.warning("    %-30s %s", f, _value_shape(record.get(f)))
    # Numeric-coercion signal for the discount without the number itself — the
    # single most common divergence (string/"$"/"%"/paren shapes collapsing to null).
    _d = _to_num(record.get('SBQQ__CustomerDiscount__c'))
    log.warning("    SBQQ__CustomerDiscount__c _to_num -> %s",
                "None" if _d is None else "non-null number")
    log.warning("  rule(s) considered: %s", [r.get('name') for r in rules[:5]])

    # Per-branch evaluation trace — both for the log AND for the persisted row,
    # so triage can replay the exact disagreement without re-running the eval.
    trace = []
    for rule in rules[:3]:
        log.warning("  --- evaluating %s ---", rule.get('name'))
        try:
            branches = list(flatten_or(parse_formula(rule['formula'])))
        except Exception as e:
            log.warning("    parse failed: %s", e)
            trace.append({'rule': rule.get('name'), 'parse_error': str(e)})
            continue
        for i, br in enumerate(branches, 1):
            try:
                v = _eval(br, record, is_new=is_new)
                trace.append({'rule': rule.get('name'), 'branch_index': i,
                              'evaluator_result': v})
                if v is True:
                    log.warning("    Branch %2d: TRUE (fires)", i)
            except Exception as e:
                trace.append({'rule': rule.get('name'), 'branch_index': i,
                              'evaluator_error': str(e)})
                log.warning("    Branch %2d: ERROR %s", i, e)

    # Dedup: a single (record_fingerprint × first SF error message) combo
    # shouldn't write the same FN row over and over within the 30-day TTL.
    # Skipping duplicates is benign — first occurrence already has the trace.
    dedup_key = None
    if record_id:
        # When SF supplied an error message, key on it; on the degraded /
        # proactive path (empty error_messages, e.g. quote-health or an empty
        # namespace) key on the record fingerprint alone so a could-not-evaluate
        # org doesn't write a fresh FN row on every single request.
        suffix = hash(next(iter(error_messages))) if error_messages else "no-sf-msg"
        dedup_key = f"FN:{org_id}:{object_type}:{record_id}:" \
                    f"{_record_fingerprint(record)}:{suffix}"

    # Referenced-field union of the candidate rules — the values the FN
    # diagnostic actually reads (esp. the discount). Everything else in the
    # record is unrelated scraped customer data and gets masked to name+shape
    # in disagreements._redact_record ("rule-fields" mode).
    allowlist_fields = set()
    for rule in rules:
        formula = rule.get('formula')
        if not formula:
            continue
        try:
            node = parse_formula(formula)
        except Exception:
            continue
        allowlist_fields |= extract_fields(node)
        allowlist_fields |= extract_prior_value_fields(node)

    record_disagreement(
        kind='false_negative',
        org_id=org_id,
        object_type=object_type,
        record_id=record_id,
        sf_error_messages=list(error_messages),
        quopilot_errors=[],
        rule_names=[r.get('name') for r in rules if r.get('name')],
        record_state=record,
        salesforce_user_id=salesforce_user_id,
        dedup_key=dedup_key,
        branch_eval_trace=trace,
        allowlist_fields=allowlist_fields,
    )


# ── Health-check prediction cache (powers FP detection) ──

def _store_health_prediction(org_id, object_type, record_id, *,
                             failing, record_fingerprint, salesforce_user_id):
    """Cache the most recent health-check prediction for (org, record).
    Each new prediction overwrites the prior one — only the most recent matters
    for the false-positive correlation."""
    if not record_id:
        return
    _health_predictions[(org_id, record_id)] = {
        'ts': time.time(),
        'object_type': object_type,
        'failing': list(failing or []),
        'record_fingerprint': record_fingerprint,
        'salesforce_user_id': salesforce_user_id,
    }


def _pop_health_prediction(org_id, record_id):
    """Read-and-clear the most recent prediction for (org, record). Cleared so
    a second save-completed for the same record doesn't double-log."""
    entry = _health_predictions.pop((org_id, record_id), None)
    if not entry:
        return None
    if time.time() - entry['ts'] > _HEALTH_PREDICTION_TTL:
        return None  # expired; treat as no prediction
    return entry


def report_save_completed(*, org_id, object_type, record_id,
                          record_state=None, salesforce_user_id=None):
    """Correlation hook for the false-positive detector.

    Called by the /api/save-completed endpoint after the extension observes
    a successful save (no SF error toast). If our most recent health-check
    prediction for this record had any failing rules, that's a false positive
    — we warned the user about a rule that wouldn't actually fire on save.

    Returns the disagreement payload that was logged (or None if no FP).
    Useful for tests and for the endpoint's response.
    """
    entry = _pop_health_prediction(org_id, record_id)
    if not entry or not entry['failing']:
        return None

    rule_names = [e.get('rule') for e in entry['failing'] if e.get('rule')]
    dedup_key = f"FP:{org_id}:{object_type}:{record_id}:" \
                f"{entry['record_fingerprint']}"

    # The FP record_state is the health-check record; the involved rules are
    # known only by name here, so resolve the referenced-field union for the
    # object from the sync-time indexes (a superset of the involved rules'
    # fields — still keeps the diagnostic values, masks unrelated customer data).
    allowlist_fields = set(cache.load_formula_field_index(object_type, org_id)) \
        | set(cache.load_prior_field_index(object_type, org_id))

    record_disagreement(
        kind='false_positive',
        org_id=org_id,
        object_type=object_type,
        record_id=record_id,
        sf_error_messages=None,
        quopilot_errors=entry['failing'],
        rule_names=rule_names,
        record_state=record_state or {},
        salesforce_user_id=salesforce_user_id or entry.get('salesforce_user_id'),
        dedup_key=dedup_key,
        allowlist_fields=allowlist_fields,
    )
    log.info("Recorded false_positive disagreement: org=%s record=%s predicted_rules=%s",
             org_id, record_id, rule_names)
    return {'rule_names': rule_names, 'predicted_count': len(entry['failing'])}


# ── Fail-loud "could not evaluate" contract ──
#
# A request must NEVER silently return "no validation errors" when the backend
# could not actually evaluate the quote. Every /api/explain and /api/quote-health
# response carries an `evaluation_status`:
#   "ok"       — the object's rules + field metadata loaded and were evaluated;
#                the empty error list (if any) is a genuine "all clear".
#   "degraded" — we could NOT load/evaluate what we needed (no real org, an
#                empty namespace, or a request-time sync that FAILED), so the
#                empty error list is "couldn't check", NOT "all clear".
#                Accompanied by a machine-readable `degraded_reason` (`no_org` |
#                `no_rules_synced` | `unresolved_fields` | `sync_failed`) and the
#                `object_type`. The companion extension renders a "couldn't fully
#                check this quote - retry/reconnect" notice off this marker
#                (renderer change is a follow-up PR; this PR defines the contract).
#
# TWO KINDS OF "degraded", and the difference is visible in the body:
#   TOTAL   — the four reasons above. Built by _degraded_explain_result /
#             _degraded_health_result, which force `errors: []` / `failing: []`
#             because nothing was evaluated.
#   PARTIAL — `unsupported_global_ref` | `globals_unavailable`. The namespace
#             loaded and most rules WERE evaluated; only the rules touching an
#             unresolvable $-global were skipped. These responses keep every
#             error we did find and add `unchecked_rules` (rule NAMES only).
#             Discarding real findings to signal partial coverage would be a net
#             trust loss, and the markers stay purely additive for a renderer
#             that doesn't read them yet. See _apply_partial_degradation.
#
# The marker carries ONLY a reason code + object type (+ rule names for
# `unchecked_rules`) — never customer field values, $-paths, or secrets.
EVALUATION_OK = "ok"
EVALUATION_DEGRADED = "degraded"

# degraded_reason codes:
DEGRADED_NO_ORG = "no_org"                        # request carried no real org namespace
DEGRADED_NO_RULES = "no_rules_synced"             # namespace empty: no rules AND no field metadata
DEGRADED_UNRESOLVED_FIELDS = "unresolved_fields"  # field metadata missing: formula fields can't resolve
DEGRADED_SYNC_FAILED = "sync_failed"              # the request-time lazy sync raised (could-not-sync)
# The two PARTIAL-coverage reasons: the namespace loaded fine and most rules were
# evaluated, but the $-globals story means the answer isn't complete. Unlike the
# four above, these come with the errors we DID find (see _apply_partial_degradation).
DEGRADED_UNSUPPORTED_GLOBAL = "unsupported_global_ref"  # rule uses a $-path we can't resolve at all
DEGRADED_GLOBALS_UNAVAILABLE = "globals_unavailable"    # a supported $-family failed to hydrate (retryable)

_DEGRADED_EXPLANATION = (
    "Couldn't fully check this quote - its validation rules or field metadata "
    "weren't available. Try again in a moment or reconnect."
)


def _degraded_reason(rules, label_map, rules_sync=None, meta_sync=None):
    """Decide whether an empty result means "could not evaluate" (degraded) or a
    genuine clean pass (ok), for the object we were asked about.

    PR2 makes the request-time load authoritative: each namespaced load reports
    an outcome (SYNC_HIT / SYNC_OK / SYNC_FAILED). A load whose sync actually
    FAILED dominates — an empty (or even partial) result can't be trusted when
    the fetch itself errored — so it maps to `sync_failed` regardless of what
    landed in the cache. This is the crisp "could-not-sync" signal that lets us
    distinguish, at last, a rule sync that failed from one that genuinely found
    0 rules.

    When neither sync failed, fall back to the PR1 label-map heuristic: the
    field-metadata label map is our proxy for "we successfully reached this
    org's cache namespace." A successful Describe sync always returns fields, so
    an EMPTY label map (with no reported failure) still means the namespace
    never loaded. Given that:

      - a lazy sync raised (rules or metadata)  -> couldn't fetch  -> sync_failed
      - label map empty AND rules empty  -> nothing loaded          -> no_rules_synced
      - label map empty, rules present   -> fields can't be mirrored -> unresolved_fields
      - label map present                -> namespace demonstrably loaded; an
                                            empty rule set here is now a genuine
                                            "0 rules on this object" (the sync
                                            completed, SYNC_OK)         -> ok

    Returns a degraded_reason code, or None when the result is trustworthy.
    """
    if SYNC_FAILED in (rules_sync, meta_sync):
        return DEGRADED_SYNC_FAILED
    if not label_map:
        return DEGRADED_NO_RULES if not rules else DEGRADED_UNRESOLVED_FIELDS
    return None


def _partition_unevaluatable_rules(rules):
    """Split cached rules into (evaluatable, skipped) on whether every $-global
    they reference is one globals_hydrator can actually resolve.

    `skipped` is [{'rule': name, 'paths': [...]}, ...] in input order. Pure — it
    reads each rule's sync-time `global_refs` and touches no cache and no
    Salesforce, so it is per-rule rather than per-object: one rule mentioning
    $Permission must not blind us to the other thirty-nine on the object.

    Excluding these rules from evaluation is load-bearing, not cosmetic. An
    unresolved $-path evaluates to None, and 3VL then produces BOTH failure
    modes: `AND(NOT($Permission.X), cond)` collapses to None so the rule
    silently never fires (a green quote that should be red), while
    `$Profile.Name != "System Administrator"` collapses to a definite True so
    the rule fires for everyone (including the admins SF would exempt). An
    unevaluatable rule must produce neither a fire nor a pass — only a
    `degraded` marker that names it.
    """
    evaluatable, skipped = [], []
    for rule in rules or []:
        paths = unsupported_global_paths(rule.get("global_refs") or [])
        if paths:
            skipped.append({'rule': rule.get('name'), 'paths': paths})
        else:
            evaluatable.append(rule)
    return evaluatable, skipped


def _partial_degraded_reason(ctx):
    """Reason code for a PARTIAL-coverage request — we evaluated most rules, but
    the $-globals mean the answer isn't complete. None when coverage was full.

    A hydration FAILURE dominates an unsupported path, for the same reason
    `sync_failed` dominates in `_degraded_reason`: the rules we DID evaluate saw
    nulls they shouldn't have, so the answer we're about to return is itself
    untrustworthy — and unlike "we never built this family", retrying fixes it.
    `unchecked_rules` is still attached either way, so naming the retryable
    reason costs no information.
    """
    if (ctx.globals_status or {}).get('failed_families'):
        return DEGRADED_GLOBALS_UNAVAILABLE
    if ctx.unevaluatable_rules:
        return DEGRADED_UNSUPPORTED_GLOBAL
    return None


def _apply_partial_degradation(result, ctx, org_id, health=False):
    """Stamp the fail-loud markers onto an otherwise-normal result when coverage
    was partial, WITHOUT discarding the errors we did find. Returns `result`.

    Deliberate deviation from `_degraded_explain_result` / `_degraded_health_result`,
    which force `errors: []` / `failing: []`: there, "degraded" means we evaluated
    NOTHING. Here we evaluated most rules successfully, and throwing those real
    findings away to signal partial coverage would be a net trust loss. It is also
    safe for a renderer that ignores `evaluation_status` — it keeps showing
    everything it shows today, and the markers are purely additive.

    `unchecked_rules` carries rule NAMES only. Rule names are org metadata already
    emitted in error_events; the $-paths and every field value stay out, same
    discipline as the existing markers.
    """
    reason = _partial_degraded_reason(ctx)
    if not reason:
        return result

    result['evaluation_status'] = EVALUATION_DEGRADED
    result['degraded_reason'] = reason
    result['object_type'] = ctx.object_type
    if ctx.unevaluatable_rules:
        result['unchecked_rules'] = [s['rule'] for s in ctx.unevaluatable_rules]
    if health:
        # Never read 'green' on a partial check: a rule we couldn't evaluate may
        # be the one that fires on save.
        result['status'] = 'red' if result.get('failing') else 'unknown'

    log.warning(
        "Partially degraded %s: reason=%s unchecked=%d failed_families=%s (org=%s)",
        ctx.object_type, reason, len(ctx.unevaluatable_rules or []),
        (ctx.globals_status or {}).get('failed_families') or [], org_id,
    )
    return result


def _degraded_explain_result(object_type, reason):
    """The /api/explain degraded body: existing errors/explanation shape plus the
    fail-loud markers, so a could-not-evaluate never masquerades as all-clear."""
    return {
        'evaluation_status': EVALUATION_DEGRADED,
        'degraded_reason': reason,
        'object_type': object_type,
        'explanation': _DEGRADED_EXPLANATION,
        'errors': [],
    }


def _degraded_health_result(object_type, reason):
    """The /api/quote-health degraded body. `status` is 'unknown' (not the
    misleading 'green') so a stale renderer can't read a could-not-evaluate as
    all-clear; the follow-up renderer keys off `evaluation_status`."""
    return {
        'evaluation_status': EVALUATION_DEGRADED,
        'degraded_reason': reason,
        'object_type': object_type,
        'status': 'unknown',
        'failing': [],
        'at_risk': [],
    }


def _emit_degraded_diagnostic(ctx, rules, error_messages, org_id, salesforce_user_id, reason):
    """Record the internal false-negative diagnostic for a could-not-evaluate
    request, so an empty namespace surfaces as an observable disagreement instead
    of a silent clean pass. Reuses the existing FN diagnostic (same
    rule-referenced-field redaction); safe with empty `rules`/`error_messages`.
    Never raises — the degraded response must return regardless."""
    try:
        _log_evaluator_disagreement_diagnostic(
            ctx.record, rules, error_messages, ctx.is_new,
            org_id=org_id,
            object_type=ctx.object_type,
            record_id=ctx.record_id,
            salesforce_user_id=salesforce_user_id,
        )
    except Exception:
        log.warning("Degraded-path diagnostic emit failed (reason=%s, org=%s)",
                    reason, org_id, exc_info=True)


def _load_eval_context(payload, object_type, org_id, salesforce_user_id,
                       error_messages, degraded_body, endpoint_label):
    """Shared prologue for /api/explain and /api/quote-health: load rules FIRST,
    then build the evaluation context, then decide the degraded outcome.

    Returns (ctx, evaluatable_rules, None) when the request can be evaluated, or
    (None, None, degraded_result) when it cannot (empty namespace /
    could-not-sync).

    The rules handed back are the EVALUATABLE partition: any rule referencing a
    $-global `globals_hydrator` can't resolve is dropped here (and recorded on
    `ctx.unevaluatable_rules`) so it can produce neither a fire nor a pass. That
    exclusion is what kills the `$Profile.Name != "…"` false positive; see
    `_partition_unevaluatable_rules`. Callers turn the leftovers into the
    `unsupported_global_ref` marker via `_apply_partial_degradation`.

    Rules are loaded BEFORE the context is built so the lazy sync populates
    prior_field_index / formula_field_index / global_ref_index before
    _prepare_evaluation_context runs _attach_persisted_state and attach_globals.
    Reversing these two makes every PRIORVALUE/ISCHANGED rule silently evaluate
    False on a cold namespace (and skips $-globals hydration entirely) — a silent
    partial miss that reports evaluation_status: "ok". Sharing this prologue
    between the two eval endpoints is the whole point of the helper: it makes the
    ordering structurally impossible to get right in one path but wrong in the
    other.

    `degraded_body(object_type, reason)` builds the endpoint-specific degraded
    response; `error_messages` is threaded into the FN diagnostic (empty set for
    health, the SF-reported set for explain).
    """
    rules, rules_sync = _get_cached_rules(object_type, org_id=org_id)
    ctx = _prepare_evaluation_context(payload, org_id, salesforce_user_id)

    degraded = _degraded_reason(rules, ctx.label_map, rules_sync, ctx.meta_sync)
    if degraded:
        _emit_degraded_diagnostic(ctx, rules, error_messages, org_id, salesforce_user_id, degraded)
        log.warning("Degraded %s: could not evaluate %s (reason=%s, org=%s)",
                    endpoint_label, object_type, degraded, org_id)
        return None, None, degraded_body(object_type, degraded)

    evaluatable, skipped = _partition_unevaluatable_rules(rules)
    ctx.unevaluatable_rules = skipped
    if skipped:
        log.warning(
            "%s: %d of %d rule(s) on %s reference an unresolvable $-global and were "
            "NOT evaluated (org=%s): %s",
            endpoint_label, len(skipped), len(rules), object_type, org_id,
            [s['rule'] for s in skipped],
        )

    return ctx, evaluatable, None


def process_payload(payload, org_id=None, salesforce_user_id=None):
    """Take a content.js validation-error payload, convert it to a Salesforce
    record, and return the validation error explanation. Reads validation rules
    and field metadata from the cache.

    Pipeline: load rules → prepare context (both via `_load_eval_context`) →
    load/evaluate errors → merge cascades → filter by SF text →
    diagnostic-on-disagreement → mark unfixable → render → metrics → record
    events → unmatched fallback.

    salesforce_user_id is recorded against each error event for the admin
    "top reps" aggregation; pass None when unauthenticated (events drop on the
    record_error_event side, no event is recorded).

    Returns:
        A dict with 'explanation' (string) and 'errors' (structured list).
    """
    object_type = payload.get("objectType")
    if not object_type:
        log.warning("Payload missing objectType")
        return "Error: payload is missing objectType."

    log.info("Processing validation error: objectType=%s recordId=%s fields=%d (org=%s)",
             object_type, payload.get("recordId"),
             len(payload.get("allFields", [])), org_id or "global")

    error_messages = {m.strip() for m in payload.get("errorMessages", []) if m and m.strip()}

    # Fail loud, never silent: request-time evaluation requires a real org.
    # The cache boundary (cache._ns) now raises on a falsy org_id, so this guard
    # turns that programming-error case into a graceful degraded result instead
    # of a raw 500. Unreachable once the auth gate rejects no-org tokens, but
    # kept as defense-in-depth so no path can produce a silent clean pass.
    if not org_id:
        log.warning("Degraded /api/explain: no org for %s — cache access requires a real org", object_type)
        return _degraded_explain_result(object_type, DEGRADED_NO_ORG)

    # Load rules FIRST, then build the context: the shared prologue keeps the
    # cold-cache ordering (lazy sync populates the field indexes before hydration
    # runs) in lock-step with the health path, and fails loud when the namespace
    # could not be loaded — an empty load means "couldn't check", not "all clear".
    ctx, evaluatable_rules, degraded_result = _load_eval_context(
        payload, object_type, org_id, salesforce_user_id,
        error_messages, _degraded_explain_result, "/api/explain")
    if degraded_result is not None:
        return degraded_result

    errors, rules = _load_or_evaluate_errors(
        ctx, evaluatable_rules, error_messages, org_id, salesforce_user_id)
    rule_count = len(rules) if rules is not None else len(errors)

    # Cascade detection runs every request — sibling state changes asynchronously,
    # so cascade errors must never enter the (record-fingerprint-keyed) eval cache.
    # Appended after the cache write so the cache only holds direct errors.
    cascade_errors = evaluate_cascades(ctx.record, ctx.object_type, org_id,
                                       label_map=ctx.api_to_label,
                                       sf_user_id=salesforce_user_id)
    if cascade_errors:
        errors = list(errors) + cascade_errors

    # Filter AFTER cascade merge so an SF text matching only a cascade rule
    # narrows correctly to that cascade.
    errors = _filter_errors_by_message(errors, error_messages)

    # SF flagged something but our evaluator + cascade detection produced
    # nothing — investigate why we disagree before falling through to the
    # unmatched-message fallback.
    #
    # Not when the miss is a rule we DELIBERATELY declined to evaluate: the
    # response already names it via evaluation_status: degraded + unchecked_rules,
    # so it is neither silent nor an engine bug, and tools/triage drains this
    # collection AS engine bugs. `globals_unavailable` is deliberately NOT
    # suppressed — a hydration failure is a real evaluator-side miss worth
    # triaging — and it dominates in _partial_degraded_reason, so a request that
    # hits both still logs.
    if (error_messages and not errors and rules
            and _partial_degraded_reason(ctx) != DEGRADED_UNSUPPORTED_GLOBAL):
        _log_evaluator_disagreement_diagnostic(
            ctx.record, rules, error_messages, ctx.is_new,
            org_id=org_id,
            object_type=ctx.object_type,
            record_id=ctx.record_id,
            salesforce_user_id=salesforce_user_id,
        )

    _mark_unfixable_errors(errors, ctx.record)

    with explain_duration.labels(object_type=ctx.object_type).time():
        explanation = explain_validation_errors(errors, object_type=ctx.object_type, rule_count=rule_count)

    for error in errors:
        rule_triggers.labels(
            rule_name=error.get("rule", "unknown"),
            object_type=ctx.object_type,
            org_id=org_id or "global",
        ).inc()
        # Persist a per-event row for the admin dashboard. Skip the unmatched
        # fallback (no rule attribution) and skip when org_id isn't resolved
        # (record_error_event no-ops in that case anyway).
        if error.get("rule"):
            # Project triggered_branches to the {index, description, source}
            # triples the event store cares about. Branch identity is the
            # integer index; the description is a snapshot for display only.
            # `source` ('deterministic' | 'llm') is recorded here - at the
            # response site, downstream of every cache - so the per-branch
            # LLM-fallback RATE stays exact even when an eval-cache hit skips
            # the describer (and therefore skips the llm_fallback_events log).
            branches_for_event = [
                {"index": b["index"], "description": b.get("description"), "source": b.get("source")}
                for b in (error.get("triggered_branches") or [])
                if isinstance(b.get("index"), int)
            ]
            record_error_event(
                org_id=org_id,
                rule_name=error["rule"],
                kind="validation",
                object_type=ctx.object_type,
                salesforce_user_id=salesforce_user_id,
                record_id=ctx.record_id,
                error_message=error.get("error_message") or error.get("message"),
                branches=branches_for_event,
            )

    if not errors:
        raw_messages = [m for m in payload.get("errorMessages", []) if m]
        if raw_messages:
            log.warning("No rules matched for %s/%s — returning unmatched fallback",
                        ctx.object_type, ctx.record_id)
            errors = [{
                'rule': None,
                'message': ' '.join(raw_messages),
                'triggered_branches': [],
                'fields': [],
                'unmatched': True,
            }]

    log.info("Validation analysis complete: %d triggered rule(s) for %s/%s",
             len(errors), ctx.object_type, ctx.record_id)

    return _apply_partial_degradation({
        'evaluation_status': EVALUATION_OK,
        'explanation': explanation,
        'errors': errors,
    }, ctx, org_id)


def _health_will_sync(object_type, org_id):
    """Pure cache-read predicate: True iff a real Salesforce rule/metadata sync
    will run for this health request (a cold or stale namespace). Mirrors exactly
    what `_lazy_sync_load` checks before it decides to sync — it READS the cache
    only and never triggers a sync itself.

    Used solely to decide whether the streaming path emits a `syncing` phase; the
    actual sync happens exactly once, inside `_load_health_context` via the lazy
    load. Returns False when object_type/org_id is falsy (nothing to sync)."""
    if not object_type or not org_id:
        return False
    return not (
        bool(cache.load_validation_rules(object_type, org_id=org_id))
        and bool(cache.load_field_metadata(object_type, org_id=org_id))
    )


def _load_health_context(payload, object_type, org_id, salesforce_user_id):
    """Load rules + build the evaluation context, and decide the degraded outcome.

    Returns (ctx, rules, None) when the quote can be evaluated, or
    (None, None, degraded_result) when it cannot (empty namespace / could-not-sync).

    Rules are loaded BEFORE the context is built so the lazy sync populates the
    prior/formula field indexes before `_attach_persisted_state` runs (the
    cold-cache ordering fix). The lazy sync — the single Salesforce round-trip a
    cold request makes — happens here, exactly once. The ordering + fail-loud
    logic is shared with /api/explain via `_load_eval_context`; health passes an
    empty error-message set (it has no SF errorMessages payload).
    """
    return _load_eval_context(
        payload, object_type, org_id, salesforce_user_id,
        set(), _degraded_health_result, "/api/quote-health")


def _evaluate_health(ctx, rules, org_id, salesforce_user_id):
    """The evaluate + at-risk + predict tail shared by the streaming and
    non-streaming paths. Returns the ok health result dict (unchanged shape)."""
    # Health check has no SF errorMessages payload, so the message-index/full-scan
    # split inside _load_or_evaluate_errors collapses to a full scan. We bypass it
    # here to avoid re-loading rules a second time (we already have `rules` for
    # at-risk evaluation below).
    failing = _get_cached_eval(org_id, ctx.object_type, ctx.record)
    if failing is None:
        failing = get_validation_error_details(
            ctx.record, rules, is_new=ctx.is_new, label_map=ctx.api_to_label, org_id=org_id,
            salesforce_user_id=salesforce_user_id, record_id=ctx.record_id,
        )
        for error in failing:
            for field in error['fields']:
                field['label'] = ctx.api_to_label.get(field['api_name'], field['api_name'])
        if rules and failing:
            _set_cached_eval(org_id, ctx.object_type, ctx.record, failing)

    _mark_unfixable_errors(failing, ctx.record)

    # Cascade detection runs every request — sibling state changes asynchronously,
    # so cascade errors must never enter the (record-fingerprint-keyed) eval cache.
    # Appended after _mark_unfixable_errors so cascade errors keep their own
    # `cause` tag instead of being tagged with the user-record's hydration metadata.
    cascade_errors = evaluate_cascades(ctx.record, ctx.object_type, org_id,
                                       label_map=ctx.api_to_label,
                                       sf_user_id=salesforce_user_id)
    if cascade_errors:
        failing = list(failing) + cascade_errors

    at_risk = get_at_risk_details(ctx.record, rules, is_new=ctx.is_new, label_map=ctx.api_to_label)

    status = 'red' if failing else 'green'

    log.info("Health check result: status=%s failing=%d at_risk=%d", status, len(failing), len(at_risk))

    # Stash the prediction so /api/save-completed can detect false positives.
    # Only persists the failing list (at_risk doesn't claim the user will hit
    # an error on save; FP detection is specifically about failing rules).
    _store_health_prediction(
        org_id, ctx.object_type, ctx.record_id,
        failing=failing,
        record_fingerprint=_record_fingerprint(ctx.record),
        salesforce_user_id=salesforce_user_id,
    )

    # Partial-coverage markers land here (not in process_health_payload) so the
    # streaming twin, which shares this helper, carries them on its single
    # terminal `result` event without a new phase or any stream-side change.
    return _apply_partial_degradation({
        'evaluation_status': EVALUATION_OK,
        'status': status,
        'failing': failing,
        'at_risk': at_risk,
    }, ctx, org_id, health=True)


def process_health_payload(payload, org_id=None, salesforce_user_id=None):
    """Evaluate current field values against all cached rules and return health status.

    Returns:
        Dict with:
          - 'status': 'green' | 'yellow' | 'red'
          - 'failing': list of rules currently firing (would fail on save)
          - 'at_risk': list of rules one field change away from firing

    Side effect: caches the prediction in `_health_predictions` keyed by
    (org_id, record_id) for later correlation with /api/save-completed. This
    powers the false-positive detector — if the user saves cleanly after we
    predicted failures, the prediction was wrong and gets logged.

    Thin non-streaming composition of the shared helpers: object-type guard →
    org guard → `_load_health_context` → `_evaluate_health`. The streaming twin
    (`stream_health_payload`) runs the SAME helpers; keep the two in lock-step.
    """
    object_type = payload.get("objectType")
    if not object_type:
        return {"status": "green", "failing": [], "at_risk": [],
                "evaluation_status": EVALUATION_OK}

    log.info("Health check: objectType=%s recordId=%s (org=%s)",
             object_type, payload.get("recordId"), org_id or "global")

    # Fail loud, never silent (see process_payload). A falsy org_id would raise
    # at the cache boundary; this guard returns a degraded result (not a false
    # 'green') instead.
    if not org_id:
        log.warning("Degraded /api/quote-health: no org for %s — cache access requires a real org", object_type)
        return _degraded_health_result(object_type, DEGRADED_NO_ORG)

    ctx, rules, degraded_result = _load_health_context(
        payload, object_type, org_id, salesforce_user_id)
    if degraded_result is not None:
        return degraded_result

    return _evaluate_health(ctx, rules, org_id, salesforce_user_id)


def stream_health_payload(payload, org_id=None, salesforce_user_id=None):
    """Streaming twin of `process_health_payload`: a generator that yields event
    DICTS (the route serializes each to one NDJSON line). It runs the SAME eval
    helpers — the sync happens exactly once, inside `_load_health_context` — so
    the two paths can never diverge.

    Event sequence (discriminated by the `event` key):
      - `{event: phase, phase: syncing}`    — 0 or 1, IFF a real sync will run.
      - `{event: phase, phase: evaluating}` — 0 or 1, before evaluation.
      - `{event: result, ...}`              — EXACTLY 1, always last. The dict
        `process_health_payload` / `_degraded_health_result` returns, plus an
        `event: result` key. Same shape/meaning as the non-streaming body.

    Valid sequences: warm → evaluating,result; cold+sync-ok →
    syncing,evaluating,result; cold+sync-fail/empty → syncing,result (degraded,
    no evaluating); no-objectType/no-org → result only.

    Fail-loud invariant: every request ends with exactly one `result`. The whole
    body is wrapped so that any unexpected exception still yields a terminal
    degraded `result` rather than a mid-stream 500 (bytes may already be sent).
    """
    object_type = payload.get("objectType")
    try:
        if not object_type:
            yield {"event": "result",
                   "status": "green", "failing": [], "at_risk": [],
                   "evaluation_status": EVALUATION_OK}
            return

        log.info("Health check (stream): objectType=%s recordId=%s (org=%s)",
                 object_type, payload.get("recordId"), org_id or "global")

        if not org_id:
            log.warning("Degraded /api/quote-health: no org for %s — cache access requires a real org",
                        object_type)
            yield {"event": "result", **_degraded_health_result(object_type, DEGRADED_NO_ORG)}
            return

        # Label the `syncing` phase from a pure cache read BEFORE the lazy sync
        # runs. The actual sync happens once, inside _load_health_context.
        if _health_will_sync(object_type, org_id):
            yield {"event": "phase", "phase": "syncing"}

        ctx, rules, degraded_result = _load_health_context(
            payload, object_type, org_id, salesforce_user_id)
        if degraded_result is not None:
            yield {"event": "result", **degraded_result}
            return

        yield {"event": "phase", "phase": "evaluating"}
        result = _evaluate_health(ctx, rules, org_id, salesforce_user_id)
        yield {"event": "result", **result}
    except Exception:
        # Cannot raise a 500 once bytes are on the wire — still close the stream
        # with a fail-loud degraded result rather than a silent/truncated body.
        log.exception("Streaming /api/quote-health failed (org=%s) — emitting degraded result", org_id)
        yield {"event": "result",
               **_degraded_health_result(object_type or "unknown", DEGRADED_SYNC_FAILED)}
