"""
CPQ cascade-effect simulation.

Salesforce CPQ ships managed-package before-triggers on quote saves that mutate
*sibling* records implicitly. The validation rules then fire against those
mutated records — producing save errors that look like they came from "this
quote" but actually originated on a related record the user isn't editing.

Quopilot's per-record evaluator never sees those records, so the errors look
unexplainable. This module models the well-known cascades explicitly: detect
the trigger condition, simulate the side effect on the affected record, and
run the same validation evaluator against that simulated state. Resulting
errors are tagged with `cause` + `affected_record_id` so the UI can surface
them as "saving will fail because of a side effect on Q-XXXX" rather than as
direct errors on the current record.

Currently models:
  - cpq_primary_cascade: setting SBQQ__Primary__c=true on a Quote causes CPQ
    to set SBQQ__Primary__c=false on the existing primary quote in the same
    opportunity. If a validation rule branches on PRIORVALUE/ISCHANGED of
    Primary, it fires on the sibling and the user's save fails with text
    that points to the wrong record.
"""

import logging
import re
import time

import requests

from quopilot.rules.formula import get_validation_error_details
from quopilot.rules.globals_hydrator import attach_globals, unsupported_global_paths
from quopilot.salesforce.api import API_VERSION, fetch_record
from quopilot.salesforce.auth import get_org_auth
from quopilot.storage import cache

log = logging.getLogger("quopilot.rules.cascades")

# Per-(org, opp) cache for sibling-primary-quote lookup. Aligned with the
# persisted-values TTL in validation.py: health-check → save fires both
# evaluations within seconds, and the sibling primary won't change in between.
_sibling_cache: dict = {}
_SIBLING_CACHE_TTL = 30  # seconds

# Per-(org, quote) cache for canonical opportunity Id resolution. The opp on a
# quote almost never changes after creation, so a longer TTL is fine.
_opp_id_cache: dict = {}
_OPP_ID_CACHE_TTL = 300  # 5 minutes


def _sanitize_soql_id(value):
    """Strip anything that isn't a valid Salesforce ID character. The IDs we
    pass into SOQL come from our own auth flow / the page payload, but defense
    in depth is cheap — mirrors the helper in product.py.
    """
    return re.sub(r'[^a-zA-Z0-9]', '', value or '')


def _looks_like_sf_id(value):
    """Salesforce record IDs are 15 or 18 alphanumeric characters. Used to
    detect when the page scraper handed us the lookup field's *display name*
    (e.g., the Opportunity name "Acme Q1 Renewal") instead of its Id.
    """
    if not isinstance(value, str):
        return False
    return len(value) in (15, 18) and value.isalnum()


def _resolve_opportunity_id(record, object_type, org_id):
    """Return the canonical Salesforce Id of the quote's opportunity, or None
    if it can't be determined.

    The page scraper sometimes captures the Opportunity's display name into
    SBQQ__Opportunity2__c instead of its Id (Lightning lookup components show
    the related record's Name; not all DOM paths expose the underlying Id).
    SOQL rejects non-Id values, so we must resolve to a real Id before
    querying for siblings.

    Strategy:
      1. If the value already looks like an SF Id, use it.
      2. Otherwise, REST-fetch the quote's SBQQ__Opportunity2__c field. The
         REST API always returns Ids for lookup fields.

    Returns None for new records (no Id to fall back to) or REST failures —
    cascade detection is best-effort; never raise.
    """
    candidate = record.get('SBQQ__Opportunity2__c')
    if _looks_like_sf_id(candidate):
        return candidate

    record_id = record.get('Id')
    if not record_id:
        # New record + non-Id opportunity value: nothing to resolve against.
        return None

    cache_key = (org_id, record_id)
    entry = _opp_id_cache.get(cache_key)
    if entry and time.time() - entry['ts'] < _OPP_ID_CACHE_TTL:
        return entry['opp_id']

    try:
        access_token, instance_url = get_org_auth(org_id)
        rec = fetch_record(
            instance_url, access_token, object_type, record_id,
            ['SBQQ__Opportunity2__c'],
        )
    except Exception as e:
        log.warning("Opportunity Id resolution failed for %s/%s (org=%s): %s",
                    object_type, record_id, org_id or "global", e)
        return None

    resolved = rec.get('SBQQ__Opportunity2__c')
    if not _looks_like_sf_id(resolved):
        _opp_id_cache[cache_key] = {'ts': time.time(), 'opp_id': None}
        return None

    _opp_id_cache[cache_key] = {'ts': time.time(), 'opp_id': resolved}
    log.debug("Resolved opportunity Id for quote %s: scraped=%r → %s",
              record_id, candidate, resolved)
    return resolved


