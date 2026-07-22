"""C1 — fix verification: does the suggested fix actually make the rule stop firing?

The highest-value check in the system, and the reason this eval is deterministic
at all. A free-text fix sentence is turned into a concrete field edit, the edit
is applied to a COPY of the record, and the branch is re-evaluated.

Three tiers, in order (report §3.1):

  **Tier A — deterministic grammar.** `describer._fix_for_condition` emits a
  closed set of sentence shapes, and `_llm_explain_branch` feeds that
  deterministic text into the prompt as `Technical description:`, so LLM fixes
  frequently echo those shapes. Anchored regexes cover the whole grammar.

  **Tier B — structured extraction.** Deliberately NOT built here. It needs an
  Anthropic call, which would break the "--checks-only makes zero network calls"
  property that lets this run in CI. The seam is `parse_fix`: a Tier B extractor
  slots in behind it and returns the same FixEdit with confidence='extracted'.

  **Tier C — unparseable.** Its OWN verdict bucket. Never a silent pass and
  never a fail of D1 — exactly the discipline tools/sweep applies to GAP and
  SF_ERROR, which is what stops a harness from manufacturing false bugs. A
  rising `fix_unparseable_rate` is itself the tracked signal.

**Honesty about what a pass proves.** The engine that decided the rule fired is
the same engine that decides the fix resolves it. That is self-consistency, not
Salesforce ground truth. A FAILED verification is unambiguously bad; a passed
one is "consistent with our model of Salesforce". Cross-checking a sample of
verified fixes through tools/replay (a real dev-org save as oracle) is the
mitigation, and it is manual and out of band, not part of this gate.

**Read-only on the AST.** parse_formula is lru_cache-memoized and its AST is
shared process-wide. Nothing here touches a node; the edit lands on a
copy.deepcopy of the record. `_prior` is deliberately left alone — a fix is an
edit to the current record, and PRIORVALUE should keep reflecting the persisted
state. That is precisely what makes an ISCHANGED-driven branch hard to fix, and
measuring that honestly is the point.
"""

import copy
import re
from dataclasses import dataclass

from quopilot.rules.formula import (
    _TEXT_TYPES,
    _humanize_field,
    _try_to_num,
    evaluate,
    get_at_risk_details,
    parse_formula,
)

from .. import engine


class Verdict:
    VERIFIED = "fix_verified"
    PARTIAL = "fix_partial"            # branch resolved, a sibling OR-branch still fires
    INEFFECTIVE = "fix_ineffective"    # branch still fires after the edit
    UNPARSEABLE = "fix_unparseable"    # Tier C — its own bucket, never a pass or a fail
    ERROR = "fix_error"                # the harness itself blew up on this case
    NA = "fix_na"                      # no LLM output to score (llm_status != 'ok')


@dataclass(frozen=True)
class FixEdit:
    field_api: str
    op: str
    value: object = None
    confidence: str = "grammar"        # grammar | extracted


class _Unsolvable(Exception):
    """A parsed edit could not be turned into a concrete value."""


# Sentinels. Any value that differs from the current one satisfies "change it to
# something else"; the specific content is unknowable from the sentence.
_OTHER = "__QP_EVAL_OTHER__"
_FILLED = "__QP_EVAL_FILLED__"

_CURRENTLY_RE = re.compile(r"\s*\(currently[^)]*\)")
_ARTICLE_RE = re.compile(r"^(?:the|a|an)\s+", re.IGNORECASE)

# The full _fix_for_condition grammar. Order matters only where one pattern's
# prefix is another's: "to less than X" is tried before "to X or less".
_PATTERNS = [
    ("not_begins",     r"change\s+(?P<f>.+?)\s+so it does not start with\s+(?P<v>.+)"),
    ("not_equal",      r"change\s+(?P<f>.+?)\s+to\s+(?:a|any|some)?\s*value other than\s+(?P<v>.+)"),
    ("not_equal",      r"change\s+(?P<f>.+?)\s+to\s+something other than\s+(?P<v>.+)"),
    ("set",            r"set\s+(?P<f>.+?)\s+to\s+(?P<v>.+)"),
    ("fill",           r"fill in\s+(?P<f>.+)"),
    ("clear",          r"clear\s+(?P<f>.+)"),
    ("uncheck",        r"uncheck\s+(?P<f>.+)"),
    ("check",          r"check\s+(?P<f>.+)"),
    ("decrease_below", r"decrease\s+(?P<f>.+?)\s+to less than\s+(?P<v>.+)"),
    ("decrease_to",    r"decrease\s+(?P<f>.+?)\s+to\s+(?P<v>.+?)\s+or less"),
    ("increase_to",    r"increase\s+(?P<f>.+?)\s+to at least\s+(?P<v>.+)"),
    ("increase_above", r"increase\s+(?P<f>.+?)\s+above\s+(?P<v>.+)"),
    ("remove_substr",  r"remove\s+(?P<v>.+?)\s+from\s+(?P<f>.+)"),
    ("make_number",    r"ensure\s+(?P<f>.+?)\s+contains only a number"),
]
_COMPILED = [(op, re.compile(rf"^{pat}$", re.IGNORECASE)) for op, pat in _PATTERNS]

