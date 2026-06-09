"""Catalogue of known SF/quopilot bug classes, as deterministic AST matchers.

Each pattern scans a rule's branch ASTs for a signature we've already diagnosed
this engagement. A match returns a BugClass with the root cause, actionability,
and the fix that addresses it — no LLM needed. Only disagreements that match
NOTHING here fall through to the Sonnet diagnosis.

Keep this in sync with the fixes in quopilot/rules/formula.py: when a new class
of disagreement is diagnosed and fixed, add its signature here so future
occurrences triage for free.
"""

from dataclasses import dataclass

from quopilot.rules.formula import (
    BinOp,
    FieldRef,
    FuncCall,
    Literal,
    UnaryOp,
    flatten_or,
    parse_formula,
)

# Describe `type` values SF evaluates as text (mirrors formula._TEXT_TYPES).
_TEXT_TYPES = frozenset({
    "string", "textarea", "picklist", "multipicklist",
    "email", "phone", "url", "id", "reference", "encryptedstring", "combobox",
})


@dataclass
class BugClass:
    name: str            # short class id
    root_cause: str      # one-line explanation
    actionability: str   # 'fixed' | 'fix' | 'oracle_artifact'
    fix: str             # what addresses it
    branch_index: int    # 1-based branch the signature was found in


def _walk(node):
    """Yield every AST node in a subtree."""
    yield node
    if isinstance(node, UnaryOp):
        yield from _walk(node.operand)
    elif isinstance(node, BinOp):
        yield from _walk(node.left)
        yield from _walk(node.right)
    elif isinstance(node, FuncCall):
        for a in node.args:
            yield from _walk(a)


def _field_type(api, field_types):
    return (field_types or {}).get(api)


def match(rule_formula, field_types):
    """Return a list of BugClass matches across the rule's branches, most
    specific first. field_types maps api_name -> Describe type (for the
    text-vs-numeric distinction the classes hinge on)."""
    try:
        branches = list(flatten_or(parse_formula(rule_formula)))
    except Exception:
        return []

    found = []
    for idx, branch in enumerate(branches, 1):
        for node in _walk(branch):
            bc = _classify_node(node, field_types, idx)
            if bc:
                found.append(bc)
    # De-dup by class name, keep earliest branch.
    seen = {}
    for bc in found:
        if bc.name not in seen:
            seen[bc.name] = bc
    return list(seen.values())


def _classify_node(node, field_types, idx):
    # Parser escape: a string literal that still carries backslash-escapes means
    # an old build mis-tokenized it. (Post-fix, literals are clean.)
    if isinstance(node, Literal) and isinstance(node.value, str) and '\\"' in node.value:
        return BugClass(
            "parser_escape",
            'String literal not unescaped (\\" survived tokenization).',
            "fixed",
            "tokenizer _unescape_string resolves \\\" \\' \\\\ .",
            idx,
        )

    if isinstance(node, FuncCall):
        a0 = node.args[0] if node.args else None
        # NULLVALUE on a text field — SF treats text as never-null (no substitute).
        if node.name == 'NULLVALUE' and isinstance(a0, FieldRef) \
                and _field_type(a0.name, field_types) in _TEXT_TYPES:
            return BugClass(
                "nullvalue_text",
                "NULLVALUE on a text field substitutes in quopilot but is a no-op in SF.",
                "fixed",
                "type-aware NULLVALUE (skip substitution for text via _field_types).",
                idx,
            )
        # ISNULL on a text field — always false in SF.
        if node.name == 'ISNULL' and isinstance(a0, FieldRef) \
                and _field_type(a0.name, field_types) in _TEXT_TYPES:
            return BugClass(
                "isnull_text",
                "ISNULL on a text field returns True in quopilot but is always False in SF.",
                "fixed",
                "type-aware ISNULL (False for text fields).",
                idx,
            )
        # RPAD/LPAD/REVERSE — empty/blank text should propagate blank.
        if node.name in ('RPAD', 'LPAD', 'REVERSE') and isinstance(a0, FieldRef):
            return BugClass(
                "null_propagation",
                "RPAD/LPAD/REVERSE on blank text should yield blank; quopilot padded.",
                "fixed",
                "propagate None/'' through pad/reverse functions.",
                idx,
            )
        # TEXT() of a number — SF drops the leading zero for |x|<1.
        if node.name == 'TEXT' and isinstance(a0, FieldRef) \
                and _field_type(a0.name, field_types) not in _TEXT_TYPES \
                and _field_type(a0.name, field_types) is not None:
            return BugClass(
                "text_formatting",
                "TEXT() of a sub-1 number keeps the leading zero in quopilot; SF drops it.",
                "fixed",
                "strip leading zero in TEXT() for -1<x<1.",
                idx,
            )
        # LEFT/RIGHT/MID returning leading/trailing spaces — SF formula FIELDS
        # trim text output, but validation rules don't. Oracle artifact.
        if node.name in ('LEFT', 'RIGHT', 'MID') and isinstance(a0, FieldRef):
            return BugClass(
                "oracle_trimming",
                "LEFT/RIGHT/MID whitespace: SF formula-field output trimming, not a rule behavior.",
                "oracle_artifact",
                "no quopilot change — skip (assert with @unittest.skip).",
                idx,
            )

    # Numeric arithmetic/comparison with a nullable operand → blank propagation.
    if isinstance(node, BinOp) and node.op in ('+', '-', '*', '/', '^', '<', '>', '<=', '>='):
        for side in (node.left, node.right):
            if isinstance(side, FieldRef) and _field_type(side.name, field_types) in (
                    'double', 'int', 'currency', 'percent'):
                return BugClass(
                    "null_arithmetic",
                    "Arithmetic/comparison treats a blank number as 0 in quopilot; SF propagates blank.",
                    "fixed",
                    "propagate None through numeric operators (use _try_to_num, not _to_num).",
                    idx,
                )
    return None
