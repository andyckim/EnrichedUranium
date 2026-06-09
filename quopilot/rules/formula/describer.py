"""Walk an AST and render it as a plain-English description.

`describe_formula` is the deterministic path; when it isn't adequate the llm
module rewrites the branch through Claude. `_fix_for_condition` produces the
one-line "do X to satisfy this rule" suggestion the renderer surfaces next
to each error.
"""

import json
import re

from .ast import BinOp, FieldRef, FuncCall, GlobalRef, Literal, UnaryOp
from .parser import parse_formula

_CHARSETS = [
    ('[A-Z0-9]',   'uppercase letters or digits'),
    ('[A-Za-z0-9]', 'letters or digits'),
    ('[a-zA-Z0-9]', 'letters or digits'),
    ('[A-Z]',      'uppercase letters'),
    ('[a-z]',      'lowercase letters'),
    ('[A-Za-z]',   'letters'),
    ('[a-zA-Z]',   'letters'),
    ('[0-9]',      'digits'),
    ('\\d',        'digits'),
    ('\\w',        'word characters'),
]


def _regex_to_plain_english(pattern):
    """Convert a regex pattern string to a plain-English description."""
    p = pattern.strip()
    has_start = p.startswith('^')
    has_end = p.endswith('$')
    core = p.lstrip('^').rstrip('$')

    def _quant(q, name):
        m = re.match(r'\{(\d+),(\d+)\}', q)
        if m:
            return f'between {m.group(1)} and {m.group(2)} {name}'
        m = re.match(r'\{(\d+),\}', q)
        if m:
            return f'at least {m.group(1)} {name}'
        m = re.match(r'\{(\d+)\}', q)
        if m:
            n = int(m.group(1))
            singular = name.rstrip('s') if name.endswith('s') else name
            return f'exactly {n} {name if n != 1 else singular}'
        if q == '+':
            return f'one or more {name}'
        if q == '*':
            return f'zero or more {name}'
        if q == '?':
            return f'an optional {name}'
        return name

    for cs, cs_name in _CHARSETS:
        escaped = re.escape(cs)
        m = re.match(rf'^{escaped}(\{{[\d,]+\}}|\+|\*|\?)?$', core)
        if m:
            q = m.group(1) or ''
            desc = _quant(q, cs_name) if q else f'one {cs_name}'
            if has_start and has_end:
                return desc
            if has_start:
                return f'starting with {desc}'
            if has_end:
                return f'ending with {desc}'
            return desc

    # Known full-pattern shorthands
    shorthands = {
        r'^\S+@\S+\.\S+$': 'a valid email address',
        r'^\d{3}-\d{3}-\d{4}$': 'a phone number (XXX-XXX-XXXX)',
        r'^\d{5}(-\d{4})?$': 'a ZIP code (5 digits, optionally XXXXX-XXXX)',
        r'^[A-Z]{2}$': 'a 2-letter country or state code',
        r'^\d{4}$': 'a 4-digit number',
    }
    if pattern in shorthands:
        return shorthands[pattern]

    return f'the pattern {pattern}'


def _humanize_field(name, label_map=None):
    """Return the display label for an API name, using label_map if available."""
    if label_map and name in label_map:
        return label_map[name]
    base = re.sub(r'__[a-zA-Z]+$', '', name)
    return re.sub(r'_+', ' ', base).strip()


def _get_field_name(node):
    """Return the field API name if node is a FieldRef or TEXT(FieldRef), else None."""
    if isinstance(node, FieldRef):
        return node.name
    if isinstance(node, FuncCall) and node.name == 'TEXT' and node.args:
        return _get_field_name(node.args[0])
    return None


