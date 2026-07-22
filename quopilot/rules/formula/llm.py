"""LLM fallback for branches the deterministic describer can't explain well,
plus describe_triggered_branches — the per-branch fire-detection + describe +
fix loop used by get_validation_error_details.

When `_adequacy_reason` decides the describer's output is too weak (leaks
technical terms, references inadequate functions, or is too deep),
`_llm_explain_branch` calls Claude Haiku to rewrite the description + fix, and
the rejection is recorded to the LLM-fallback observability log
(storage/llm_fallbacks.py) whether or not that rewrite succeeds. Cache layering:
- L1: in-process `_llm_cache` dict, never evicted past _LLM_CACHE_MAX.
- L2: cache.load_llm_explanation, namespaced per org_id, survives restarts.
Both write on Haiku success; both are bypassed when a `/api/feedback` promotes
the explanation to deterministic.
"""

import hashlib
import json
import logging

from .ast import (
    BinOp,
    FieldRef,
    FuncCall,
    Literal,
    UnaryOp,
    extract_fields,
    flatten_and,
    flatten_or,
)
from .describer import _fix_for_condition, describe_formula
from .evaluator import evaluate
from .parser import parse_formula

log = logging.getLogger("quopilot.rules.formula")


_INADEQUATE_FUNCS = {
    'ISCHANGED', 'PRIORVALUE', 'ISNEW',
    'NULLVALUE', 'BLANKVALUE',
    'ABS', 'MAX', 'MIN', 'CEILING', 'FLOOR', 'ROUND', 'SQRT', 'LOG', 'LN',
}
_LEAKED_TERMS = {'PRIORVALUE', 'ISCHANGED', 'NULLVALUE', 'BLANKVALUE', 'CASESAFEID', '__c'}

_llm_cache: dict[str, dict] = {}
_LLM_CACHE_MAX = 512


def _contains_func(node, names):
    """Return True if the AST subtree contains any FuncCall with a name in names."""
    if isinstance(node, FuncCall):
        if node.name in names:
            return True
        return any(_contains_func(a, names) for a in node.args)
    if isinstance(node, BinOp):
        return _contains_func(node.left, names) or _contains_func(node.right, names)
    if isinstance(node, UnaryOp):
        return _contains_func(node.operand, names)
    return False


def _matching_funcs(node, names):
    """Return the set of FuncCall names in the subtree that appear in `names`.

    The set-returning variant of _contains_func — the observability log records
    WHICH construct defeated the describer, not just that one did.
    """
    found = set()
    if isinstance(node, FuncCall):
        if node.name in names:
            found.add(node.name)
        for a in node.args:
            found |= _matching_funcs(a, names)
    elif isinstance(node, BinOp):
        found |= _matching_funcs(node.left, names)
        found |= _matching_funcs(node.right, names)
    elif isinstance(node, UnaryOp):
        found |= _matching_funcs(node.operand, names)
    return found


def _ast_depth(node, _d=0):
    """Return the maximum nesting depth of the AST."""
    if isinstance(node, (Literal, FieldRef)):
        return _d
    if isinstance(node, UnaryOp):
        return _ast_depth(node.operand, _d + 1)
    if isinstance(node, BinOp):
        return max(_ast_depth(node.left, _d + 1), _ast_depth(node.right, _d + 1))
    if isinstance(node, FuncCall):
        if not node.args:
            return _d
        return max(_ast_depth(a, _d + 1) for a in node.args)
    return _d


def _condition_count(node):
    """Count the number of leaf conditions (non-logical nodes) in the AST."""
    if isinstance(node, (Literal, FieldRef)):
        return 1
    if isinstance(node, UnaryOp):
        return _condition_count(node.operand)
    if isinstance(node, BinOp):
        if node.op in ('&&', '||'):
            return _condition_count(node.left) + _condition_count(node.right)
        return 1
    if isinstance(node, FuncCall):
        if node.name in ('AND', 'OR', 'NOT', 'IF'):
            return sum(_condition_count(a) for a in node.args)
        return 1
    return 1


