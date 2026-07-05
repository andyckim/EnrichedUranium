"""
Sync CPQ Price Rules from Salesforce into the cache, then use them to
explain quote-line pricing on demand ("why is this priced this way?").

Two-phase design, mirroring rules/product.py:
  1. sync_pricing_rules() — pulls every active SBQQ__PriceRule__c plus its
     PriceCondition and PriceAction children, plus field labels for any
     object referenced by those conditions/actions, and stores them in the
     configured cache backend. Triggered at startup or via
     /api/sync-pricing-rules.
  2. process_pricing_payload() — called per request from the extension.
     Reads rules from cache (no Salesforce round-trip on the hot path),
     evaluates each rule against each quote line in priority order, and
     returns a per-line trace of which rules touched which fields.

V1 deliberately punts on three CPQ features that complicate deterministic
simulation; rules using them are tagged with a `unsupported` reason so the
caller can fall through to the LLM explainer (the same pattern used in
formula._llm_explain_branch). The three are:
  - Lookup queries (SBQQ__SourceLookupField__c set) — would need a
    request-time SOQL query against an arbitrary lookup object. Phase 2.
  - Summary variables — cross-line aggregations. Phase 2.
  - Custom condition logic (SBQQ__ConditionsMet__c == 'Custom') — needs a
    boolean expression parser over condition indices. Phase 2.

The condition operators reuse product.py's _OPERATOR_MAP (and its semantics)
because CPQ uses the same operator vocabulary across both rule families.
Formula-source actions use rules/formula.py's evaluator directly — same
formula language, no separate parser.
"""

import logging
import re

import requests

from quopilot.rules.formula import _humanize_field, parse_formula
from quopilot.rules.formula import evaluate as _eval_formula
from quopilot.rules.product import _describe_operator
from quopilot.salesforce.api import API_VERSION
from quopilot.salesforce.auth import get_org_auth
from quopilot.storage import cache

log = logging.getLogger("quopilot.rules.pricing")


# ── Salesforce fetchers (used only during sync) ──

def _sf_headers(access_token):
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }


def _sanitize_soql_id(value):
    return re.sub(r'[^a-zA-Z0-9]', '', value or '')


def _soql(instance_url, access_token, query):
    url = f"{instance_url}/services/data/{API_VERSION}/query/"
    resp = requests.get(
        url, headers=_sf_headers(access_token), params={"q": query}, timeout=30,
    )
    if resp.status_code != 200:
        log.error("SOQL query failed (%d): %s", resp.status_code, resp.text)
        raise RuntimeError(f"SOQL query failed ({resp.status_code}): {resp.text}")
    return resp.json().get("records", [])


def _fetch_all_pricing_rules(instance_url, access_token):
    """Fetch every active SBQQ__PriceRule__c via SOQL.

    Field set reflects the CPQ schema actually present in this org (verified
    via the Tooling API's FieldDefinition). Notably absent (vs other CPQ
    versions): SBQQ__Description__c, SBQQ__Type__c, SBQQ__Scope__c. The rule
    itself carries SBQQ__TargetObject__c, which lets actions inherit a default
    target if they don't set one explicitly (though we don't currently use that).

    Order by SBQQ__EvaluationOrder__c so cached rules are pre-sorted —
    request-time evaluation can iterate without resorting on every call.
    """
    query = (
        "SELECT Id, Name, SBQQ__Active__c, "
        "SBQQ__EvaluationOrder__c, SBQQ__EvaluationEvent__c, "
        "SBQQ__ConditionsMet__c, SBQQ__AdvancedCondition__c, "
        "SBQQ__LookupObject__c, SBQQ__TargetObject__c "
        "FROM SBQQ__PriceRule__c "
        "WHERE SBQQ__Active__c = true "
        "ORDER BY SBQQ__EvaluationOrder__c NULLS LAST, Name"
    )
    log.debug("Fetching price rules from %s", instance_url)
    records = _soql(instance_url, access_token, query)
    log.debug("Fetched %d price rule(s)", len(records))
    return records