def _fix_for_condition(node, record, label_map=None):
    """Return a one-line fix suggestion for a single triggered condition node."""
    lm = label_map

    if isinstance(node, FuncCall):
        n = node.name
        a = node.args

        if n == 'ISPICKVAL':
            field_name = _get_field_name(a[0])
            field = _humanize_field(field_name, lm) if field_name else describe_formula(a[0], lm)
            val = describe_formula(a[1], lm)
            current = record.get(field_name) if field_name else None
            suffix = f' (currently {json.dumps(current)})' if current is not None else ''
            return f'Change {field}{suffix} to a value other than {val}'

        if n in ('ISBLANK', 'ISNULL'):
            return f'Fill in {describe_formula(a[0], lm)}'

        if n == 'NOT' and a:
            inner = a[0]
            if isinstance(inner, FuncCall) and inner.name in ('ISBLANK', 'ISNULL'):
                return f'Clear {describe_formula(inner.args[0], lm)}'

        if n == 'BEGINS':
            return f'Change {describe_formula(a[0], lm)} so it does not start with {describe_formula(a[1], lm)}'

        if n == 'CONTAINS':
            return f'Remove {describe_formula(a[1], lm)} from {describe_formula(a[0], lm)}'

        if n == 'ISNUMBER':
            return f'Ensure {describe_formula(a[0], lm)} contains only a number'

        if n == 'REGEX':
            field = describe_formula(a[0], lm)
            plain = _regex_to_plain_english(a[1].value) if isinstance(a[1], Literal) and isinstance(a[1].value, str) else describe_formula(a[1], lm)
            return f'{field} must be {plain}'

    if isinstance(node, UnaryOp) and node.op == '!':
        inner = node.operand
        if isinstance(inner, FuncCall) and inner.name in ('ISBLANK', 'ISNULL'):
            return f'Clear {describe_formula(inner.args[0], lm)}'

    if isinstance(node, BinOp):
        op = node.op

        # CASE(...) = value — picklist match pattern
        if op == '=' and isinstance(node.left, FuncCall) and node.left.name == 'CASE':
            case_args = node.left.args
            field_name = _get_field_name(case_args[0])
            field = _humanize_field(field_name, lm) if field_name else describe_formula(case_args[0], lm)
            matching = []
            i = 1
            while i < len(case_args) - 1:
                result_node = case_args[i + 1]
                if isinstance(result_node, Literal) and isinstance(node.right, Literal) and result_node.value == node.right.value:
                    matching.append(describe_formula(case_args[i], lm))
                i += 2
            if matching:
                current = record.get(field_name) if field_name else None
                suffix = f' (currently {json.dumps(current)})' if current is not None else ''
                return f'Change {field}{suffix} to a value other than {", ".join(matching)}'

        # REGEX(...) = FALSE
        if op == '=' and isinstance(node.left, FuncCall) and node.left.name == 'REGEX':
            if isinstance(node.right, Literal) and node.right.value is False:
                field = describe_formula(node.left.args[0], lm)
                a1 = node.left.args[1]
                plain = _regex_to_plain_english(a1.value) if isinstance(a1, Literal) and isinstance(a1.value, str) else describe_formula(a1, lm)
                return f'{field} must be {plain}'

        left_name = _get_field_name(node.left)
        if left_name:
            field = _humanize_field(left_name, lm)
            current = record.get(left_name)
            if isinstance(current, bool):
                suffix = f' (currently {"checked" if current else "unchecked"})'
            elif current is not None:
                suffix = f' (currently {json.dumps(current)})'
            else:
                suffix = ''
            right_desc = describe_formula(node.right, lm)

            if op == '=' and isinstance(node.right, Literal):
                if node.right.value is True:
                    return f'Uncheck {field}{suffix}'
                if node.right.value is False:
                    return f'Check {field}{suffix}'
            if op == '=':
                return f'Change {field}{suffix} to a value other than {right_desc}'
            if op == '!=':
                return f'Set {field} to {right_desc}{suffix}'
            if op == '>':
                return f'Decrease {field}{suffix} to {right_desc} or less'
            if op == '>=':
                return f'Decrease {field}{suffix} to less than {right_desc}'
            if op == '<':
                return f'Increase {field}{suffix} to at least {right_desc}'
            if op == '<=':
                return f'Increase {field}{suffix} above {right_desc}'

    return None


def _describe_case_match(case_node, match_val, lm=None):
    """Describe CASE(field, v1, r1, v2, r2, ..., default) = match_val.

    When the pattern is CASE(field, "X", 1, "Y", 1, 0) = 1, this returns
    'field is one of "X", "Y"'. Returns None if the pattern doesn't fit.
    """
    a = case_node.args
    if len(a) < 3:
        return None

    field = describe_formula(a[0], lm)

    if not isinstance(match_val, Literal):
        return None

    matching = []
    i = 1
    while i < len(a) - 1:
        result = a[i + 1]
        if isinstance(result, Literal) and result.value == match_val.value:
            matching.append(describe_formula(a[i], lm))
        i += 2

    if not matching:
        return None
    if len(matching) == 1:
        return f"{field} is {matching[0]}"
    return f"{field} is one of {', '.join(matching)}"