def _adequacy_reason(description, branch_node, fixes):
    """Return (reason, reason_detail, unsupported_functions) for a deterministic
    description. `reason is None` means the description is adequate.

    Same criteria and same order as the old boolean _is_adequate — it just
    reports WHICH one failed (the first) instead of collapsing to False, so
    storage/llm_fallbacks.py can aggregate "why does determinism fall short?"
    across orgs. Reasons: 'unsupported_function' | 'too_deep' | 'leaked_term' |
    'missing_fix'.
    """
    funcs = _matching_funcs(branch_node, _INADEQUATE_FUNCS)
    if funcs:
        return "unsupported_function", {"functions": sorted(funcs)}, sorted(funcs)

    depth = _ast_depth(branch_node)
    if depth > 2:
        return "too_deep", {"depth": depth}, []

    leaked = [term for term in sorted(_LEAKED_TERMS) if term in description]
    if leaked:
        return "leaked_term", {"leaked_terms": leaked}, []

    if not fixes:
        n = _condition_count(branch_node)
        if n > 1:
            return "missing_fix", {"condition_count": n}, []

    return None, {}, []


def _is_adequate(description, branch_node, fixes):
    """Return False if the non-LLM explanation is too weak to show the user.

    Thin wrapper over _adequacy_reason — kept so existing callers and tests
    that only need the boolean don't have to unpack the tuple.
    """
    return _adequacy_reason(description, branch_node, fixes)[0] is None