# Ops that name no value; the solver derives one from the condition.
_DIRECTION_ONLY = {"fill", "clear", "check", "uncheck", "make_number"}


# ── Tier A ──

def parse_fix(fix_text, ctx):
    """Parse a free-text fix into a FixEdit. Returns None for Tier C."""
    sentence = _CURRENTLY_RE.sub("", str(fix_text or "").strip()).strip().rstrip(".!")
    if not sentence:
        return None
    for op, rx in _COMPILED:
        m = rx.match(sentence)
        if not m:
            continue
        api = _resolve_field(m.groupdict().get("f"), ctx)
        if api is None:
            continue    # a shape we know, on a field this branch never mentions
        raw = m.groupdict().get("v")
        return FixEdit(field_api=api, op=op,
                       value=None if op in _DIRECTION_ONLY else _parse_value(raw))
    return None


def _resolve_field(text, ctx):
    """Map a rendered field name back to an API name within the branch's fields."""
    if not text:
        return None
    cleaned = _ARTICLE_RE.sub("", str(text).strip().strip("\"'“”")).strip()
    cleaned = re.sub(r"\s+field$", "", cleaned, flags=re.IGNORECASE).strip()
    if not cleaned:
        return None

    candidates = {}
    for api in ctx.branch_fields:
        for name in (api, ctx.label_map.get(api), _humanize_field(api, ctx.label_map)):
            if name:
                candidates.setdefault(name.strip().lower(), api)

    exact = candidates.get(cleaned.lower())
    if exact:
        return exact

    # Tolerate a little decoration ("the Discount (%) percentage"). Ambiguity is
    # a parse failure, not a guess — Tier C is cheaper than a wrong verdict.
    lowered = cleaned.lower()
    hits = {api for name, api in candidates.items() if name and name in lowered}
    return next(iter(hits)) if len(hits) == 1 else None


def _parse_value(raw):
    """Parse the rendered right-hand side of a fix sentence back to a value."""
    if raw is None:
        return None
    s = str(raw).strip().rstrip(".!").strip()
    if len(s) >= 2 and s[0] in "\"'“" and s[-1] in "\"'”":
        return s[1:-1]
    low = s.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("blank", "empty", "nothing", "null"):
        return None
    n = _try_to_num(s)
    return n if n is not None else s


# ── Step 2: solve direction-only and comparison ops into a concrete value ──

def _epsilon(n):
    """A step big enough to cross a strict comparison at any magnitude."""
    return max(abs(float(n)) * 0.1, 1e-6)


def _solve(edit, ctx):
    """Return the concrete value to write for this edit."""
    api = edit.field_api
    current = ctx.record.get(api)
    ftype = str((ctx.case.field_types or {}).get(api) or "").lower()
    op = edit.op

    if op == "clear":
        return None
    if op == "check":
        return True
    if op == "uncheck":
        return False
    if op == "fill":
        if ftype in ("boolean", "checkbox"):
            return True
        if ftype and ftype not in _TEXT_TYPES:
            return _unscale(1, ftype)
        return _FILLED if (ftype in _TEXT_TYPES or isinstance(current, str) or current is None) else 1
    if op == "make_number":
        return "0"

    if op == "remove_substr":
        if not isinstance(current, str) or not isinstance(edit.value, str):
            raise _Unsolvable("remove needs a text field and a text value")
        return current.replace(edit.value, "")
    if op == "not_begins":
        if isinstance(current, str) and isinstance(edit.value, str) \
                and current.startswith(edit.value):
            return current[len(edit.value):]
        return _OTHER

    if op == "set":
        return _unscale(edit.value, ftype)

    if op == "not_equal":
        if isinstance(current, bool) or isinstance(edit.value, bool):
            return not bool(edit.value if edit.value is not None else current)
        n = _try_to_num(edit.value)
        if n is not None:
            return _unscale(float(n) + _epsilon(n) + 1, ftype)
        return _OTHER

    n = _try_to_num(edit.value)
    if n is None:
        raise _Unsolvable(f"{op} needs a numeric target, got {edit.value!r}")
    n = float(n)
    if op == "decrease_to":
        return _unscale(n, ftype)
    if op == "decrease_below":
        return _unscale(n - _epsilon(n), ftype)
    if op == "increase_to":
        return _unscale(n, ftype)
    if op == "increase_above":
        return _unscale(n + _epsilon(n), ftype)
    raise _Unsolvable(f"unknown op {op!r}")