_VIOLATION_TO_REQUIREMENT = {
    '<': 'should be at least',
    '>': 'should be at most',
    '<=': 'should be greater than',
    '>=': 'should be less than',
    '=': 'should not be',
    '!=': 'should be',
}


def _not_blank_field_name(node):
    """Return the API field name X if node is NOT(ISBLANK(X)), !ISBLANK(X), or the ISNULL variants. Else None."""
    inner = None
    if isinstance(node, UnaryOp) and node.op == '!' \
            and isinstance(node.operand, FuncCall) and node.operand.name in ('ISBLANK', 'ISNULL'):
        inner = node.operand
    elif isinstance(node, FuncCall) and node.name == 'NOT' and len(node.args) == 1 \
            and isinstance(node.args[0], FuncCall) and node.args[0].name in ('ISBLANK', 'ISNULL'):
        inner = node.args[0]
    if inner is None or len(inner.args) != 1 or not isinstance(inner.args[0], FieldRef):
        return None
    return inner.args[0].name


def _describe_requirement(node, field_name, lm):
    """If node is a comparison BinOp on field_name, return 'X should be <inverse-op> Y'. Else None."""
    if not isinstance(node, BinOp) or node.op not in _VIOLATION_TO_REQUIREMENT:
        return None
    if isinstance(node.left, FieldRef) and node.left.name == field_name:
        return f"{describe_formula(node.left, lm)} {_VIOLATION_TO_REQUIREMENT[node.op]} {describe_formula(node.right, lm)}"
    return None