def _fetch_price_conditions(instance_url, access_token, rule_id):
    """Fetch PriceConditions for a rule, ordered by Index for stable display.

    The tested side can be a plain field (SBQQ__Field__c), a formula
    (SBQQ__TestedFormula__c), or a Summary Variable (SBQQ__TestedVariable__c).
    The right-hand side can be a literal (SBQQ__Value__c) or a Filter*
    expression (SBQQ__FilterFormula__c / SBQQ__FilterVariable__c). V1 only
    supports plain-field LHS + literal RHS — the others get tagged as
    unsupported by _rule_unsupported_reason.
    """
    safe_id = _sanitize_soql_id(rule_id)
    query = (
        "SELECT Id, SBQQ__Index__c, SBQQ__Object__c, "
        "SBQQ__Field__c, SBQQ__Operator__c, SBQQ__Value__c, "
        "SBQQ__TestedFormula__c, SBQQ__TestedVariable__c, "
        "SBQQ__FilterType__c, SBQQ__FilterFormula__c, SBQQ__FilterVariable__c "
        "FROM SBQQ__PriceCondition__c "
        f"WHERE SBQQ__Rule__c = '{safe_id}' "
        "ORDER BY SBQQ__Index__c NULLS LAST"
    )
    return _soql(instance_url, access_token, query)


def _fetch_price_actions(instance_url, access_token, rule_id):
    """Fetch PriceActions for a rule, ordered by Order for stable display.

    The action target is SBQQ__Field__c on SBQQ__TargetObject__c. The source
    of the new value is one of: SBQQ__Value__c (literal), SBQQ__Formula__c
    (formula), SBQQ__ValueField__c (another field on the target record),
    SBQQ__SourceLookupField__c (lookup query), SBQQ__SourceVariable__c
    (Summary Variable). V1 supports literal/formula/value-field; the latter
    two are routed to the unsupported list.
    """
    safe_id = _sanitize_soql_id(rule_id)
    query = (
        "SELECT Id, SBQQ__Order__c, SBQQ__TargetObject__c, SBQQ__Field__c, "
        "SBQQ__Value__c, SBQQ__Formula__c, SBQQ__ValueField__c, "
        "SBQQ__SourceLookupField__c, SBQQ__SourceVariable__c "
        "FROM SBQQ__PriceAction__c "
        f"WHERE SBQQ__Rule__c = '{safe_id}' "
        "ORDER BY SBQQ__Order__c NULLS LAST"
    )
    return _soql(instance_url, access_token, query)


def _fetch_field_labels(instance_url, access_token, object_type):
    """api_name → label map via Describe. Soft-fails on unknown sObjects."""
    url = f"{instance_url}/services/data/{API_VERSION}/sobjects/{object_type}/describe"
    resp = requests.get(url, headers=_sf_headers(access_token), timeout=30)
    if resp.status_code != 200:
        log.warning("Describe failed for %s (%d) — skipping field labels",
                    object_type, resp.status_code)
        return {}
    return {f["name"]: f["label"] for f in resp.json().get("fields", [])}


# CPQ "Object" picklist on a PriceCondition / PriceAction is a friendly name;
# map to the actual sObject API for Describe + payload routing.
_OBJECT_TO_API = {
    "Quote": "SBQQ__Quote__c",
    "Quote Line": "SBQQ__QuoteLine__c",
    "Quote Line Group": "SBQQ__QuoteLineGroup__c",
    "Product": "Product2",
    "Product Option": "SBQQ__ProductOption__c",
    "Asset": "Asset",
    "Pricebook Entry": "PricebookEntry",
}


# CPQ's SBQQ__Field__c on PriceAction (and partially on PriceCondition) is a
# curated picklist whose values are sometimes friendly aliases like
# "Discount (%)" rather than API names. The aliases don't appear in the
# sObject's Describe field labels, so the inverse-label lookup misses them.
# Hardcoded mapping per object resolves the gap. Verified field names against
# the org's actual schema via FieldDefinition tooling query.
_PRICING_FIELD_ALIASES = {
    "Quote Line": {
        "Unit Price":     "SBQQ__NetPrice__c",            # net unit price after discounts
        "Discount (%)":   "SBQQ__Discount__c",            # SBQQ__Discount__c is "Additional Disc. (%)" in describe
        "Discount (Amt)": "SBQQ__AdditionalDiscountAmount__c",
        "Markup (%)":     "SBQQ__MarkupRate__c",
        "Markup (Amt)":   "SBQQ__MarkupAmount__c",
    },
}


