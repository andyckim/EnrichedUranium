"""Evaluate a parsed Salesforce formula against a record dict.

Implements Salesforce's three-valued logic (Kleene) for NOT/AND/OR so $-reference
nulls and other propagated blanks behave per SF semantics: NOT(null)=null,
AND(null,true)=null, AND(null,false)=false, OR(null,true)=true, OR(null,false)=null.

Type-aware quirks the evaluator handles (each has a regression test):
- NULLVALUE is split from BLANKVALUE: NULLVALUE substitutes only on strict None;
  BLANKVALUE substitutes on None or "".
- NULLVALUE is a no-op on TEXT-typed fields (SF docs: "text fields are never
  null"). Detected via record['_field_types'][api] against _TEXT_TYPES.
- ISNULL on a TEXT field is always False.
- RPAD/LPAD/REVERSE propagate None so REVERSE(LPAD(RPAD(text, 20, "."), 30, "*"))
  isn't silently truthy when text is null.
- Percent-typed fields are scaled by /100 at FieldRef-read time, matching SF.
"""

import calendar
import math
import re
from datetime import date, datetime

from .ast import BinOp, FieldRef, FuncCall, GlobalRef, Literal, UnaryOp

# Describe `type` values that the SF formula engine treats as text. NULLVALUE
# is a no-op for these (SF docs: "text fields are never null"); for everything
# else NULLVALUE substitutes on strict None. Kept in sync with validation.py's
# `_TEXT_TYPES` — duplicated rather than imported to avoid a cyclic import
# (validation.py imports from this module).
_TEXT_TYPES = frozenset({
    "string", "textarea", "picklist", "multipicklist",
    "email", "phone", "url", "id", "reference", "encryptedstring",
    "combobox",
})


_CURRENCY_PREFIXES = ('$', '€', '£', '¥', '₹', '₩', 'A$', 'C$', 'NZ$', 'HK$', 'S$', 'CHF', 'kr')


def _try_to_num(v):
    """Parse v as a number, returning None when it isn't cleanly parseable.

    Distinguishes "couldn't parse" from "parsed as zero" — important for
    change-detection comparisons where 0.0 and "$0.00" are equivalent but
    "Approved" and 0 are not.
    """
    if v is None:
        return None
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, (int, float)):
        return v
    try:
        s = str(v).strip().replace(',', '')
    except Exception:
        return None
    if s.startswith('(') and s.endswith(')'):
        s = '-' + s[1:-1].strip()
    if s.endswith('%'):
        s = s[:-1].rstrip()
    for prefix in _CURRENCY_PREFIXES:
        if s.startswith(prefix):
            s = s[len(prefix):].lstrip()
            break
    if not s:
        return None
    try:
        return float(s) if '.' in s else int(s)
    except (ValueError, TypeError):
        return None


