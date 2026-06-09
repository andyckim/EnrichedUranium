"""Heuristic record generator (Phase 2).

For each rule, walk its OR-branches; for each branch, derive a field assignment
that satisfies all of the branch's AND-conditions. The result is a record
(after-state, plus a before-state for change-detection branches) intended to
trigger that branch.

The generator's job is COVERAGE, not correctness — it exercises a branch; the
SF oracle is always the truth. Conditions the heuristic can't solve (nested
functions, multi-field comparisons, math) yield an "ungenerable" marker with a
reason; those branches are the residue handed to the LLM in Phase 3.

Derivation starts from the clean baseline (all branches false), so applying only
a branch's fields triggers (close to) just that branch.
"""

from dataclasses import dataclass, field

from quopilot.rules.formula import (
    BinOp,
    FieldRef,
    FuncCall,
    Literal,
    UnaryOp,
    flatten_and,
    flatten_or,
    parse_formula,
)

from .config import CLEAN_BASELINE


@dataclass
class GeneratedCase:
    rule_name: str
    branch_index: int
    after: dict = field(default_factory=dict)     # current-state field changes
    before: dict = field(default_factory=dict)    # prior-state (change detection)
    ungenerable: str = None                       # reason, or None if derived


def generate_for_rule(rule):
    """Return a list of GeneratedCase, one per OR-branch of the rule."""
    try:
        ast = parse_formula(rule["formula"])
    except Exception as e:
        return [GeneratedCase(rule["name"], 0, ungenerable=f"parse: {e}")]

    cases = []
    for idx, branch in enumerate(flatten_or(ast), start=1):
        after, before, reason = _derive_branch(branch)
        cases.append(GeneratedCase(
            rule_name=rule["name"], branch_index=idx,
            after=after, before=before, ungenerable=reason,
        ))
    return cases


def _derive_branch(branch):
    """Derive (after, before, reason) for one branch (an AND of conditions).
    reason is None when every condition was satisfiable, else the first
    unsupported condition's description."""
    after, before = {}, {}
    changed = set()          # fields ISCHANGED requires to differ before↔after
    for cond in flatten_and(branch):
        if not _derive_condition(cond, after, before, changed):
            return after, before, f"unsupported condition: {_describe(cond)}"

    # Reconcile ISCHANGED: each changed field must have after != before. The
    # prior is the PRIORVALUE anchor if present, else the clean baseline value
    # (the oracle resets to baseline, so that's the real persisted prior).
    for f in changed:
        prior = before.get(f, CLEAN_BASELINE.get(f))
        cur = after.get(f)
        if cur is None or _eq(cur, prior):
            after[f] = _flip(prior)
    return after, before, None


def _derive_condition(cond, after, before, changed):
    """Mutate after/before/changed to satisfy one condition. Return True if the
    shape is supported, False otherwise."""
    # FieldRef <op> Literal  (and the symmetric Literal <op> FieldRef)
    if isinstance(cond, BinOp):
        f, lit = _field_and_literal(cond)
        if f is not None:
            op = cond.op
            if op in ('=', '=='):
                after[f] = lit
                return True
            if op in ('!=', '<>'):
                after[f] = _different(lit)
                return True
            if op in ('<', '>', '<=', '>=') and isinstance(lit, (int, float)):
                after[f] = {'>': lit + 1, '<': lit - 1, '>=': lit, '<=': lit}[op]
                return True
        # PRIORVALUE(f) <op> Literal  → constrain the before-state
        pf, plit = _priorvalue_and_literal(cond)
        if pf is not None and cond.op in ('=', '=='):
            before[pf] = plit
            return True
        return False

    if isinstance(cond, FuncCall):
        n = cond.name
        a0 = cond.args[0] if cond.args else None
        if n in ('ISBLANK', 'ISNULL') and isinstance(a0, FieldRef):
            after[a0.name] = None
            return True
        if n == 'ISPICKVAL' and isinstance(a0, FieldRef) and isinstance(cond.args[1], Literal):
            after[a0.name] = cond.args[1].value
            return True
        if n == 'BEGINS' and isinstance(a0, FieldRef) and isinstance(cond.args[1], Literal):
            after[a0.name] = str(cond.args[1].value) + "X"
            return True
        if n == 'CONTAINS' and isinstance(a0, FieldRef) and isinstance(cond.args[1], Literal):
            after[a0.name] = "z" + str(cond.args[1].value) + "z"
            return True
        if n == 'ISCHANGED' and isinstance(a0, FieldRef):
            changed.add(a0.name)
            return True
        if n == 'ISNEW':
            # Branch needs a brand-new record; replay always uses an existing
            # one, so we can't satisfy ISNEW()==true.
            return False
        return False

    if isinstance(cond, UnaryOp) and cond.op == '!':
        inner = cond.operand
        if isinstance(inner, FuncCall):
            n = inner.name
            a0 = inner.args[0] if inner.args else None
            if n in ('ISBLANK', 'ISNULL') and isinstance(a0, FieldRef):
                after[a0.name] = "x"          # non-blank
                return True
            if n == 'ISNEW':
                return True                    # existing record — replay is existing
            if n == 'ISPICKVAL' and isinstance(a0, FieldRef) and isinstance(inner.args[1], Literal):
                after[a0.name] = _different(inner.args[1].value)
                return True
        return False

    return False


# ── helpers ──

def _field_and_literal(binop):
    """If a BinOp directly compares a FieldRef to a Literal, return (api, value).
    Handles either operand order. Otherwise (None, None)."""
    l, r = binop.left, binop.right
    if isinstance(l, FieldRef) and isinstance(r, Literal):
        return l.name, r.value
    if isinstance(r, FieldRef) and isinstance(l, Literal):
        return r.name, l.value
    return None, None


def _priorvalue_and_literal(binop):
    """If a BinOp compares PRIORVALUE(field) to a Literal, return (api, value)."""
    for a, b in ((binop.left, binop.right), (binop.right, binop.left)):
        if (isinstance(a, FuncCall) and a.name == 'PRIORVALUE'
                and a.args and isinstance(a.args[0], FieldRef)
                and isinstance(b, Literal)):
            return a.args[0].name, b.value
    return None, None


def _different(lit):
    if isinstance(lit, bool):
        return not lit
    if isinstance(lit, (int, float)):
        return lit + 1
    if lit is None or lit == '':
        return "X"
    return str(lit) + "_DIFF"


def _flip(v):
    if isinstance(v, bool):
        return not v
    if v is None:
        return "X"          # was blank → set a value so ISCHANGED is true
    return _different(v)


def _eq(a, b):
    return a == b


def _describe(node):
    if isinstance(node, FuncCall):
        return f"{node.name}(...)"
    if isinstance(node, BinOp):
        return f"<expr> {node.op} <expr>"
    if isinstance(node, UnaryOp):
        return f"{node.op}(...)"
    return type(node).__name__