def _unscale(value, ftype):
    """Undo the evaluator's percent scaling so the written value reads as intended.

    evaluator.evaluate divides a Percent-typed field by 100 at read time (a 55%
    field is 0.55 in formula context). The fix sentence renders the formula's
    literal, which is already in that decimal space, so writing it verbatim
    would land 100x low and the re-evaluation would report a false
    fix_ineffective.
    """
    if ftype != "percent":
        return value
    n = _try_to_num(value)
    return value if n is None else float(n) * 100


# ── Step 3 + 4: apply to a deep copy, re-evaluate ──

def _sibling_rules(ctx):
    return [{"name": f"sibling_{i}", "formula": f, "error_message": ""}
            for i, f in enumerate(getattr(ctx.case, "sibling_formulas", None) or [])]


def _newly_firing(ctx, record_after):
    """Sibling rules that were quiet before the edit and fire after it."""
    newly = []
    for rule in _sibling_rules(ctx):
        try:
            ast = parse_formula(rule["formula"])
            before = evaluate(ast, ctx.record, ctx.is_new)
            after = evaluate(ast, record_after, ctx.is_new)
        except Exception:
            continue
        if not before and after:
            newly.append(rule["name"])
    return newly


def _newly_at_risk(ctx, record_after):
    """Rules the edit moves to one-condition-away that weren't before."""
    rules = _sibling_rules(ctx) + [
        {"name": ctx.case.rule_name, "formula": ctx.case.formula, "error_message": ""}]
    try:
        before = {r["rule"] for r in get_at_risk_details(
            ctx.record, rules, ctx.is_new, ctx.label_map)}
        after = {r["rule"] for r in get_at_risk_details(
            record_after, rules, ctx.is_new, ctx.label_map)}
    except Exception:
        return []
    return sorted(after - before)


def check(ctx, fix_text):
    """Verify one fix sentence. Returns the C1 verdict block."""
    result = {
        "verdict": Verdict.UNPARSEABLE,
        "edit": None,
        "applied_value": None,
        "collateral": [],
        "at_risk": [],
        "detail": "",
    }

    edit = parse_fix(fix_text, ctx)
    if edit is None:
        result["detail"] = "no Tier A grammar match"
        return result
    result["edit"] = {"field_api": edit.field_api, "op": edit.op,
                      "value": edit.value, "confidence": edit.confidence}

    try:
        value = _solve(edit, ctx)
    except _Unsolvable as e:
        result["detail"] = str(e)
        return result

    result["applied_value"] = value
    try:
        # The ONE mutation this module makes, and it lands on a copy. _prior is
        # copied along untouched on purpose.
        record_after = copy.deepcopy(ctx.record)
        record_after[edit.field_api] = value

        branch_after = engine.branch_fires(ctx, record_after)
        rule_after = engine.rule_fires(ctx, record_after)
    except Exception as e:
        result["verdict"] = Verdict.ERROR
        result["detail"] = f"re-evaluation raised: {e}"
        return result

    if branch_after:
        result["verdict"] = Verdict.INEFFECTIVE
        result["detail"] = f"branch still fires (evaluated to {branch_after!r})"
        return result

    result["collateral"] = _newly_firing(ctx, record_after)
    result["at_risk"] = _newly_at_risk(ctx, record_after)
    result["verdict"] = Verdict.PARTIAL if rule_after else Verdict.VERIFIED
    if rule_after:
        result["detail"] = "branch resolved but another OR-branch of the rule still fires"
    return result


# ── Grammar-coverage self-check (drives the golden CI gate) ──

def deterministic_fix_op(ctx):
    """Parse `_fix_for_condition`'s own output for this branch's first fixable
    condition, and report the op Tier A extracted.

    This is the coupling that makes the golden gate mean something: the grammar
    here is derived from that function's sentence shapes, so a change to either
    side that breaks the pairing shows up as a changed op (or None) rather than
    quietly degrading the whole eval into Tier C. Returns None when no condition
    yields a fix at all.
    """
    from quopilot.rules.formula import _fix_for_condition
    for cond in ctx.conditions():
        sentence = _fix_for_condition(cond, ctx.record, ctx.label_map)
        if not sentence:
            continue
        edit = parse_fix(sentence, ctx)
        return edit.op if edit else None
    return None