def _llm_explain_branch(description, branch_node, record, label_map, org_id=None):
    """Call Claude to rewrite an inadequate branch explanation.

    Returns {description, fix, target_field} or None. `target_field` is the
    API name of the single field the user should change to apply the fix —
    needed because the LLM produces one fix sentence per branch (not per
    condition), so the caller has no other way to know which field to wire
    the click handler to. Validated against the branch's actual fields by
    the caller; never trust raw LLM output for control flow.

    Cache layering: in-process _llm_cache (L1) → cache.load_llm_explanation
    (L2: Redis or Mongo, per backend). L1 absorbs same-process repeats; L2
    survives restarts and is shared across workers. Both write on Haiku
    success. Memory backend has no L2 (the L1 dict is sufficient).
    """
    from quopilot import config
    if not config.ANTHROPIC_API_KEY:
        return None

    field_names = sorted(extract_fields(branch_node))
    field_values = {
        (label_map.get(f) or f): record.get(f)
        for f in field_names
    }
    cache_key = hashlib.sha256(
        (description + json.dumps(field_values, sort_keys=True, default=str)).encode()
    ).hexdigest()

    if cache_key in _llm_cache:
        return _llm_cache[cache_key]

    from quopilot.storage import cache as _cache_store
    l2 = _cache_store.load_llm_explanation(cache_key, org_id=org_id)
    if l2 is not None:
        log.debug("LLM explain L2 hit (org=%s, key=%s)", org_id or "global", cache_key[:12])
        _llm_cache[cache_key] = l2
        return l2

    # Show the LLM both the API name (which it must echo back as target_field)
    # and the human label (so it can write a fix that uses the friendly name).
    field_lines = '\n'.join(
        f"  - api_name: {api}, label: {label_map.get(api) or api!r}, "
        f"current value: {json.dumps(record.get(api), default=str)}"
        for api in field_names
    )
    api_name_list = ", ".join(field_names) if field_names else "(none)"

    try:
        from typing import Optional

        import anthropic
        from pydantic import BaseModel

        class _ExplainResult(BaseModel):
            description: str
            fix: str
            # Optional because some branches reference no fields (constant/system
            # conditions); in that case the renderer has nothing to click anyway.
            target_field: Optional[str] = None

        client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
        response = client.messages.parse(
            model="claude-haiku-4-5",
            max_tokens=1024,
            system=(
                "You are a Salesforce validation rule explainer. Convert technical validation "
                "conditions into plain English for non-technical business users. "
                "Populate `description` with one clear sentence explaining why the record failed, "
                "`fix` with one actionable sentence telling the user exactly what to change, "
                "and `target_field` with the API name (one of the api_name values from the field "
                "list provided) of the single field the user should change to apply the fix. "
                "Do not use technical terms like ISCHANGED, PRIORVALUE, NULLVALUE, formula syntax, "
                "or API names ending in __c in `description` or `fix`. Synthesize all conditions "
                "into a single coherent meaning."
            ),
            messages=[{
                "role": "user",
                "content": (
                    f"This validation condition failed:\n\n"
                    f"Technical description: {description}\n\n"
                    f"Field values at time of failure:\n{field_lines}\n\n"
                    f"Valid api_name values for target_field: {api_name_list}\n\n"
                    f"Rewrite as a plain-English explanation and fix for the end user."
                ),
            }],
            output_format=_ExplainResult,
        )
        parsed = response.parsed_output
        if parsed is None:
            log.warning("LLM explain fallback returned no parsed output (stop_reason=%s)",
                        getattr(response, "stop_reason", None))
            return None

        # Validate the LLM's choice against the branch's real fields.
        # Hallucinated or empty target_field → caller's fallback handles it.
        target = parsed.target_field
        if target and target not in field_names:
            log.debug("LLM target_field %r not in branch fields %s — caller will fall back",
                      target, field_names)
            target = None

        result = {
            "description": parsed.description,
            "fix": parsed.fix,
            "target_field": target,
        }
    except Exception as e:
        log.warning("LLM explain fallback failed: %s", e)
        return None

    if len(_llm_cache) >= _LLM_CACHE_MAX:
        _llm_cache.pop(next(iter(_llm_cache)))
    _llm_cache[cache_key] = result

    # Best-effort L2 write — never let a Redis/Mongo blip kill an otherwise
    # successful LLM response. The cost of a missed write is just one extra
    # Haiku call on the next miss across this process.
    try:
        _cache_store.store_llm_explanation(cache_key, result, org_id=org_id)
    except Exception as e:
        log.warning("LLM explain L2 write failed (org=%s): %s", org_id or "global", e)

    return result