def _api_for_object(name):
    """Return the sObject API name for a CPQ-friendly Object label, or the
    input unchanged if it already looks like an API name (ends with __c or
    is a standard sObject we recognize)."""
    if not name:
        return None
    if name in _OBJECT_TO_API:
        return _OBJECT_TO_API[name]
    return name  # already an API name, or unknown — let caller decide


def _collect_referenced_objects(conditions, actions):
    """All sObjects referenced by either side of any rule. Drives the
    Describe calls during sync.

    Operates on raw SOQL response keys (SBQQ__Object__c / SBQQ__TargetObject__c)
    — runs before doc normalization to canonical internal keys.
    """
    objects = set()
    for c in conditions:
        api = _api_for_object(c.get("SBQQ__Object__c"))
        if api:
            objects.add(api)
    for a in actions:
        api = _api_for_object(a.get("SBQQ__TargetObject__c"))
        if api:
            objects.add(api)
    return objects


# ── Sync ──

def sync_pricing_rules(org_id=None):
    """Fetch all price rules + conditions + actions + field labels from
    Salesforce and store them in the configured cache backend.

    Returns the number of rules synced. Mirrors sync_product_rules.

    Note: in this org's CPQ version, SBQQ__Field__c on both PriceCondition
    and PriceAction stores the field's *display label* (e.g. "Product Code"),
    not its API name. We translate label → API at sync time using the inverse
    of the Describe response, so the runtime evaluator (and the line record
    payload from the extension) can use API names everywhere. The original
    label is preserved on the cached doc as `*_field_label` for display.
    """
    log.info("Starting price rule sync (org=%s)", org_id or "global")
    access_token, instance_url = get_org_auth(org_id)
    rules = _fetch_all_pricing_rules(instance_url, access_token)

    conditions_by_rule = {}
    actions_by_rule = {}
    referenced_objects = set()

    for rule in rules:
        conds = _fetch_price_conditions(instance_url, access_token, rule["Id"])
        acts = _fetch_price_actions(instance_url, access_token, rule["Id"])
        conditions_by_rule[rule["Id"]] = conds
        actions_by_rule[rule["Id"]] = acts
        referenced_objects |= _collect_referenced_objects(conds, acts)

    log.debug("Fetching field labels for %d referenced object(s): %s",
              len(referenced_objects), referenced_objects)
    # Per-object label maps so we can resolve labels against the right object
    # — Quote Line and Quote may share label strings ("Account") but mean
    # different fields. Inverse map drives the label → API translation.
    labels_by_object = {}
    inverse_by_object = {}
    for obj_api in referenced_objects:
        api_to_label = _fetch_field_labels(instance_url, access_token, obj_api)
        labels_by_object[obj_api] = api_to_label
        inverse_by_object[obj_api] = {v: k for k, v in api_to_label.items()}

    docs = []
    for rule in rules:
        translated_conds = [
            _translate_condition(c, inverse_by_object)
            for c in conditions_by_rule[rule["Id"]]
        ]
        translated_acts = [
            _translate_action(a, inverse_by_object)
            for a in actions_by_rule[rule["Id"]]
        ]
        docs.append({
            "rule_id": rule["Id"],
            "name": rule.get("Name", ""),
            "evaluation_order": rule.get("SBQQ__EvaluationOrder__c"),
            "evaluation_event": rule.get("SBQQ__EvaluationEvent__c") or "",
            "conditions_met": rule.get("SBQQ__ConditionsMet__c") or "All",
            "advanced_condition": rule.get("SBQQ__AdvancedCondition__c") or "",
            "lookup_object": rule.get("SBQQ__LookupObject__c") or "",
            "target_object": rule.get("SBQQ__TargetObject__c") or "",
            "conditions": translated_conds,
            "actions": translated_acts,
            "field_labels": _label_subset_from_translated(
                translated_conds, translated_acts, labels_by_object,
            ),
        })

    cache.store_pricing_rules(docs, org_id=org_id)
    log.info("Price rule sync complete: %d rule(s) cached (org=%s)",
             len(docs), org_id or "global")
    return len(docs)


