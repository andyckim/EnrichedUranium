"""Rebuild the evaluation context a case was captured from.

Every check needs the same three things: the branch AST, a record the evaluator
will read the way production read it, and the branch's field vocabulary. This
module builds them once per case and hands out an immutable EvalContext.

Two invariants live here:

1. **Read-only on the AST.** `parse_formula` is lru_cache-memoized and the AST
   it returns is shared process-wide (see CLAUDE.md and tests/test_parse_cache).
   Nothing in tools/eval assigns to a node or mutates an arg list; fixes are
   applied to a deepcopy of the RECORD instead (see checks/fix_verify.py).
2. **The record is rebuilt the way _prepare_evaluation_context builds it** —
   underscore-prefixed request-scope metadata restored from the case's capsule,
   `attributes.type` restored from object_type. Without `_field_types` the
   type-aware NULLVALUE / ISNULL and percent-scaling paths silently degrade and
   the replay would not reproduce the original fire.

`reproduces()` is the self-check on the dataset itself: a case whose branch does
not fire against its own rebuilt record means the capsule is wrong, not that the
LLM was.
"""

from dataclasses import dataclass

from quopilot.rules.formula import (
    describe_formula,
    evaluate,
    extract_fields,
    flatten_and,
    flatten_or,
    parse_formula,
)


class EngineError(Exception):
    """A case could not be rebuilt (unparseable formula, branch out of range)."""


@dataclass(frozen=True)
class EvalContext:
    case: object
    rule_ast: object
    branch_node: object
    record: dict
    is_new: bool
    label_map: dict
    branch_fields: frozenset

    def conditions(self):
        """The branch's AND-conditions, in AST order."""
        return flatten_and(self.branch_node)

    def deterministic_description(self):
        return describe_formula(self.branch_node, self.label_map)


def build_record(case):
    """Reconstruct the evaluation record dict, metadata included."""
    record = dict(case.record)
    record["attributes"] = {"type": case.object_type} if case.object_type else {}
    if case.prior:
        record["_prior"] = dict(case.prior)
    if case.field_types:
        record["_field_types"] = dict(case.field_types)
    return record


def build_context(case):
    """Rebuild a case into an EvalContext. Raises EngineError if it can't."""
    try:
        rule_ast = parse_formula(case.formula)
    except Exception as e:
        raise EngineError(f"{case.case_id}: unparseable formula: {e}") from e

    branches = flatten_or(rule_ast)
    if not 1 <= case.branch_index <= len(branches):
        raise EngineError(
            f"{case.case_id}: branch_index {case.branch_index} out of range "
            f"(formula has {len(branches)} branches)")
    branch_node = branches[case.branch_index - 1]

    return EvalContext(
        case=case,
        rule_ast=rule_ast,
        branch_node=branch_node,
        record=build_record(case),
        is_new=bool(case.is_new),
        label_map=dict(case.label_map or {}),
        branch_fields=frozenset(extract_fields(branch_node)),
    )


def branch_fires(ctx, record=None):
    """Evaluate the branch. Returns the raw 3VL result (True / False / None)."""
    return evaluate(ctx.branch_node, ctx.record if record is None else record, ctx.is_new)


def rule_fires(ctx, record=None):
    """Evaluate the WHOLE rule — a sibling OR-branch may still hold."""
    return evaluate(ctx.rule_ast, ctx.record if record is None else record, ctx.is_new)


def reproduces(case):
    """Does this case still reproduce the fire it was captured from?

    Returns (bool, reason). False means the CAPSULE is wrong — a missing prior,
    a missing field type, a rule that changed shape — and the case must not be
    scored, because every downstream verdict would be measuring the dataset
    rather than the model.
    """
    try:
        ctx = build_context(case)
    except EngineError as e:
        return False, str(e)
    try:
        fired = branch_fires(ctx)
    except Exception as e:
        return False, f"evaluation raised: {e}"
    if fired is True:
        return True, ""
    return False, f"branch did not fire (evaluated to {fired!r})"


def vocabulary(ctx):
    """Every name the branch's fields can legitimately be called in the text."""
    names = set()
    for api in ctx.branch_fields:
        names.add(api)
        label = ctx.label_map.get(api)
        if label:
            names.add(label)
    return names