def describe_formula(node, label_map=None):
    """Walk an AST and return a plain-English description of the condition.

    Args:
        node: An AST node from parse_formula().
        label_map: Optional dict mapping API field names to display labels.
    """
    lm = label_map

    if isinstance(node, Literal):
        if node.value is True:
            return "true"
        if node.value is False:
            return "false"
        if node.value is None:
            return "blank"
        if isinstance(node.value, str):
            return f'"{node.value}"'
        return str(node.value)

    if isinstance(node, FieldRef):
        return _humanize_field(node.name, lm)

    if isinstance(node, GlobalRef):
        return '$' + '.'.join(node.path)

    if isinstance(node, UnaryOp):
        if node.op == '!' and isinstance(node.operand, FuncCall) and node.operand.name == 'ISPICKVAL':
            field = describe_formula(node.operand.args[0], lm)
            val = describe_formula(node.operand.args[1], lm)
            return f"{field} is not set to {val}"
        inner = describe_formula(node.operand, lm)
        if node.op == '!':
            return f"it is not the case that {inner}"
        if node.op == '-':
            return f"negative {inner}"

    if isinstance(node, BinOp):
        if node.op == '=' and isinstance(node.left, FuncCall) and node.left.name == 'CASE':
            case_desc = _describe_case_match(node.left, node.right, lm)
            if case_desc:
                return case_desc

        if node.op == '=' and isinstance(node.left, FuncCall) and node.left.name == 'REGEX':
            if isinstance(node.right, Literal) and node.right.value is False:
                a = node.left.args
                field = describe_formula(a[0], lm)
                plain = _regex_to_plain_english(a[1].value) if isinstance(a[1], Literal) and isinstance(a[1].value, str) else describe_formula(a[1], lm)
                return f"{field} does not match {plain}"

        if node.op == '=' and isinstance(node.right, Literal) and isinstance(node.right.value, bool):
            field = describe_formula(node.left, lm)
            return f"{field} is {'checked' if node.right.value else 'unchecked'}"
        if node.op == '!=' and isinstance(node.right, Literal) and isinstance(node.right.value, bool):
            field = describe_formula(node.left, lm)
            return f"{field} is {'unchecked' if node.right.value else 'checked'}"

        left = describe_formula(node.left, lm)
        right = describe_formula(node.right, lm)

        if node.op == '&&':
            return f"{left}, and {right}"
        if node.op == '||':
            return f"either {left}, or {right}"
        if node.op == '=':
            return f"{left} is {right}"
        if node.op == '!=':
            return f"{left} is not {right}"
        if node.op == '<':
            return f"{left} is less than {right}"
        if node.op == '>':
            return f"{left} is greater than {right}"
        if node.op == '<=':
            return f"{left} is at most {right}"
        if node.op == '>=':
            return f"{left} is at least {right}"
        if node.op == '+':
            return f"{left} plus {right}"
        if node.op == '-':
            return f"{left} minus {right}"
        if node.op == '*':
            return f"{left} times {right}"
        if node.op == '/':
            return f"{left} divided by {right}"
        if node.op == '&':
            return f"{left} concatenated with {right}"
        if node.op == '^':
            return f"{left} to the power of {right}"

    if isinstance(node, FuncCall):
        n = node.name
        a = node.args

        if n == 'ISNEW':
            return "the record is being created"

        if n == 'ISPICKVAL':
            return f"{describe_formula(a[0], lm)} is set to {describe_formula(a[1], lm)}"

        if n == 'TEXT':
            return describe_formula(a[0], lm)

        if n == 'AND':
            # Detect AND(NOT(ISBLANK(X)), <X violation>, ...) and reframe as a requirement.
            for i, arg in enumerate(a):
                field_name = _not_blank_field_name(arg)
                if field_name is None:
                    continue
                others = [x for j, x in enumerate(a) if j != i]
                requirements = [_describe_requirement(x, field_name, lm) for x in others]
                if requirements and all(r is not None for r in requirements):
                    field_label = _humanize_field(field_name, lm)
                    return f"If {field_label} is not blank, {' and '.join(requirements)}"
                break

            blank_args = [x for x in a if isinstance(x, FuncCall) and x.name in ('ISBLANK', 'ISNULL')]
            guard_args = [x for x in a if x not in blank_args]
            if blank_args and guard_args:
                guards = ', '.join(describe_formula(x, lm) for x in guard_args)
                field = describe_formula(blank_args[0].args[0], lm)
                return f"If {guards}, {field} cannot be blank"
            parts = [describe_formula(x, lm) for x in a]
            if len(parts) == 2:
                return f"{parts[0]}, and {parts[1]}"
            return ', '.join(parts[:-1]) + f', and {parts[-1]}'

        if n == 'OR':
            parts = [describe_formula(x, lm) for x in a]
            if len(parts) == 2:
                return f"either {parts[0]}, or {parts[1]}"
            return 'either ' + ', '.join(parts[:-1]) + f', or {parts[-1]}'

        if n == 'NOT':
            inner = a[0]
            if isinstance(inner, FuncCall) and inner.name == 'ISPICKVAL':
                field = describe_formula(inner.args[0], lm)
                val = describe_formula(inner.args[1], lm)
                return f"{field} is not set to {val}"
            return f"it is not the case that {describe_formula(inner, lm)}"

        if n == 'IF':
            cond = describe_formula(a[0], lm)
            then_true = isinstance(a[1], Literal) and a[1].value is True
            else_falsy = isinstance(a[2], Literal) and a[2].value in (False, None)
            if then_true and else_falsy:
                return cond
            then = describe_formula(a[1], lm)
            els = describe_formula(a[2], lm)
            return f"if {cond} then {then}, otherwise {els}"

        if n in ('ISBLANK', 'ISNULL'):
            return f"{describe_formula(a[0], lm)} is blank"

        if n == 'LEN':
            return f"the length of {describe_formula(a[0], lm)}"

        if n == 'BEGINS':
            return f"{describe_formula(a[0], lm)} starts with {describe_formula(a[1], lm)}"

        if n == 'CONTAINS':
            return f"{describe_formula(a[0], lm)} contains {describe_formula(a[1], lm)}"

        if n == 'REGEX':
            field = describe_formula(a[0], lm)
            plain = _regex_to_plain_english(a[1].value) if isinstance(a[1], Literal) and isinstance(a[1].value, str) else describe_formula(a[1], lm)
            return f"{field} matches {plain}"

        if n in ('NULLVALUE', 'BLANKVALUE'):
            return f"{describe_formula(a[0], lm)} (defaulting to {describe_formula(a[1], lm)} if blank)"

        if n == 'CASE':
            field = describe_formula(a[0], lm)
            pairs = []
            i = 1
            while i < len(a) - 1:
                val = describe_formula(a[i], lm)
                result = describe_formula(a[i + 1], lm)
                pairs.append(f"{val} then {result}")
                i += 2
            default = describe_formula(a[-1], lm)
            return f"when {field} is {'; '.join(pairs)}; otherwise {default}"

        # ── Math functions ──
        if n == 'ABS':
            return f"the absolute value of {describe_formula(a[0], lm)}"
        if n == 'CEILING':
            return f"ceiling of {describe_formula(a[0], lm)}"
        if n == 'FLOOR':
            return f"floor of {describe_formula(a[0], lm)}"
        if n == 'ROUND':
            return f"{describe_formula(a[0], lm)} rounded to {describe_formula(a[1], lm)} decimal places"
        if n == 'MOD':
            return f"{describe_formula(a[0], lm)} modulo {describe_formula(a[1], lm)}"
        if n == 'SQRT':
            return f"the square root of {describe_formula(a[0], lm)}"
        if n == 'MAX':
            parts = [describe_formula(x, lm) for x in a]
            return f"the maximum of {', '.join(parts)}"
        if n == 'MIN':
            parts = [describe_formula(x, lm) for x in a]
            return f"the minimum of {', '.join(parts)}"
        if n == 'LN':
            return f"the natural log of {describe_formula(a[0], lm)}"
        if n == 'LOG':
            return f"the log base 10 of {describe_formula(a[0], lm)}"
        if n == 'EXP':
            return f"e to the power of {describe_formula(a[0], lm)}"
        if n == 'TRUNC':
            if len(a) > 1:
                return f"{describe_formula(a[0], lm)} truncated to {describe_formula(a[1], lm)} decimal places"
            return f"{describe_formula(a[0], lm)} truncated"
        if n == 'VALUE':
            return f"the numeric value of {describe_formula(a[0], lm)}"
        if n == 'PI':
            return "π"
        if n == 'ACOS':
            return f"arccosine of {describe_formula(a[0], lm)}"
        if n == 'ASIN':
            return f"arcsine of {describe_formula(a[0], lm)}"
        if n == 'ATAN':
            return f"arctangent of {describe_formula(a[0], lm)}"
        if n == 'COS':
            return f"cosine of {describe_formula(a[0], lm)}"
        if n == 'SIN':
            return f"sine of {describe_formula(a[0], lm)}"
        if n == 'TAN':
            return f"tangent of {describe_formula(a[0], lm)}"

        # ── Text functions ──
        if n == 'LEFT':
            return f"the first {describe_formula(a[1], lm)} characters of {describe_formula(a[0], lm)}"
        if n == 'RIGHT':
            return f"the last {describe_formula(a[1], lm)} characters of {describe_formula(a[0], lm)}"
        if n == 'MID':
            return f"{describe_formula(a[2], lm)} characters from {describe_formula(a[0], lm)} starting at position {describe_formula(a[1], lm)}"
        if n == 'TRIM':
            return f"{describe_formula(a[0], lm)} (trimmed)"
        if n == 'UPPER':
            return f"{describe_formula(a[0], lm)} in uppercase"
        if n == 'LOWER':
            return f"{describe_formula(a[0], lm)} in lowercase"
        if n == 'SUBSTITUTE':
            return f"{describe_formula(a[0], lm)} with {describe_formula(a[1], lm)} replaced by {describe_formula(a[2], lm)}"
        if n == 'FIND':
            base = f"the position of {describe_formula(a[0], lm)} in {describe_formula(a[1], lm)}"
            if len(a) > 2:
                return f"{base} starting at position {describe_formula(a[2], lm)}"
            return base
        if n == 'INCLUDES':
            return f"{describe_formula(a[0], lm)} includes {describe_formula(a[1], lm)}"
        if n == 'ISNUMBER':
            return f"{describe_formula(a[0], lm)} is a number"
        if n == 'RPAD':
            return f"{describe_formula(a[0], lm)} right-padded to {describe_formula(a[1], lm)} characters"
        if n == 'LPAD':
            return f"{describe_formula(a[0], lm)} left-padded to {describe_formula(a[1], lm)} characters"
        if n == 'REVERSE':
            return f"{describe_formula(a[0], lm)} reversed"
        if n == 'BR':
            return "a line break"
        if n == 'CASESAFEID':
            return f"the 18-character ID of {describe_formula(a[0], lm)}"

        # ── Change-tracking functions ──
        if n == 'ISCHANGED':
            return f"{describe_formula(a[0], lm)} has changed"
        if n == 'PRIORVALUE':
            return f"the prior value of {describe_formula(a[0], lm)}"

    return str(node)


def describe_rule(formula_str, label_map=None):
    """Parse a formula string and return a plain-English description."""
    try:
        ast = parse_formula(formula_str)
        description = describe_formula(ast, label_map)
        return f"This rule triggers when {description}."
    except Exception:
        return None