def describe_triggered_branches(formula_str, record, is_new=True, label_map=None, org_id=None,
                                *, rule_name=None, object_type=None,
                                salesforce_user_id=None, record_id=None):
    """Find which top-level OR branches triggered and return targeted descriptions + fixes.

    Returns a list of dicts per triggered branch:
      - index: 1-based position of the branch in flatten_or(ast). The stable
        identity contract — admins aggregate "branch X of rule Y" by index,
        never by description. If the rule's formula is edited and branches
        reordered, the index legitimately changes (it's a different branch now).
      - description: plain-English description (LLM-rewritten when deterministic
        is inadequate). NOT a stable identifier — same branch may be described
        differently across runs (LLM nondeterminism). Snapshot only, for display.
      - fixes: list of fix sentences (alternatives — fixing any one resolves the AND-branch)
      - fields: per-field fix targets — list of {api_name, fix} pairing each fix
        sentence with the field whose value should change. Consumed by
        get_validation_error_details to populate field.suggestion. The renderer
        keys clickability off field.suggestion === fix exact-match, so this
        pairing must be the single source of truth (one AST walk, one
        _fix_for_condition call per condition).
      - source: 'deterministic' if describe_formula was sufficient, 'llm' if
        _llm_explain_branch produced (or returned a cached) rewrite. The renderer
        uses this to gate the feedback UI — only LLM-rewritten branches get
        thumbs because deterministic output isn't subject to model drift.

    org_id flows down to _llm_explain_branch so its L2 cache namespaces per
    tenant. Optional — None falls back to the global namespace.

    rule_name / object_type / salesforce_user_id / record_id carry no evaluation
    meaning; they exist purely to attribute rows in the LLM-fallback
    observability log (storage/llm_fallbacks.py). All default to None so the
    offline tools/ harnesses and existing tests can call this unchanged — a
    missing org_id simply means no row is written.
    """
    try:
        ast = parse_formula(formula_str)
    except Exception:
        return []

    results = []
    # Enumerate the OR-branches in AST order so each gets a stable 1-based index.
    # The index is what we record into error_events.branches[].index; descriptions
    # ride along for display but never for grouping.
    for branch_index, branch in enumerate(flatten_or(ast), start=1):
        try:
            triggered = evaluate(branch, record, is_new)
        except Exception:
            continue
        if not triggered:
            continue

        description = describe_formula(branch, label_map)

        # One walk over the conditions yields both the deduped fix list (for
        # branch.fixes) and the per-field mapping (for branch.fields).
        fixes = []
        seen_fixes = set()
        per_field = []
        seen_field_pairs = set()
        for cond in flatten_and(branch):
            fix = _fix_for_condition(cond, record, label_map)
            if not fix:
                continue
            if fix not in seen_fixes:
                seen_fixes.add(fix)
                fixes.append(fix)
            for fname in extract_fields(cond):
                pair = (fname, fix)
                if pair in seen_field_pairs:
                    continue
                seen_field_pairs.add(pair)
                per_field.append({'api_name': fname, 'fix': fix})

        source = 'deterministic'
        reason, reason_detail, unsupported = _adequacy_reason(description, branch, fixes)
        if reason is not None:
            # Snapshot the deterministic text BEFORE the LLM overwrites
            # `description` below — the rejected version is the whole point of
            # the observability row.
            rejected_description = description
            llm = _llm_explain_branch(description, branch, record, label_map, org_id=org_id)

            # Log on "determinism was judged inadequate", NOT on "the LLM
            # succeeded": a branch where determinism failed AND the LLM also
            # failed (no key, API error) is the most important case to see, and
            # it would be invisible under an `if llm:` trigger.
            #
            # Wrapped like the cascade path — observability must never alter or
            # block the branch list we return to the user.
            #
            # Imported lazily, like config / the cache store above: this
            # package is deliberately dependency-light so the offline tools/
            # harnesses can import the engine without pulling in pymongo.
            try:
                from quopilot.storage.llm_fallbacks import record_llm_fallback
                record_llm_fallback(
                    org_id=org_id, rule_name=rule_name,
                    object_type=object_type or record.get('attributes', {}).get('type'),
                    branch_index=branch_index, reason=reason, reason_detail=reason_detail,
                    unsupported_functions=unsupported,
                    rejected_description=rejected_description,
                    branch_node=branch, record=record, label_map=label_map,
                    llm_result=llm, salesforce_user_id=salesforce_user_id,
                    record_id=record_id, is_new=is_new,
                )
            except Exception as e:
                log.warning("record_llm_fallback failed: %s", e)

            if llm:
                log.info("LLM fallback used for branch: %s", description[:60])
                description = llm['description']
                fixes = [llm['fix']]
                source = 'llm'
                # The LLM produces ONE fix sentence per branch. Pair it with the
                # single API name the LLM picked (validated against the branch's
                # actual fields) so the renderer can wire it to a clickable target.
                # Falls back to the first referenced field if the LLM's choice is
                # invalid or absent — better some target than none.
                branch_fields = list(extract_fields(branch))
                target = llm.get('target_field')
                if target not in branch_fields:
                    target = branch_fields[0] if branch_fields else None
                per_field = (
                    [{'api_name': target, 'fix': llm['fix']}] if target else []
                )

        results.append({
            'index': branch_index,
            'description': description,
            'fixes': fixes,
            'fields': per_field,
            'source': source,
        })

    return results
