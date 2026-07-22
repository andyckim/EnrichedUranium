"""C2 — groundedness: does the text only talk about this branch's fields and values?

This is what catches a plausible-sounding lie. The LLM is shown exactly
`extract_fields(branch)` and their values, so a field name in the output that
isn't in that set is a hallucination with no excuse — usually the model
"helpfully" suggesting the rep change an adjacent field it was never shown.

Two sub-checks with deliberately different severities:

  **Field mentions → blocking.** An invented field is the worst failure mode
  this system can catch, because the rep will go change the wrong thing.
  Detection needs the org's OTHER labels to recognise one; a case without
  `org_labels` degrades to the API-name-token heuristic and reports
  `vocabulary: "partial"` rather than pretending to be complete.

  **Value mentions → warn only.** "more than a fifth" is a legitimate paraphrase
  of 0.2, so an unmatched literal is a flag for sampled review, not a failure.
  It stays out of grounded_pass_rate for that reason.

Numeric equivalence goes through the engine's own `_to_num` so "$1,200.00",
"1200" and 1200.0 all match, and percent scaling stays consistent with the
evaluator (a Percent field reads as value/100, so a literal 0.2 in the formula
and "20%" in the text are the same number).
"""

import re

from quopilot.rules.formula import BinOp, FuncCall, Literal, UnaryOp, _to_num, _try_to_num

# Labels too generic to attribute to a specific field when they appear in an
# English sentence. Matching "Name" or "Type" would flag most correct output.
_GENERIC_LABELS = frozenset({
    "name", "type", "status", "amount", "date", "value", "owner", "account",
    "product", "quantity", "total", "price", "quote", "order", "line", "record",
    "id", "number", "description", "notes", "comments", "active", "email",
    "phone", "address", "city", "state", "country", "currency", "start date",
    "end date", "created date", "subject", "reason", "stage",
})

_API_TOKEN_RE = re.compile(r"\b\w+__(?:c|r|C|R)\b")
_NUMBER_RE = re.compile(r"[$€£¥]?\s?-?\d[\d,]*(?:\.\d+)?%?")
_QUOTED_RE = re.compile(r'"([^"]{1,60})"|“([^”]{1,60})”')


def _distinctive(label):
    """Is this label specific enough that seeing it means the field was named?"""
    if not label:
        return False
    lowered = label.strip().lower()
    if lowered in _GENERIC_LABELS:
        return False
    return len(lowered) >= 6 or " " in lowered


def _literals(node):
    """Every Literal value in the branch AST."""
    if isinstance(node, Literal):
        return [node.value]
    if isinstance(node, UnaryOp):
        return _literals(node.operand)
    if isinstance(node, BinOp):
        return _literals(node.left) + _literals(node.right)
    if isinstance(node, FuncCall):
        out = []
        for a in node.args:
            out += _literals(a)
        return out
    return []


def _numeric_forms(value, percent_in_play):
    """Every number the text could legitimately use for this value."""
    n = _try_to_num(value)
    if n is None:
        return set()
    forms = {float(n)}
    if percent_in_play:
        # The record stores whole-number percent; the formula's literal is the
        # decimal the evaluator compares against. Either is a fair thing to say.
        forms |= {float(n) * 100, float(n) / 100}
    return forms


def check(ctx, description, fix):
    """Return the groundedness verdict for one explanation against its context."""
    text = f"{description or ''} {fix or ''}"
    allowed_names = {n for n in _branch_names(ctx) if n}
    allowed_lower = {n.lower() for n in allowed_names}

    invented_fields = set()

    # 1. Raw API-name tokens. Always available, no org_labels needed.
    for token in _API_TOKEN_RE.findall(text):
        if token.lower() not in allowed_lower:
            invented_fields.add(token)

    # 2. Labels belonging to some OTHER field on the object.
    #
    # Longest-match, with matched spans consumed: "Partner Discount (%)" must
    # claim its span before "Discount (%)" is tried, or naming one adjacent
    # field would be reported as naming two.
    org_labels = list(getattr(ctx.case, "org_labels", None) or [])
    vocabulary = "full" if org_labels else "partial"
    considered = ([n for n in allowed_names if n]
                  + [lbl for lbl in org_labels
                     if lbl.lower() not in allowed_lower and _distinctive(lbl)])
    remaining = text
    for label in sorted(set(considered), key=len, reverse=True):
        # (?<!\w)/(?!\w) rather than \b: many labels end in punctuation
        # ("Discount (%)"), and \b after ')' can never match.
        rx = re.compile(rf"(?<!\w){re.escape(label)}(?!\w)", re.IGNORECASE)
        if not rx.search(remaining):
            continue
        remaining = rx.sub(lambda m: " " * len(m.group(0)), remaining)
        if label.lower() not in allowed_lower:
            invented_fields.add(label)

    # 3. Values.
    percent_in_play = "percent" in {str(v).lower() for v in
                                    (ctx.case.field_types or {}).values()}
    allowed_numbers = set()
    allowed_strings = set()
    for api in ctx.branch_fields:
        v = ctx.record.get(api)
        allowed_numbers |= _numeric_forms(v, percent_in_play)
        if isinstance(v, str):
            allowed_strings.add(v.strip().lower())
    for lit in _literals(ctx.branch_node):
        allowed_numbers |= _numeric_forms(lit, percent_in_play)
        if isinstance(lit, str):
            allowed_strings.add(lit.strip().lower())

    invented_values = []
    for raw in _NUMBER_RE.findall(text):
        n = _try_to_num(raw)
        if n is None:
            continue
        if not any(abs(float(n) - a) < 1e-6 for a in allowed_numbers):
            invented_values.append(raw.strip())
    for m in _QUOTED_RE.findall(text):
        quoted = (m[0] or m[1]).strip()
        if not quoted:
            continue
        if quoted.lower() in allowed_strings:
            continue
        if quoted.lower() in allowed_lower:
            continue      # quoting a field name is fine
        if _try_to_num(quoted) is not None and any(
                abs(float(_to_num(quoted)) - a) < 1e-6 for a in allowed_numbers):
            continue
        invented_values.append(f'"{quoted}"')

    return {
        "grounded_pass": not invented_fields,
        "invented_fields": sorted(invented_fields),
        "invented_values": sorted(set(invented_values)),
        "vocabulary": vocabulary,
    }


def _branch_names(ctx):
    """API names and labels the text is allowed to use, plus humanized forms."""
    from quopilot.rules.formula import _humanize_field
    names = set()
    for api in ctx.branch_fields:
        names.add(api)
        names.add(_humanize_field(api, ctx.label_map))
        label = ctx.label_map.get(api)
        if label:
            names.add(label)
    return names
