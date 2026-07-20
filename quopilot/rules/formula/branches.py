"""Top-level "evaluate every rule and shape it for the renderer" functions.

`get_validation_error_details` is the main public entry point — it builds the
structured per-error dicts the Flask response returns. `explain_validation_errors`
turns that same data into a human-readable text dump (used by the CLI / logs).
`get_at_risk_details` is the health-check counterpart: rules that aren't firing
yet but are one condition away.
"""

from .ast import BinOp, FieldRef, FuncCall, UnaryOp, flatten_and, flatten_or
from .describer import describe_formula
from .evaluator import evaluate
from .llm import describe_triggered_branches
from .parser import parse_formula


def explain_validation_errors(errors, object_type=None, rule_count=0):
    """Format pre-computed validation error details as a human-readable string.

    Args:
        errors: Output of get_validation_error_details().
        object_type: Salesforce object type name (used in 'no errors' messaging).
        rule_count: Total number of rules evaluated (used in 'all passed' messaging).

    Returns:
        A string describing each validation error and how to fix it.
    """
    if not errors:
        if object_type and not rule_count:
            return f"No active validation rules found for {object_type}."
        count_str = f"All {rule_count} active rule(s) passed." if rule_count else "All rules passed."
        return f"No validation errors. {count_str}"

    parts = []
    for error in errors:
        lines = [f"VALIDATION ERROR: {error['rule']}"]
        branches = error.get('triggered_branches') or []
        if branches:
            label = "reason" if len(branches) == 1 else "reasons"
            lines.append(f"  Why it failed ({len(branches)} {label}):")
            for i, branch in enumerate(branches, 1):
                lines.append(f"    {i}. {branch['description']}")
                if branch['fixes']:
                    if len(branch['fixes']) == 1:
                        lines.append(f"       Fix: {branch['fixes'][0]}")
                    else:
                        lines.append("       Fix (change any one):")
                        for fix in branch['fixes']:
                            lines.append(f"         - {fix}")
        else:
            lines.append(f"  {error['message']}")
        parts.append('\n'.join(lines))

    return '\n\n'.join(parts)


def get_validation_error_details(record, rules, is_new=True, label_map=None, org_id=None,
                                 *, salesforce_user_id=None, record_id=None):
    """Return structured validation error data for UI rendering.

    Returns:
        List of dicts, each with 'rule', 'error_message', 'message',
        'triggered_branches', and 'fields' (per-field dicts with 'api_name',
        'value', 'suggestion'). field.suggestion is paired with branches[i].fixes[j]
        via exact-string match; the renderer keys clickability off that pairing.

    org_id is forwarded into describe_triggered_branches so the LLM L2 cache
    is namespaced per tenant.

    salesforce_user_id / record_id are attribution-only — they ride down into
    describe_triggered_branches for the LLM-fallback observability log and have
    no effect on evaluation. Both default to None so offline callers (tools/,
    cascades.py) are unaffected.
    """
    object_type = record.get('attributes', {}).get('type')
    if not object_type:
        return []
    results = []

    for rule in rules:
        # describe_triggered_branches handles parsing + per-branch evaluation +
        # per-condition fix computation in one pass. An empty result means no
        # branch fired — equivalent to the old `evaluate(ast)` short-circuit
        # gate, but without the duplicated parse + AST walk.
        branches = describe_triggered_branches(
            rule['formula'], record, is_new, label_map, org_id=org_id,
            rule_name=rule['name'], object_type=object_type,
            salesforce_user_id=salesforce_user_id, record_id=record_id,
        )
        if not branches:
            continue

        # Build the per-field error.fields list directly from branch.fields.
        # Same pairing the renderer relies on (field.suggestion === branch.fixes[j]),
        # without re-walking the AST or re-calling _fix_for_condition.
        seen = set()
        fields = []
        for branch in branches:
            for entry in branch.get('fields', []):
                api_name = entry['api_name']
                if api_name in seen:
                    continue
                seen.add(api_name)
                fields.append({
                    'api_name': api_name,
                    'value': record.get(api_name),
                    'suggestion': entry['fix'],
                })

        message = '\n'.join(b['description'] for b in branches)

        results.append({
            'rule': rule['name'],
            'error_message': rule.get('error_message', ''),
            'message': message,
            'triggered_branches': branches,
            'fields': fields,
        })

    return results


def _extract_field_ref(node):
    """Return the first FieldRef api_name found anywhere in an AST node, or None."""
    if isinstance(node, FieldRef):
        return node.name
    if isinstance(node, BinOp):
        return _extract_field_ref(node.left) or _extract_field_ref(node.right)
    if isinstance(node, UnaryOp):
        return _extract_field_ref(node.operand)
    if isinstance(node, FuncCall):
        for arg in node.args:
            result = _extract_field_ref(arg)
            if result:
                return result
    return None


def get_at_risk_details(record, rules, is_new=True, label_map=None):
    """Return rules that are one field change away from firing.

    For each rule that does not currently fire, inspects every OR branch.
    If all AND conditions in a branch are satisfied except exactly one,
    that branch is 'at risk'. Returns a list of at-risk rule dicts with
    the unsatisfied condition described and the fix suggestion.
    """
    results = []
    for rule in rules:
        try:
            ast = parse_formula(rule['formula'])
            if evaluate(ast, record, is_new):
                continue
        except Exception:
            continue

        at_risk_branches = []
        for branch_node in flatten_or(ast):
            try:
                if evaluate(branch_node, record, is_new):
                    continue
            except Exception:
                continue

            conditions = list(flatten_and(branch_node))
            unsatisfied = []
            for cond in conditions:
                try:
                    if not evaluate(cond, record, is_new):
                        unsatisfied.append(cond)
                except Exception:
                    unsatisfied.append(cond)

            if len(unsatisfied) == 1:
                cond = unsatisfied[0]
                description = describe_formula(cond, label_map)
                at_risk_branches.append({
                    'description': description,
                })

        if at_risk_branches:
            results.append({
                'rule': rule['name'],
                'error_message': rule.get('error_message', ''),
                'at_risk_branches': at_risk_branches,
            })

    return results
