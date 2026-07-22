"""C4 — is the output shaped like a why plus an actionable fix?

The renderer paragraph-renders both strings, so markdown and newlines are
defects rather than styling. The length ceilings are the overlay's practical
limit, not a style preference: a 400-character "fix" does not fit next to the
field it is about.

`target_field` is checked only in generate mode; score-logged never observes it
at all, so the caller passes target_field=None there and the result says `n/a`.

Even in generate mode the check is limited to "did the LLM end up with a usable
target?": `_llm_explain_branch` nulls an out-of-branch choice before returning,
so a hallucinated target arrives here as None and is indistinguishable from one
the LLM never supplied. Both report `missing`, and there is deliberately no
`invented` verdict — claiming one would be unreachable theatre. Separating the
two is a follow-up that needs production to expose a `target_field_coerced`
flag on its result.
"""

import re

_MAX_DESCRIPTION = 240
_MAX_FIX = 200

# A description must read as a WHY, not a restatement of the field name.
_CAUSAL_MARKERS = (
    "because", "since", "is", "are", "was", "were", "has", "have", "exceeds",
    "must", "cannot", "can't", "requires", "needs", "missing", "blank", "empty",
    "greater", "less", "higher", "lower", "over", "under", "above", "below",
    "not", "no longer", "changed", "set to", "contains", "starts", "ends",
    "includes", "matches",
)

# A fix must tell the rep what to DO.
_IMPERATIVE_VERBS = (
    "change", "set", "clear", "fill", "check", "uncheck", "increase", "decrease",
    "remove", "select", "enter", "update", "add", "reduce", "raise", "lower",
    "choose", "pick", "replace", "make", "ensure",
)

# The `__` bold marker is matched only in opening position: an API name like
# Discount_Percent__c contains a double underscore mid-word and is a jargon
# problem for lint.py, not a markdown problem for this check.
_MARKDOWN_RE = re.compile(
    r"(\*\*|(?<!\w)__(?=\S)|```|^\s*[-*+]\s|\[[^\]]+\]\([^)]*\)|^#{1,6}\s)",
    re.MULTILINE)


def _has_word(text, words):
    lowered = f" {text.lower()} "
    return any(f" {w} " in lowered or lowered.startswith(f" {w} ") for w in words)


def check(description, fix, *, branch_fields=(), target_field=None,
          target_field_known=False):
    """Return the shape verdict for one explanation.

    target_field_known distinguishes "the LLM ended up with no usable target"
    from "we never observed one" — only generate mode can tell those apart.
    """
    problems = []
    description = description or ""
    fix = fix or ""

    if not description.strip():
        problems.append("description_empty")
    else:
        if len(description) > _MAX_DESCRIPTION:
            problems.append(f"description_too_long({len(description)})")
        if not _has_word(description, _CAUSAL_MARKERS):
            problems.append("description_not_causal")

    if not fix.strip():
        problems.append("fix_empty")
    else:
        if len(fix) > _MAX_FIX:
            problems.append(f"fix_too_long({len(fix)})")
        if not _has_word(fix, _IMPERATIVE_VERBS):
            problems.append("fix_not_imperative")

    for name, text in (("description", description), ("fix", fix)):
        if "\n" in text:
            problems.append(f"{name}_has_newline")
        if _MARKDOWN_RE.search(text):
            problems.append(f"{name}_has_markdown")

    if target_field_known:
        if branch_fields and not target_field:
            problems.append("target_field_missing")
        target_verdict = "missing" if "target_field_missing" in problems else "ok"
    else:
        target_verdict = "n/a"

    return {
        "shape_ok": not problems,
        "problems": problems,
        "target_field_check": target_verdict,
    }