def _resolve_field_to_api(label, object_label, inverse_by_object):
    """Translate a CPQ-stored field LABEL to its sObject API name.

    Resolution order:
      1. Hardcoded CPQ pricing alias (e.g. "Discount (%)" → SBQQ__Discount__c).
         These don't appear in the Describe label set so the inverse lookup
         would miss them.
      2. Inverse of the Describe label map for the condition/action's object.
      3. Input unchanged — runtime will then visibly fail to find the field,
         which is preferable to silently substituting nothing.

    The label, not the api_name, is what _PRICING_FIELD_ALIASES is keyed by —
    if a literal API name is somehow stored in SBQQ__Field__c (the picklist
    permits both forms) it skips alias lookup and goes straight to inverse.
    """
    if not label:
        return ""
    aliases = _PRICING_FIELD_ALIASES.get(object_label or "", {})
    if label in aliases:
        return aliases[label]
    api_obj = _api_for_object(object_label)
    if not api_obj:
        return label
    inverse = inverse_by_object.get(api_obj, {})
    return inverse.get(label, label)


def _translate_condition(c, inverse_by_object):
    """Raw SOQL condition row → canonical internal dict.

    `tested_field` becomes the API name; `tested_field_label` preserves the
    original display label. Carries the unsupported-feature markers
    (TestedFormula / TestedVariable / Filter*) through unchanged for
    _rule_unsupported_reason.
    """
    api_field = _resolve_field_to_api(
        c.get("SBQQ__Field__c"), c.get("SBQQ__Object__c"), inverse_by_object,
    )
    return {
        "condition_id":       c.get("Id", ""),
        "index":              c.get("SBQQ__Index__c"),
        "object":             c.get("SBQQ__Object__c", ""),
        "tested_field":       api_field,
        "tested_field_label": c.get("SBQQ__Field__c") or "",
        "operator":           c.get("SBQQ__Operator__c", ""),
        "value":              c.get("SBQQ__Value__c"),
        # PriceCondition doesn't have a source-field column in this CPQ
        # version — leave empty for runtime back-compat with test fixtures
        # that synthesize source_field directly.
        "source_field":       "",
        "tested_formula":     c.get("SBQQ__TestedFormula__c") or "",
        "tested_variable":    c.get("SBQQ__TestedVariable__c") or "",
        "filter_type":        c.get("SBQQ__FilterType__c") or "",
        "filter_formula":     c.get("SBQQ__FilterFormula__c") or "",
        "filter_variable":    c.get("SBQQ__FilterVariable__c") or "",
    }


def _translate_action(a, inverse_by_object):
    """Raw SOQL action row → canonical internal dict.

    Both `target_field` (set field) and `source_field` (when ValueField is
    set) get label → API translated against the action's TargetObject.
    Originals preserved as `*_field_label` for display.
    """
    target_object = a.get("SBQQ__TargetObject__c", "")
    api_target = _resolve_field_to_api(
        a.get("SBQQ__Field__c"), target_object, inverse_by_object,
    )
    api_source = _resolve_field_to_api(
        a.get("SBQQ__ValueField__c"), target_object, inverse_by_object,
    )
    return {
        "action_id":          a.get("Id", ""),
        "order":              a.get("SBQQ__Order__c"),
        "target_object":      target_object,
        "target_field":       api_target,
        "target_field_label": a.get("SBQQ__Field__c") or "",
        # Source object isn't a separate field on PriceAction in this CPQ
        # version — value-field reads from the target record. Empty string
        # keeps runtime back-compat.
        "source_object":      "",
        "source_field":       api_source,
        "source_field_label": a.get("SBQQ__ValueField__c") or "",
        "value":              a.get("SBQQ__Value__c"),
        "formula":            a.get("SBQQ__Formula__c") or "",
        "lookup_query_id":    a.get("SBQQ__SourceLookupField__c") or "",
        "source_variable":    a.get("SBQQ__SourceVariable__c") or "",
    }


def _label_subset_from_translated(conditions, actions, labels_by_object):
    """Build {api_name: label} for the fields actually referenced by this rule.

    Operates on translated conditions/actions, so the api_name keys are the
    real API names rather than the labels the SBQQ__Field__c column stores.
    Used by the renderer to humanize field references in trace descriptions.
    """
    pairs = set()
    for c in conditions:
        if c.get("tested_field"):
            pairs.add((_api_for_object(c.get("object")), c["tested_field"]))
    for a in actions:
        if a.get("target_field"):
            pairs.add((_api_for_object(a.get("target_object")), a["target_field"]))
        if a.get("source_field"):
            pairs.add((_api_for_object(a.get("target_object")), a["source_field"]))

    out = {}
    for obj_api, field_api in pairs:
        labels = labels_by_object.get(obj_api, {})
        if field_api in labels:
            out[field_api] = labels[field_api]
    return out