def _try_to_date(v):
    """Parse a value as a date/datetime for chronological comparison, or None.

    Handles native date/datetime, ISO ("2026-01-01", "2026-01-15T10:30:00Z"),
    and the US display form the DOM scraper surfaces ("5/20/2026"). Returns None
    for anything unparseable (including plain numbers — a date string never
    parses as a number and vice versa, so the comparison operators can try
    numeric first, then date, without the two paths colliding)."""
    if isinstance(v, datetime):
        return v
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day)
    if not isinstance(v, str):
        return None
    s = v.strip()
    if not s:
        return None
    try:
        return datetime.fromisoformat(s[:-1] if s.endswith('Z') else s)
    except ValueError:
        pass
    for fmt in ("%m/%d/%Y", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _to_num(v):
    """Coerce a value to a number for numeric comparisons and arithmetic.

    Tolerates Salesforce display formatting that the browser extension scrapes
    verbatim from the DOM: percent suffix ("55.00%"), currency prefix ("$1,234.56"),
    accounting parens for negatives ("(123)"), and thousands separators. Returns 0
    for unparseable values; use _try_to_num when you need to distinguish unparseable
    from zero.
    """
    n = _try_to_num(v)
    return n if n is not None else 0


def _values_equivalent(a, b):
    """Compare two Salesforce field values tolerantly for change detection.

    The DOM-scraped payload often surfaces values in their rendered form ("$0.00",
    "55.00%", "1") while the persisted state from the REST API is the raw type
    (0.0, 55.0, 1). Treat these as equivalent so ISCHANGED doesn't false-positive
    on what is in fact the same value. Also collapses null/"" to a single "blank"
    state, matching Salesforce's own treatment.
    """
    if a == b:
        return True
    if (a is None or a == '') and (b is None or b == ''):
        return True
    a_num = _try_to_num(a)
    b_num = _try_to_num(b)
    if a_num is not None and b_num is not None and a_num == b_num:
        return True
    return False


def _resolve_global(globals_dict, path):
    """Walk a nested dict by path tuple. Returns the leaf value, or None when
    any segment is missing — the SF "no $Setup record exists" semantics. The
    None must propagate through 3VL operators, not short-circuit to False."""
    if not globals_dict:
        return None
    cur = globals_dict
    for seg in path:
        if not isinstance(cur, dict) or seg not in cur:
            return None
        cur = cur[seg]
    return cur


def _3vl_not(v):
    if v is None:
        return None
    return not v


def _3vl_and(a, b):
    # F dominates; otherwise null contagion.
    if a is False or b is False:
        return False
    if a is None or b is None:
        return None
    return bool(a) and bool(b)


def _3vl_or(a, b):
    # T dominates; otherwise null contagion.
    if a is True or b is True:
        return True
    if a is None or b is None:
        return None
    return bool(a) or bool(b)


def _3vl_all(values):
    seen_null = False
    for v in values:
        if v is False or (v is not None and v is not True and not v):
            return False
        if v is None:
            seen_null = True
    return None if seen_null else True


def _3vl_any(values):
    seen_null = False
    for v in values:
        if v is True or (v is not None and v is not False and v):
            return True
        if v is None:
            seen_null = True
    return None if seen_null else False


def evaluate(node, record, is_new=True):
    """Recursively evaluate an AST node against a Salesforce record dict."""
    if isinstance(node, Literal):
        return node.value
    if isinstance(node, GlobalRef):
        return _resolve_global(record.get('_globals'), node.path)
    if isinstance(node, FieldRef):
        v = record.get(node.name)
        # SF evaluates percent fields as their decimal value: a 55% field is
        # 0.55 in formula context. The payload carries the whole-number percent
        # ("55%" from the DOM, or 55 from REST), so scale percent-typed fields
        # by /100 here, the single read point — matching SF everywhere the field
        # is used (comparisons, arithmetic, TAN, etc.). Verified empirically:
        # TAN(RenewalUpliftRate) fires in SF at 110 (110/100=1.1) but not 1.1.
        if v is not None:
            ft = record.get('_field_types')
            if ft and ft.get(node.name) == 'percent':
                num = _try_to_num(v)
                if num is not None:
                    return num / 100
        return v
    if isinstance(node, UnaryOp):
        val = evaluate(node.operand, record, is_new)
        if node.op == '!':
            return _3vl_not(val)
        if node.op == '-':
            return -(val or 0)
    if isinstance(node, BinOp):
        if node.op == '&&':
            return _3vl_and(evaluate(node.left, record, is_new),
                            evaluate(node.right, record, is_new))
        if node.op == '||':
            return _3vl_or(evaluate(node.left, record, is_new),
                           evaluate(node.right, record, is_new))
        left = evaluate(node.left, record, is_new)
        right = evaluate(node.right, record, is_new)
        if node.op == '=':
            if (left is None and right == "") or (right is None and left == ""):
                return True
            return left == right
        if node.op == '!=':
            return left != right
        # Numeric comparison + arithmetic. Salesforce propagates blank under
        # BlankAsBlank: a blank operand makes a comparison false and an
        # arithmetic result blank (null). _try_to_num returns None for a genuine
        # blank but 0 for a real zero ("$0.00"), so real zeros still compute
        # while nulls propagate — unlike _to_num, which coerces both to 0.
        if node.op in ('<', '>', '<=', '>=', '+', '-', '*', '/', '^'):
            ln = _try_to_num(left)
            rn = _try_to_num(right)
            if ln is None or rn is None:
                # Date/datetime comparison (e.g. EndDate < StartDate). Numbers
                # don't parse as dates and vice versa, so this only engages when
                # both operands are dates and neither is numeric. Arithmetic ops
                # don't get a date path — adding to a date isn't meaningful here.
                if node.op in ('<', '>', '<=', '>='):
                    ld, rd = _try_to_date(left), _try_to_date(right)
                    if ld is not None and rd is not None:
                        ln, rn = ld, rd
                    else:
                        return False   # blank or incomparable operand
                else:
                    return None        # arithmetic on a blank → blank
            if node.op == '<':
                return ln < rn
            if node.op == '>':
                return ln > rn
            if node.op == '<=':
                return ln <= rn
            if node.op == '>=':
                return ln >= rn
            if node.op == '+':
                return ln + rn
            if node.op == '-':
                return ln - rn
            if node.op == '*':
                return ln * rn
            if node.op == '/':
                return ln / rn if rn else 0
            if node.op == '^':
                return ln ** rn
        if node.op == '&':
            return str(left or '') + str(right or '')
    if isinstance(node, FuncCall):
        n = node.name
        a = node.args
        if n == 'ISNEW':
            return is_new
        if n == 'ISPICKVAL':
            return evaluate(a[0], record, is_new) == evaluate(a[1], record, is_new)
        if n == 'TEXT':
            v = evaluate(a[0], record, is_new)
            if v is None:
                return None
            # SF's TEXT() drops the leading zero for magnitudes below 1:
            # 0.0001 → ".0001", -0.25 → "-.25". Python's str() keeps it.
            num = _try_to_num(v)
            if num is not None and -1 < num < 1 and num != 0:
                s = str(num)
                if s.startswith('0.'):
                    return '.' + s[2:]
                if s.startswith('-0.'):
                    return '-.' + s[3:]
                return s
            return str(v)
        if n == 'IF':
            return evaluate(a[1], record, is_new) if evaluate(a[0], record, is_new) else evaluate(a[2], record, is_new)
        if n == 'AND':
            return _3vl_all(evaluate(x, record, is_new) for x in a)
        if n == 'OR':
            return _3vl_any(evaluate(x, record, is_new) for x in a)
        if n == 'NOT':
            return _3vl_not(evaluate(a[0], record, is_new))
        if n == 'CASE':
            v = evaluate(a[0], record, is_new)
            i = 1
            while i < len(a) - 1:
                if evaluate(a[i], record, is_new) == v:
                    return evaluate(a[i + 1], record, is_new)
                i += 2
            return evaluate(a[-1], record, is_new)
        if n == 'ISBLANK':
            v = evaluate(a[0], record, is_new)
            return v is None or v == ''
        if n == 'ISNULL':
            # SF: ISNULL is strict-null and, for TEXT fields, ALWAYS false
            # ("text fields are never null" — use ISBLANK for text). ISBLANK,
            # above, is the null-or-empty check. Conflating them made ISNULL
            # report blank text as null, disagreeing with SF.
            if isinstance(a[0], FieldRef):
                ft = record.get('_field_types')
                if ft and ft.get(a[0].name) in _TEXT_TYPES:
                    return False
            return evaluate(a[0], record, is_new) is None
        if n == 'LEN':
            v = evaluate(a[0], record, is_new)
            return len(str(v)) if v is not None else 0
        if n == 'BEGINS':
            return str(evaluate(a[0], record, is_new) or '').startswith(str(evaluate(a[1], record, is_new) or ''))
        if n == 'CONTAINS':
            return str(evaluate(a[1], record, is_new) or '') in str(evaluate(a[0], record, is_new) or '')
        if n == 'BLANKVALUE':
            v = evaluate(a[0], record, is_new)
            return evaluate(a[1], record, is_new) if v is None or v == '' else v
        if n == 'NULLVALUE':
            # SF semantics: NULLVALUE substitutes only on strict null for
            # numeric/date/lookup fields. For TEXT fields, SF docs state
            # "text fields are never null" — NULLVALUE is effectively a no-op
            # and returns the value as-is (empty text reads as ""). Detect
            # via the cached field types when the arg is a direct FieldRef;
            # fall back to substitute-on-None when type is unknown.
            v = evaluate(a[0], record, is_new)
            if isinstance(a[0], FieldRef):
                ft = record.get('_field_types')
                if ft and ft.get(a[0].name) in _TEXT_TYPES:
                    return v if v is not None else ""
            return evaluate(a[1], record, is_new) if v is None else v
        if n == 'REGEX':
            return bool(re.match(str(evaluate(a[1], record, is_new)), str(evaluate(a[0], record, is_new) or '')))

        # ── Math functions ──
        if n == 'ABS':
            v = evaluate(a[0], record, is_new)
            return abs(v) if v is not None else None
        if n == 'CEILING':
            v = evaluate(a[0], record, is_new)
            return math.ceil(v) if v is not None else None
        if n == 'FLOOR':
            v = evaluate(a[0], record, is_new)
            return math.floor(v) if v is not None else None
        if n == 'ROUND':
            v = evaluate(a[0], record, is_new)
            d = int(evaluate(a[1], record, is_new) or 0)
            return round(v, d) if v is not None else None
        if n == 'MOD':
            num = evaluate(a[0], record, is_new)
            div = evaluate(a[1], record, is_new)
            if num is None or not div:
                return None
            return num - int(num / div) * div
        if n == 'SQRT':
            v = evaluate(a[0], record, is_new)
            return math.sqrt(v) if v is not None and v >= 0 else None
        if n in ('MAX', 'MIN'):
            # SF propagates blank: any blank argument makes the result blank
            # (BlankAsBlank). Don't filter Nones out — a single blank poisons it.
            vals = [evaluate(x, record, is_new) for x in a]
            if any(v is None for v in vals):
                return None
            return max(vals) if n == 'MAX' else min(vals)
        if n == 'LN':
            v = evaluate(a[0], record, is_new)
            return math.log(v) if v is not None and v > 0 else None
        if n == 'LOG':
            v = evaluate(a[0], record, is_new)
            return math.log10(v) if v is not None and v > 0 else None
        if n == 'EXP':
            v = evaluate(a[0], record, is_new)
            return math.exp(v) if v is not None else None
        if n == 'TRUNC':
            v = evaluate(a[0], record, is_new)
            if v is None:
                return None
            d = int(evaluate(a[1], record, is_new) or 0) if len(a) > 1 else 0
            mult = 10 ** d
            return math.trunc(v * mult) / mult
        if n == 'VALUE':
            v = evaluate(a[0], record, is_new)
            if v is None or v == '':
                return None
            try:
                s = str(v).strip()
                return float(s) if '.' in s else int(s)
            except (ValueError, TypeError):
                return None
        if n == 'PI':
            return math.pi
        if n in ('ACOS', 'ASIN', 'ATAN', 'COS', 'SIN', 'TAN'):
            v = evaluate(a[0], record, is_new)
            if v is None:
                return None
            fn = {
                'ACOS': math.acos, 'ASIN': math.asin, 'ATAN': math.atan,
                'COS': math.cos, 'SIN': math.sin, 'TAN': math.tan,
            }[n]
            try:
                return fn(v)
            except ValueError:
                return None

        # ── Date / time functions ──
        # Most accept a date or datetime; _try_to_date parses ISO, datetime,
        # and the US display format the DOM scraper surfaces. None → None.
        if n == 'TODAY':
            return date.today()
        if n == 'NOW':
            return datetime.now()
        if n in ('YEAR', 'MONTH', 'DAY', 'WEEKDAY', 'HOUR', 'MINUTE', 'SECOND'):
            d = _try_to_date(evaluate(a[0], record, is_new))
            if d is None:
                return None
            if n == 'YEAR':    return d.year
            if n == 'MONTH':   return d.month
            if n == 'DAY':     return d.day
            if n == 'WEEKDAY':
                # SF: Sun=1, Mon=2, ..., Sat=7. Python: Mon=0, ..., Sun=6.
                return (d.weekday() + 1) % 7 + 1
            if n == 'HOUR':    return d.hour
            if n == 'MINUTE':  return d.minute
            if n == 'SECOND':  return d.second
        if n == 'DATE':
            return date(int(evaluate(a[0], record, is_new)),
                        int(evaluate(a[1], record, is_new)),
                        int(evaluate(a[2], record, is_new)))
        if n == 'DATEVALUE':
            d = _try_to_date(evaluate(a[0], record, is_new))
            if d is None:
                return None
            # SF DATEVALUE returns a date (strips the time portion).
            return date(d.year, d.month, d.day)
        if n == 'DATETIMEVALUE':
            return _try_to_date(evaluate(a[0], record, is_new))
        if n == 'ADDMONTHS':
            d = _try_to_date(evaluate(a[0], record, is_new))
            if d is None:
                return None
            nm = int(evaluate(a[1], record, is_new) or 0)
            total = d.month - 1 + nm
            new_year = d.year + total // 12
            new_month = total % 12 + 1
            target_last = calendar.monthrange(new_year, new_month)[1]
            source_last = calendar.monthrange(d.year, d.month)[1]
            # SF: when the source is the LAST DAY of its month, promote to the
            # last day of the target (Feb 29 + 1 → Mar 31, not Mar 29). When
            # not last-day, clip if the source day doesn't exist in the target
            # (Jan 31 + 1 → Feb 28).
            new_day = target_last if d.day == source_last else min(d.day, target_last)
            if isinstance(d, datetime):
                return datetime(new_year, new_month, new_day, d.hour, d.minute, d.second)
            return date(new_year, new_month, new_day)

        # ── Text functions ──
        if n == 'LEFT':
            s = str(evaluate(a[0], record, is_new) or '')
            nchars = int(evaluate(a[1], record, is_new) or 0)
            return s[:max(0, nchars)]
        if n == 'RIGHT':
            s = str(evaluate(a[0], record, is_new) or '')
            nchars = int(evaluate(a[1], record, is_new) or 0)
            return s[-nchars:] if nchars > 0 else ''
        if n == 'MID':
            s = str(evaluate(a[0], record, is_new) or '')
            start = int(evaluate(a[1], record, is_new) or 1)
            nchars = int(evaluate(a[2], record, is_new) or 0)
            start = max(1, start)
            return s[start - 1:start - 1 + max(0, nchars)]
        if n == 'TRIM':
            v = evaluate(a[0], record, is_new)
            return str(v).strip() if v is not None else ''
        if n == 'UPPER':
            v = evaluate(a[0], record, is_new)
            return str(v).upper() if v is not None else ''
        if n == 'LOWER':
            v = evaluate(a[0], record, is_new)
            return str(v).lower() if v is not None else ''
        if n == 'SUBSTITUTE':
            v = evaluate(a[0], record, is_new)
            if v is None:
                return None
            s = str(v)
            old = str(evaluate(a[1], record, is_new) or '')
            new = str(evaluate(a[2], record, is_new) or '')
            return s.replace(old, new) if old else s
        if n == 'FIND':
            needle = str(evaluate(a[0], record, is_new) or '')
            hay = str(evaluate(a[1], record, is_new) or '')
            start = int(evaluate(a[2], record, is_new) or 1) if len(a) > 2 else 1
            idx = hay.find(needle, max(0, start - 1))
            return idx + 1 if idx >= 0 else 0
        if n == 'INCLUDES':
            field_val = evaluate(a[0], record, is_new)
            lit = str(evaluate(a[1], record, is_new) or '')
            if field_val is None:
                return False
            return lit in [v.strip() for v in str(field_val).split(';')]
        if n == 'ISNUMBER':
            v = evaluate(a[0], record, is_new)
            if v is None or v == '':
                return False
            try:
                float(str(v).strip())
                return True
            except (ValueError, TypeError):
                return False
        if n == 'RPAD':
            raw = evaluate(a[0], record, is_new)
            if raw is None or raw == '':   # SF treats empty text as blank → blank out
                return None
            s = str(raw)
            length = int(evaluate(a[1], record, is_new) or 0)
            pad = str(evaluate(a[2], record, is_new) or ' ') if len(a) > 2 else ' '
            if not pad:
                pad = ' '
            if len(s) >= length:
                return s[:length]
            return (s + pad * ((length - len(s)) // len(pad) + 1))[:length]
        if n == 'LPAD':
            raw = evaluate(a[0], record, is_new)
            if raw is None or raw == '':   # SF treats empty text as blank → blank out
                return None
            s = str(raw)
            length = int(evaluate(a[1], record, is_new) or 0)
            pad = str(evaluate(a[2], record, is_new) or ' ') if len(a) > 2 else ' '
            if not pad:
                pad = ' '
            if len(s) >= length:
                return s[:length]
            return (pad * ((length - len(s)) // len(pad) + 1) + s)[-length:]
        if n == 'REVERSE':
            raw = evaluate(a[0], record, is_new)
            if raw is None:
                return None
            return str(raw)[::-1]
        if n == 'BR':
            return '\n'
        if n == 'CASESAFEID':
            return evaluate(a[0], record, is_new)

        # ── Logical / informational functions ──
        if n == 'ISCHANGED':
            if not isinstance(a[0], FieldRef) or '_prior' not in record:
                return False
            name = a[0].name
            return not _values_equivalent(record['_prior'].get(name), record.get(name))
        if n == 'PRIORVALUE':
            if not isinstance(a[0], FieldRef):
                return None
            prior = record.get('_prior', {})
            return prior.get(a[0].name, record.get(a[0].name))

        raise ValueError(f"Unknown function: {n}")
    raise ValueError(f"Unknown node: {type(node)}")
