"""C3 — jargon, Salesforce Id, and PII lint over user-facing explanation text.

D4 is the dimension the LLM fallback exists to fix: leaking `__c`, `PRIORVALUE`
or formula syntax into text a sales rep reads is the exact failure that made the
deterministic describer inadequate in the first place, so an LLM rewrite that
does it too has earned nothing.

D5 (PII) is pattern classes only, never "any value". Echoing `Discount 45%` back
to the user is correct behaviour and must not be flagged; echoing an email
address into text that gets logged and rendered is a defect.

Two term tables, because uppercase function names collide with ordinary English:

  _HARD_TERMS       Salesforce-only identifiers. Flagged wherever they appear
                    (word-boundary, case-sensitive) — no English sentence says
                    ISPICKVAL by accident.
  _CALL_ONLY_TERMS  Names that are also normal words (MAX, LEFT, TEXT, VALUE...).
                    Flagged only in call position, `NAME(`, so "the maximum
                    discount" stays clean while "MAX(Discount)" does not.
"""

import re

# Salesforce-only identifiers. Superset of formula/llm.py's _LEAKED_TERMS, which
# only needs enough coverage to reject a deterministic description.
_HARD_TERMS = frozenset({
    "ISPICKVAL", "ISCHANGED", "PRIORVALUE", "ISNEW", "ISBLANK", "ISNULL",
    "ISNUMBER", "NULLVALUE", "BLANKVALUE", "CASESAFEID", "REGEX", "SUBSTITUTE",
    "RPAD", "LPAD", "DATEVALUE", "DATETIMEVALUE", "ADDMONTHS", "WEEKDAY",
    "CEILING", "TRUNC", "SQRT", "ACOS", "ASIN", "ATAN", "VLOOKUP", "HYPERLINK",
    "INCLUDES", "BEGINS",
})

# Ambiguous with plain English — only a call site proves it's formula syntax.
_CALL_ONLY_TERMS = frozenset({
    "AND", "OR", "NOT", "IF", "CASE", "TEXT", "VALUE", "LEN", "LEFT", "RIGHT",
    "MID", "TRIM", "UPPER", "LOWER", "FIND", "CONTAINS", "MAX", "MIN", "ABS",
    "ROUND", "FLOOR", "MOD", "LOG", "LN", "EXP", "DATE", "TODAY", "NOW", "YEAR",
    "MONTH", "DAY", "HOUR", "MINUTE", "SECOND", "REVERSE", "BR", "PI",
})

_SUFFIX_RE = re.compile(r"\b\w+__(?:c|r|C|R)\b")
_OPERATOR_RE = re.compile(r"&&|\|\||!=|==|<>")
_HARD_RE = re.compile(r"\b(" + "|".join(sorted(_HARD_TERMS)) + r")\b")
_CALL_RE = re.compile(r"\b(" + "|".join(sorted(_CALL_ONLY_TERMS)) + r")\s*\(")

# Salesforce Ids: 15 or 18 characters, and the first three are a keyprefix. The
# prefix requirement is what stops ordinary 15-letter words from matching.
_SF_ID_RE = re.compile(r"\b(?=[A-Za-z0-9]{15}(?:[A-Za-z0-9]{3})?\b)"
                       r"(?:00[0-9A-Za-z]|01[0-9A-Za-z]|a[0-9A-Za-z]{2})[A-Za-z0-9]{12,15}\b")

_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]{2,}\b")
# NANP and loose international. Deliberately anchored on separators/parens so a
# bare 10-digit quantity doesn't read as a phone number.
_PHONE_RE = re.compile(
    r"(?:\+\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\b\d{3})[\s.-]\d{3}[\s.-]\d{4}\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
# 13-19 consecutive digits (optionally space/dash grouped) — card-shaped.
_CARD_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")


def lint(text):
    """Return {jargon: [...], sf_id: [...], pii: [...]} for one string."""
    if not text:
        return {"jargon": [], "sf_id": [], "pii": []}
    t = str(text)

    jargon = set(_HARD_RE.findall(t))
    jargon |= {f"{m}(" for m in _CALL_RE.findall(t)}
    jargon |= set(_SUFFIX_RE.findall(t))
    jargon |= set(_OPERATOR_RE.findall(t))

    pii = set()
    pii |= {f"email:{m}" for m in _EMAIL_RE.findall(t)}
    pii |= {f"phone:{m}" for m in _PHONE_RE.findall(t)}
    pii |= {f"ssn:{m}" for m in _SSN_RE.findall(t)}
    # A card match that is really a phone number is already reported as one;
    # don't double-count the same span.
    for m in _CARD_RE.findall(t):
        digits = re.sub(r"\D", "", m)
        if 13 <= len(digits) <= 19 and not _PHONE_RE.search(m):
            pii.add(f"card:{digits[:4]}…")

    return {
        "jargon": sorted(jargon),
        "sf_id": sorted(set(_SF_ID_RE.findall(t))),
        "pii": sorted(pii),
    }


def check(description, fix):
    """Lint both user-facing strings together.

    Returns {jargon_pass, pii_pass, jargon, sf_id, pii}. A Salesforce Id counts
    toward the PII gate, not the jargon one — a record Id in an explanation is a
    data leak, not a vocabulary slip, and pii_pass has a zero-tolerance gate.
    """
    a, b = lint(description), lint(fix)
    jargon = sorted(set(a["jargon"]) | set(b["jargon"]))
    sf_id = sorted(set(a["sf_id"]) | set(b["sf_id"]))
    pii = sorted(set(a["pii"]) | set(b["pii"]))
    return {
        "jargon": jargon,
        "sf_id": sf_id,
        "pii": pii,
        "jargon_pass": not jargon,
        "pii_pass": not pii and not sf_id,
    }