# ── Runtime evaluation (reads from cache only) ──

def _to_comparable(v):
    """Coerce a stored CPQ value (always a string in PriceCondition.Value)
    to a Python value that's comparable to the record state. Numbers stay
    numbers, the literal strings 'true'/'false' become bools, everything
    else stays a string. Mirrors the loose-typing behavior CPQ exhibits in
    its own evaluator."""
    if v is None:
        return None
    if isinstance(v, (int, float, bool)):
        return v
    s = str(v).strip()
    if not s:
        return ""
    sl = s.lower()
    if sl == "true":
        return True
    if sl == "false":
        return False
    try:
        if "." in s:
            return float(s)
        return int(s)
    except ValueError:
        return s


def _eval_condition(cond, scope_record, quote_record):
    """Evaluate one PriceCondition against the appropriate scope record.

    The condition's `object` field tells us which record to test against —
    Quote conditions look at the quote header, Quote Line conditions look at
    the line. Returns True/False. Unsupported operators return False (with a
    warning log) rather than raising, so a single bad condition doesn't kill
    the whole rule evaluation.
    """
    api_obj = _api_for_object(cond.get("object", ""))
    record = quote_record if api_obj == "SBQQ__Quote__c" else scope_record
    field = cond.get("tested_field", "")
    if not field:
        return False

    actual = record.get(field)
    op = (cond.get("operator") or "").strip().lower()

    # Source-field comparison: condition value comes from another record field
    # rather than the literal `value`. Common in cross-record rules.
    src_field = cond.get("source_field") or ""
    if src_field:
        expected = record.get(src_field)
    else:
        expected = _to_comparable(cond.get("value"))

    if isinstance(actual, str) and not isinstance(expected, str) and expected is not None:
        # Loose-typing: if record stores "5" (string) but condition value is
        # 5 (int), compare numerically. Same coercion CPQ applies.
        actual_cmp = _to_comparable(actual)
    else:
        actual_cmp = actual

    if op in ("equals", "="):
        return actual_cmp == expected
    if op in ("not equals", "!=", "<>"):
        return actual_cmp != expected
    if op in ("less than", "<"):
        return _safe_lt(actual_cmp, expected)
    if op in ("greater than", ">"):
        return _safe_lt(expected, actual_cmp)
    if op in ("less or equals", "<="):
        return actual_cmp == expected or _safe_lt(actual_cmp, expected)
    if op in ("greater or equals", ">="):
        return actual_cmp == expected or _safe_lt(expected, actual_cmp)
    if op == "starts with":
        return str(actual or "").startswith(str(expected or ""))
    if op == "ends with":
        return str(actual or "").endswith(str(expected or ""))
    if op == "contains":
        return str(expected or "") in str(actual or "")
    if op == "includes":
        # CPQ "includes" usually applies to multi-picklist semicolon strings.
        return str(expected or "") in [
            v.strip() for v in str(actual or "").split(";")
        ]

    log.warning("Unsupported price-condition operator: %r — treating as FALSE", op)
    return False


def _safe_lt(a, b):
    """Numeric < that doesn't raise on None/strings. Mirrors SF's coercion:
    None compares as 0 in numeric contexts, strings short-circuit to False."""
    try:
        return (a if a is not None else 0) < (b if b is not None else 0)
    except TypeError:
        return False


def _conditions_match(conditions, conditions_met, line_record, quote_record):
    """Apply the rule's ConditionsMet logic to its conditions. V1 supports
    All and Any; Custom is rejected upstream."""
    if not conditions:
        # CPQ semantics: a rule with zero conditions fires on every record.
        return True
    results = [_eval_condition(c, line_record, quote_record) for c in conditions]
    if (conditions_met or "All").lower() == "any":
        return any(results)
    return all(results)