def _is_truthy_primary(value):
    """Normalize the variety of shapes the SF Boolean field arrives in.
    The page payload may carry Python bools, "true"/"false" strings (any case),
    "1"/"0", or numeric 0/1 depending on which scraper path produced it.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ('true', '1', 'yes')
    if isinstance(value, (int, float)):
        return bool(value)
    return False


def _find_primary_sibling(opp_id, exclude_quote_id, org_id):
    """Return (Id, Name) of the existing primary quote on this opportunity, or
    (None, None) if there is none. Excludes the quote the user is currently
    editing so we don't match their own record.

    The detection logic is: "user has Primary=true in their payload AND another
    quote on the same opp also has Primary=true in the database". That state can
    only exist mid-flip — once the save commits, CPQ will have unset the sibling.
    So the existence of a primary sibling itself signals the cascade is pending.

    Cached for _SIBLING_CACHE_TTL to avoid double-querying on health-check + explain.
    """
    if not opp_id:
        return None, None

    safe_opp = _sanitize_soql_id(opp_id)
    safe_self = _sanitize_soql_id(exclude_quote_id) if exclude_quote_id else ''
    key = (org_id, safe_opp, safe_self)

    entry = _sibling_cache.get(key)
    if entry and time.time() - entry['ts'] < _SIBLING_CACHE_TTL:
        return entry['id'], entry['name']

    where = [
        f"SBQQ__Opportunity2__c = '{safe_opp}'",
        "SBQQ__Primary__c = true",
    ]
    if safe_self:
        where.append(f"Id != '{safe_self}'")
    soql = f"SELECT Id, Name FROM SBQQ__Quote__c WHERE {' AND '.join(where)} LIMIT 1"

    try:
        access_token, instance_url = get_org_auth(org_id)
        url = f"{instance_url}/services/data/{API_VERSION}/query/"
        resp = requests.get(
            url,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
            },
            params={"q": soql},
            timeout=30,
        )
    except Exception as e:
        log.warning("Sibling-primary lookup failed for opp=%s (org=%s): %s",
                    opp_id, org_id or "global", e)
        return None, None

    if resp.status_code != 200:
        log.warning("Sibling-primary lookup HTTP %d for opp=%s: %s",
                    resp.status_code, opp_id, resp.text[:200])
        return None, None

    records = resp.json().get("records", [])
    if not records:
        # Cache the negative result too — no sibling means no cascade possible
        # on this opp until something else changes.
        _sibling_cache[key] = {'ts': time.time(), 'id': None, 'name': None}
        return None, None

    sibling_id = records[0]["Id"]
    sibling_name = records[0].get("Name")
    _sibling_cache[key] = {'ts': time.time(), 'id': sibling_id, 'name': sibling_name}
    log.debug("Found primary sibling on opp=%s: %s (%s)", opp_id, sibling_name, sibling_id)
    return sibling_id, sibling_name


def _build_simulated_sibling(sibling_id, object_type, org_id):
    """Hydrate the sibling's persisted state and return a record dict
    representing what it will look like AFTER the CPQ trigger flips its
    Primary field. Returns None if hydration fails (no auth, fetch error,
    sibling deleted between query and fetch, no rules cached).

    Hydrates the same field set we hydrate for the user's own record:
    formula_fields ∪ prior_fields. Less than that and rules referencing
    other fields would silently evaluate to False/blank — exactly the
    bug we wrote _attach_persisted_state to fix.
    """
    prior_fields = set(cache.load_prior_field_index(object_type, org_id=org_id) or [])
    formula_fields = set(cache.load_formula_field_index(object_type, org_id=org_id) or [])
    fields_to_fetch = sorted(prior_fields | formula_fields)

    if not fields_to_fetch:
        # No rules reference any field on this object — nothing to simulate.
        return None

    try:
        access_token, instance_url = get_org_auth(org_id)
        sibling = fetch_record(
            instance_url, access_token, object_type, sibling_id, fields_to_fetch
        )
    except Exception as e:
        log.warning("Sibling hydration failed for %s/%s (org=%s): %s",
                    object_type, sibling_id, org_id or "global", e)
        return None

    # Build the simulated record. Persisted values form the base; the trigger's
    # effect is layered on top: Primary flips to false, and _prior records that
    # it WAS true so ISCHANGED/PRIORVALUE evaluators see the transition.
    simulated = {
        'attributes': {
            'type': object_type,
            'url': f"/services/data/{API_VERSION}/sobjects/{object_type}/{sibling_id}",
        },
        'Id': sibling_id,
    }
    for f in fields_to_fetch:
        if f in sibling:
            simulated[f] = sibling[f]

    simulated['SBQQ__Primary__c'] = False
    simulated['_prior'] = {f: sibling.get(f) for f in prior_fields}
    # Even if no rule references PRIORVALUE(Primary), force-record it: the
    # cascade itself depends on the transition, and the simulated branch
    # evaluator may consult it.
    simulated['_prior']['SBQQ__Primary__c'] = True
    return simulated


def evaluate_cascades(record, object_type, org_id, label_map=None, sf_user_id=None):
    """Detect any side-effect cascades the upcoming save would trigger and
    return validation errors that would fire on the affected related records.

    Each returned error has the same shape as get_validation_error_details
    plus three extra keys for UI rendering:
      - cause:                 machine-readable cascade identifier
      - affected_record_id:    Id of the related record the rule fires on
      - affected_record_name:  Name of that record (for display)

    Returns [] when no cascade applies, no sibling exists, hydration fails,
    or no rules fire on the simulated state. Detection failures are logged
    but never raised — a cascade-detection bug should never block the main
    evaluation.

    Not cached: sibling state can change asynchronously (someone else editing
    the opp), so each call re-evaluates. Lower-level caches (_sibling_cache,
    persisted-values cache) keep the cost low.
    """
    # ── cpq_primary_cascade ──────────────────────────────────────────────
    if object_type != 'SBQQ__Quote__c':
        print("not a quote")
        return []

    if not _is_truthy_primary(record.get('SBQQ__Primary__c')):
        print("not truthy")
        return []

    # Page scrapers sometimes hand us the Opportunity's display name in this
    # field; SOQL needs the Id. Resolve through REST when needed.
    opp_id = _resolve_opportunity_id(record, object_type, org_id)
    if not opp_id:
        print("no opp id")
        return []

    sibling_id, sibling_name = _find_primary_sibling(
        opp_id, record.get('Id'), org_id
    )
    if not sibling_id:
        # No existing primary on this opp → either user already saved as
        # primary previously, or this is the first primary for the opp.
        # Either way, no cascade.
        print("no sibling id")
        return []

    log.info(
        "CPQ primary cascade detected: simulating Primary→false on sibling "
        "%s (%s) of opp=%s (org=%s)",
        sibling_name or sibling_id, sibling_id, opp_id, org_id or "global",
    )

    simulated = _build_simulated_sibling(sibling_id, object_type, org_id)
    if not simulated:
        return []

    # The sibling is evaluated by the same rules as the user's own record, so it
    # needs the same $-globals. Without this every $-reference on the cascade
    # path resolves to None — including the fully-supported $Setup/$User — so a
    # bypass-wrapped rule could never be reported as a cascade. Best-effort by
    # this module's contract: attach_globals never raises and its status is not
    # propagated, so a globals failure here logs WARN and leaves the main
    # response's own (independently hydrated) markers alone.
    #
    # sf_user_id is the same verified rep the main record hydrated under: the
    # sibling is evaluated by the same $-gated rules, so resolving it against a
    # different identity would let a bypass apply on one path and not the other.
    attach_globals(simulated, org_id, object_type, sf_user_id=sf_user_id)

    rules = cache.load_validation_rules(object_type, org_id=org_id) or []
    # Same exclusion the main path makes (validation._partition_unevaluatable_rules,
    # inlined here to avoid importing validation back into a module it imports): a
    # rule whose $-globals we can't resolve must produce neither a fire nor a pass,
    # and on this path a bogus fire would be reported against a SIBLING record the
    # rep isn't even editing.
    rules = [r for r in rules if not unsupported_global_paths(r.get("global_refs") or [])]
    if not rules:
        return []

    # is_new=False: the simulated sibling is an existing record we just fetched.
    errors = get_validation_error_details(
        simulated, rules, is_new=False, label_map=label_map, org_id=org_id,
    )
    if not errors:
        log.debug(
            "Cascade simulation produced no errors on sibling %s (%s)",
            sibling_name or sibling_id, sibling_id,
        )
        return []

    for err in errors:
        err['cause'] = 'cpq_primary_cascade'
        err['affected_record_id'] = sibling_id
        err['affected_record_name'] = sibling_name
        # Resolve labels on the cascade record's fields the same way
        # validation.py does for the user's own record.
        if label_map:
            for field in err.get('fields', []):
                api = field.get('api_name')
                if api and 'label' not in field:
                    field['label'] = label_map.get(api, api)

    log.info(
        "CPQ primary cascade: %d rule(s) would fire on sibling %s (%s)",
        len(errors), sibling_name or sibling_id, sibling_id,
    )
    return errors