def _resolve_action_value(action, line_record, quote_record):
    """Return the value an action would write to its target field, or
    raise a ValueError tagged with a reason if the action uses a feature
    V1 doesn't support (lookup queries, summary variables).
    """
    # Lookup queries — phase 2.
    if action.get("lookup_query_id"):
        raise ValueError("lookup_query")

    src_object = action.get("source_object") or ""
    src_field = action.get("source_field") or ""
    formula = action.get("formula") or ""
    literal = action.get("value")

    if formula:
        # Reuse the validation-rule formula evaluator. The formula sees the
        # line record by default; access to the quote header relies on the
        # caller priming line_record with the relevant fields (mirroring how
        # validation.py builds an evaluation context).
        try:
            ast = parse_formula(formula)
            return _eval_formula(ast, line_record, is_new=False)
        except Exception as e:
            log.warning("Price action formula failed to evaluate: %s — %s", formula, e)
            raise ValueError("formula_error")

    if src_field:
        src_record = quote_record if _api_for_object(src_object) == "SBQQ__Quote__c" else line_record
        return src_record.get(src_field)

    return _to_comparable(literal)


def _format_value_for_humans(v):
    """Render a value for inclusion in a description string.

    Mirrors the validation describer's lightweight formatting — no money
    or percent inference, just sensible quoting for strings and pass-through
    for primitives. The renderer can apply prettier formatting downstream
    if it has the field's metadata.
    """
    if v is None:
        return "blank"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    return f'"{v}"'


def _describe_conditions(conditions, conditions_met, label_map):
    """Plain-English summary of a rule's conditions.

    Reuses _describe_operator from product.py for operator vocabulary —
    same operator set, same translation. Composes with the rule's
    ConditionsMet logic to produce a single sentence.
    """
    if not conditions:
        return "This rule fires for every line."
    parts = []
    for c in conditions:
        obj = c.get("object", "")
        field = _humanize_field(c.get("tested_field", ""), label_map)
        op = _describe_operator(c.get("operator", ""))
        if c.get("source_field"):
            value_str = _humanize_field(c.get("source_field"), label_map)
        else:
            value_str = _format_value_for_humans(_to_comparable(c.get("value")))
        prefix = f"{obj} " if obj else ""
        parts.append(f"{prefix}{field} {op} {value_str}")
    joiner = " and " if (conditions_met or "All").lower() == "all" else " or "
    return f"This rule fires when {joiner.join(parts)}."


def _describe_action(action, new_value, label_map):
    """Plain-English summary of one mutation: '<rule> set <field> to <value>'.

    new_value is the resolved value the action wrote (passed in so we don't
    re-resolve it) and is rendered using the same humanizer as conditions.
    """
    target = _humanize_field(action.get("target_field", ""), label_map)
    formula = action.get("formula") or ""
    if formula:
        return f"set {target} to the result of: {formula}"
    src = action.get("source_field") or ""
    if src:
        src_human = _humanize_field(src, label_map)
        return f"set {target} from {src_human} ({_format_value_for_humans(new_value)})"
    return f"set {target} to {_format_value_for_humans(new_value)}"


def _rule_unsupported_reason(rule):
    """Return a string reason if V1 can't deterministically explain the rule,
    or None if it can. Caller routes unsupported rules to the LLM fallback
    in a future revision; for V1 they're simply marked in the response.

    Checks rule-level flags (custom logic, lookup object) plus walks each
    condition and action for the per-row variants — Summary Variables
    (SBQQ__TestedVariable__c / SBQQ__SourceVariable__c), formula-based
    LHS conditions (SBQQ__TestedFormula__c), and Filter* expressions.
    """
    if (rule.get("conditions_met") or "All").lower() == "custom":
        return "custom_condition_logic"
    if rule.get("lookup_object"):
        # Rule itself declares a lookup object — most actions will use it.
        return "lookup_object"

    for cond in rule.get("conditions", []):
        if cond.get("tested_formula"):
            return "formula_condition"
        if cond.get("tested_variable"):
            return "summary_variable"
        if cond.get("filter_formula") or cond.get("filter_variable"):
            return "filter_condition"

    for action in rule.get("actions", []):
        if action.get("lookup_query_id"):
            return "lookup_query"
        if action.get("source_variable"):
            return "summary_variable"

    return None


def process_pricing_payload(payload, org_id=None):
    """Compute a per-line pricing trace for the quote in `payload`.

    Payload shape (mirrors /api/explain conventions):
        {
          recordId: <quote Id>,
          objectType: 'SBQQ__Quote__c',
          quote: { <SBQQ__Quote__c field map, API names> },
          lines: [ { Id, <SBQQ__QuoteLine__c field map> }, ... ],
        }

    The quote field map is optional — if absent, conditions targeting Quote
    fields evaluate against an empty dict and will mostly return False, the
    same behavior as if the quote header genuinely had no values.

    Returns:
        {
          'lines': [ {
              line_id, product, field_traces: { <api_name>: [ {rule, rule_id,
              from, to, because, action_description}, ... ] },
              skipped_rules: [ {rule, rule_id, reason}, ... ]
          } ]
        }
    """
    quote = payload.get("quote") or {}
    lines = payload.get("lines") or []
    log.info(
        "Processing pricing payload: quote=%s lines=%d (org=%s)",
        payload.get("recordId"), len(lines), org_id or "global",
    )

    # Fail loud, never silent: reading cached pricing rules requires a real org.
    # The cache boundary (cache._ns) raises on a falsy org_id; this guard returns
    # a graceful degraded result instead of a 500. Unreachable once the auth gate
    # rejects no-org tokens; defense-in-depth. (See the evaluation_status
    # contract in rules/validation.py.)
    if not org_id:
        log.warning("Degraded /api/explain-pricing: no org — cache access requires a real org")
        return {"lines": [], "evaluation_status": "degraded", "degraded_reason": "no_org"}

    rules = cache.load_pricing_rules(org_id=org_id)
    if not rules:
        # Lazy sync mirrors the product-rule path. Failure here propagates;
        # caller can decide to suppress for a partial response.
        log.info("Pricing rule cache empty — triggering lazy sync (org=%s)", org_id or "global")
        sync_pricing_rules(org_id=org_id)
        rules = cache.load_pricing_rules(org_id=org_id)

    line_results = []
    for line in lines:
        line_state = dict(line)
        field_traces = {}
        skipped = []

        for rule in rules:
            unsupported = _rule_unsupported_reason(rule)
            if unsupported:
                skipped.append({
                    "rule": rule.get("name", ""),
                    "rule_id": rule.get("rule_id", ""),
                    "reason": unsupported,
                })
                continue

            try:
                if not _conditions_match(
                    rule.get("conditions", []),
                    rule.get("conditions_met", "All"),
                    line_state,
                    quote,
                ):
                    continue
            except Exception as e:
                log.warning(
                    "Condition evaluation crashed for rule %s — skipping: %s",
                    rule.get("name"), e,
                )
                skipped.append({
                    "rule": rule.get("name", ""),
                    "rule_id": rule.get("rule_id", ""),
                    "reason": "condition_error",
                })
                continue

            label_map = rule.get("field_labels", {})
            because = _describe_conditions(
                rule.get("conditions", []),
                rule.get("conditions_met", "All"),
                label_map,
            )

            for action in rule.get("actions", []):
                target_field = action.get("target_field", "")
                if not target_field:
                    continue
                # We only trace mutations on the line itself in V1 — quote-header
                # mutations are out of scope for the per-line UI affordance.
                if _api_for_object(action.get("target_object")) == "SBQQ__Quote__c":
                    continue

                old_value = line_state.get(target_field)
                try:
                    new_value = _resolve_action_value(action, line_state, quote)
                except ValueError as e:
                    skipped.append({
                        "rule": rule.get("name", ""),
                        "rule_id": rule.get("rule_id", ""),
                        "reason": str(e),
                    })
                    continue

                if old_value == new_value:
                    # Action would set the same value — not a meaningful trace
                    # entry. CPQ records this as a no-op too.
                    continue

                trace_entry = {
                    "rule": rule.get("name", ""),
                    "rule_id": rule.get("rule_id", ""),
                    "from": old_value,
                    "to": new_value,
                    "because": because,
                    "action_description": _describe_action(action, new_value, label_map),
                }
                field_traces.setdefault(target_field, []).append(trace_entry)
                line_state[target_field] = new_value

        line_results.append({
            "line_id": line.get("Id"),
            "product": line.get("SBQQ__ProductName__c") or line.get("Name"),
            "field_traces": field_traces,
            "skipped_rules": skipped,
        })

    log.info(
        "Pricing analysis complete: %d line(s), %d trace entr(ies)",
        len(line_results),
        sum(sum(len(v) for v in lr["field_traces"].values()) for lr in line_results),
    )
    return {"lines": line_results}
