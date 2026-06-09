"""
Salesforce validation rule formula engine.

Tokenizes, parses, evaluates, and describes Salesforce formula expressions.
Also fetches validation rule definitions from GitHub repos or the Tooling API.

Usage:
    python -m quopilot.rules.formula <record_json_file> <github_repo_url>

A sample record_json_file lives at examples/record.json.
"""

import hashlib
import json
import logging
import math
import re
import xml.etree.ElementTree as ET
from datetime import date, datetime

import requests

log = logging.getLogger("quopilot.rules.formula")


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


# ── Tokenizer ──

class Token:
    def __init__(self, kind, value):
        self.kind = kind
        self.value = value


def _unescape_string(raw):
    """Resolve Salesforce string-literal escapes: \\" → ", \\' → ', \\\\ → \\.
    The tokenizer captures the raw slice between quotes (skipping escapes so they
    don't terminate the string early), but without this the backslashes survive
    into the literal value — so `"\\"verbatim\\""` would compare as the literal
    \\"verbatim\\" instead of "verbatim", and CONTAINS/comparisons silently
    diverge from Salesforce. Unknown escapes (\\n etc., which SF formulas don't
    use) are left as-is."""
    out = []
    k = 0
    while k < len(raw):
        if raw[k] == '\\' and k + 1 < len(raw) and raw[k + 1] in ('"', "'", '\\'):
            out.append(raw[k + 1])
            k += 2
        else:
            out.append(raw[k])
            k += 1
    return ''.join(out)


def tokenize(formula):
    """Lex a Salesforce formula string into a list of Token objects."""
    tokens = []
    i = 0
    while i < len(formula):
        if formula[i].isspace():
            i += 1
            continue
        if i + 1 < len(formula) and formula[i:i+2] in ('&&', '||', '<=', '>=', '!=', '<>', '=='):
            tokens.append(Token('OP', formula[i:i+2]))
            i += 2
            continue
        if formula[i] in '=<>+-*/&!^':
            tokens.append(Token('OP', formula[i]))
            i += 1
            continue
        if formula[i] == '(':
            tokens.append(Token('LPAREN', '('))
            i += 1
            continue
        if formula[i] == ')':
            tokens.append(Token('RPAREN', ')'))
            i += 1
            continue
        if formula[i] == ',':
            tokens.append(Token('COMMA', ','))
            i += 1
            continue
        if formula[i] in ('"', "'"):
            quote = formula[i]
            j = i + 1
            while j < len(formula) and formula[j] != quote:
                if formula[j] == '\\':
                    j += 1
                j += 1
            tokens.append(Token('STRING', _unescape_string(formula[i+1:j])))
            i = j + 1
            continue
        if formula[i].isdigit() or (formula[i] == '.' and i + 1 < len(formula) and formula[i+1].isdigit()):
            j = i
            while j < len(formula) and (formula[j].isdigit() or formula[j] == '.'):
                j += 1
            tokens.append(Token('NUMBER', formula[i:j]))
            i = j
            continue
        if formula[i].isalpha() or formula[i] == '_':
            j = i
            while j < len(formula) and (formula[j].isalnum() or formula[j] == '_'):
                j += 1
            word = formula[i:j]
            upper = word.upper()
            if upper in ('TRUE', 'FALSE'):
                tokens.append(Token('BOOL', upper))
            elif upper == 'NULL':
                tokens.append(Token('NULL', upper))
            else:
                tokens.append(Token('IDENT', word))
            i = j
            continue
        # $-reference: $Family.Segment(.Segment)+ — e.g. $Setup.Bypass__c.X,
        # $User.ProfileId, $Permission.ModifyAllData. Lexed as a single
        # GLOBAL_REF token carrying the tuple of path segments; resolved
        # against record['_globals'] at evaluation time (never the record
        # dict, never SOQL'd as a record field).
        if formula[i] == '$':
            j = i + 1
            if j >= len(formula) or not (formula[j].isalpha() or formula[j] == '_'):
                raise ValueError(f"Expected identifier after '$' at position {i}")
            segments = []
            while j < len(formula) and (formula[j].isalpha() or formula[j] == '_'):
                start = j
                while j < len(formula) and (formula[j].isalnum() or formula[j] == '_'):
                    j += 1
                segments.append(formula[start:j])
                if j < len(formula) and formula[j] == '.':
                    j += 1
                    continue
                break
            tokens.append(Token('GLOBAL_REF', tuple(segments)))
            i = j
            continue
        raise ValueError(f"Unexpected character: {formula[i]!r}")
    tokens.append(Token('EOF', None))
    return tokens


# ── AST ──

class Literal:
    def __init__(self, value):
        self.value = value

class FieldRef:
    def __init__(self, name):
        self.name = name

class GlobalRef:
    """A Salesforce $-reference like $Setup.Bypass__c.Bypass_Validation__c or
    $User.ProfileId. Distinct from FieldRef because it resolves from
    record['_globals'] (an externally hydrated nested dict) rather than the
    record itself, and is omitted from record-field walks like extract_fields."""
    def __init__(self, path):
        self.path = path  # tuple[str, ...]

class FuncCall:
    def __init__(self, name, args):
        self.name = name
        self.args = args

class BinOp:
    def __init__(self, op, left, right):
        self.op = op
        self.left = left
        self.right = right

class UnaryOp:
    def __init__(self, op, operand):
        self.op = op
        self.operand = operand


# ── Parser ──

class Parser:
    def __init__(self, tokens):
        self.tokens = tokens
        self.pos = 0

    def peek(self):
        return self.tokens[self.pos]

    def consume(self, kind=None):
        tok = self.tokens[self.pos]
        if kind and tok.kind != kind:
            raise ValueError(f"Expected {kind}, got {tok.kind}")
        self.pos += 1
        return tok

    def parse(self):
        return self.or_expr()

    def or_expr(self):
        left = self.and_expr()
        while self.peek().kind == 'OP' and self.peek().value == '||':
            self.consume()
            left = BinOp('||', left, self.and_expr())
        return left

    def and_expr(self):
        left = self.eq_expr()
        while self.peek().kind == 'OP' and self.peek().value == '&&':
            self.consume()
            left = BinOp('&&', left, self.eq_expr())
        return left

    def eq_expr(self):
        left = self.cmp_expr()
        while self.peek().kind == 'OP' and self.peek().value in ('=', '==', '!=', '<>'):
            op = self.consume().value
            if op == '<>':
                op = '!='
            elif op == '==':
                op = '='
            left = BinOp(op, left, self.cmp_expr())
        return left

    def cmp_expr(self):
        left = self.add_expr()
        while self.peek().kind == 'OP' and self.peek().value in ('<', '>', '<=', '>='):
            op = self.consume().value
            left = BinOp(op, left, self.add_expr())
        return left

    def add_expr(self):
        left = self.mul_expr()
        while self.peek().kind == 'OP' and self.peek().value in ('+', '-', '&'):
            op = self.consume().value
            left = BinOp(op, left, self.mul_expr())
        return left

    def mul_expr(self):
        left = self.pow_expr()
        while self.peek().kind == 'OP' and self.peek().value in ('*', '/'):
            op = self.consume().value
            left = BinOp(op, left, self.pow_expr())
        return left

    def pow_expr(self):
        left = self.unary()
        if self.peek().kind == 'OP' and self.peek().value == '^':
            self.consume()
            return BinOp('^', left, self.pow_expr())
        return left

    def unary(self):
        if self.peek().kind == 'OP' and self.peek().value == '!':
            self.consume()
            return UnaryOp('!', self.unary())
        if self.peek().kind == 'OP' and self.peek().value == '-':
            self.consume()
            return UnaryOp('-', self.unary())
        return self.primary()

    def primary(self):
        tok = self.peek()
        if tok.kind == 'NUMBER':
            self.consume()
            return Literal(float(tok.value) if '.' in tok.value else int(tok.value))
        if tok.kind == 'STRING':
            self.consume()
            return Literal(tok.value)
        if tok.kind == 'BOOL':
            self.consume()
            return Literal(tok.value == 'TRUE')
        if tok.kind == 'NULL':
            self.consume()
            return Literal(None)
        if tok.kind == 'GLOBAL_REF':
            self.consume()
            return GlobalRef(tok.value)
        if tok.kind == 'LPAREN':
            self.consume()
            node = self.or_expr()
            self.consume('RPAREN')
            return node
        if tok.kind == 'IDENT':
            self.consume()
            if self.peek().kind == 'LPAREN':
                self.consume()
                args = []
                if self.peek().kind != 'RPAREN':
                    args.append(self.or_expr())
                    while self.peek().kind == 'COMMA':
                        self.consume()
                        args.append(self.or_expr())
                self.consume('RPAREN')
                return FuncCall(tok.value.upper(), args)
            return FieldRef(tok.value)
        raise ValueError(f"Unexpected token: {tok.kind} {tok.value!r}")


def parse_formula(formula):
    """Parse a Salesforce formula string into an AST."""
    return Parser(tokenize(formula)).parse()


# ── Evaluator ──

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


# ── AST helpers ──

def extract_fields(node):
    """Return the set of all field API names referenced in the AST.

    GlobalRef paths ($Setup.X.Y etc.) are intentionally excluded — they don't
    live on the record and must not be added to hydration sets, or the prior/
    formula field indexes would push them into SOQL fetches and fail."""
    if isinstance(node, FieldRef):
        return {node.name}
    if isinstance(node, (Literal, GlobalRef)):
        return set()
    if isinstance(node, UnaryOp):
        return extract_fields(node.operand)
    if isinstance(node, BinOp):
        return extract_fields(node.left) | extract_fields(node.right)
    if isinstance(node, FuncCall):
        result = set()
        for arg in node.args:
            result |= extract_fields(arg)
        return result
    return set()


def extract_global_refs(node):
    """Return the set of GlobalRef path tuples referenced in the AST.

    Counterpart to extract_fields, scoped to $-references. Future request-time
    hydration will read this index to decide which $Setup / $User / etc.
    values to fetch."""
    if isinstance(node, GlobalRef):
        return {node.path}
    if isinstance(node, (Literal, FieldRef)):
        return set()
    if isinstance(node, UnaryOp):
        return extract_global_refs(node.operand)
    if isinstance(node, BinOp):
        return extract_global_refs(node.left) | extract_global_refs(node.right)
    if isinstance(node, FuncCall):
        result = set()
        for arg in node.args:
            result |= extract_global_refs(arg)
        return result
    return set()


def extract_prior_value_fields(node):
    """Return the set of field API names referenced by PRIORVALUE() or ISCHANGED().

    These are the fields that need their persisted (prior) values fetched from
    Salesforce before the formula can be evaluated correctly.
    """
    if isinstance(node, FuncCall):
        result = set()
        if node.name in ('PRIORVALUE', 'ISCHANGED') and node.args and isinstance(node.args[0], FieldRef):
            result.add(node.args[0].name)
        for arg in node.args:
            result |= extract_prior_value_fields(arg)
        return result
    if isinstance(node, BinOp):
        return extract_prior_value_fields(node.left) | extract_prior_value_fields(node.right)
    if isinstance(node, UnaryOp):
        return extract_prior_value_fields(node.operand)
    return set()


def flatten_and(node):
    """Flatten nested AND/&& chains into a list of individual conditions."""
    if isinstance(node, BinOp) and node.op == '&&':
        return flatten_and(node.left) + flatten_and(node.right)
    if isinstance(node, FuncCall) and node.name == 'AND':
        result = []
        for a in node.args:
            result.extend(flatten_and(a))
        return result
    if isinstance(node, FuncCall) and node.name == 'IF' and len(node.args) == 3:
        if (isinstance(node.args[1], Literal) and node.args[1].value is True
                and isinstance(node.args[2], Literal) and node.args[2].value is False):
            return flatten_and(node.args[0])
    return [node]


def flatten_or(node):
    """Flatten nested OR/|| chains into a list of individual branches."""
    if isinstance(node, BinOp) and node.op == '||':
        return flatten_or(node.left) + flatten_or(node.right)
    if isinstance(node, FuncCall) and node.name == 'OR':
        result = []
        for arg in node.args:
            result.extend(flatten_or(arg))
        return result
    return [node]


# ── Plain-English formula description ──

_CHARSETS = [
    ('[A-Z0-9]',   'uppercase letters or digits'),
    ('[A-Za-z0-9]','letters or digits'),
    ('[a-zA-Z0-9]','letters or digits'),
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


_INADEQUATE_FUNCS = {
    'ISCHANGED', 'PRIORVALUE', 'ISNEW',
    'NULLVALUE', 'BLANKVALUE',
    'ABS', 'MAX', 'MIN', 'CEILING', 'FLOOR', 'ROUND', 'SQRT', 'LOG', 'LN',
}
_LEAKED_TERMS = {'PRIORVALUE', 'ISCHANGED', 'NULLVALUE', 'BLANKVALUE', 'CASESAFEID', '__c'}

_llm_cache: dict[str, dict] = {}
_LLM_CACHE_MAX = 512


def _contains_func(node, names):
    """Return True if the AST subtree contains any FuncCall with a name in names."""
    if isinstance(node, FuncCall):
        if node.name in names:
            return True
        return any(_contains_func(a, names) for a in node.args)
    if isinstance(node, BinOp):
        return _contains_func(node.left, names) or _contains_func(node.right, names)
    if isinstance(node, UnaryOp):
        return _contains_func(node.operand, names)
    return False


def _ast_depth(node, _d=0):
    """Return the maximum nesting depth of the AST."""
    if isinstance(node, (Literal, FieldRef)):
        return _d
    if isinstance(node, UnaryOp):
        return _ast_depth(node.operand, _d + 1)
    if isinstance(node, BinOp):
        return max(_ast_depth(node.left, _d + 1), _ast_depth(node.right, _d + 1))
    if isinstance(node, FuncCall):
        if not node.args:
            return _d
        return max(_ast_depth(a, _d + 1) for a in node.args)
    return _d


def _condition_count(node):
    """Count the number of leaf conditions (non-logical nodes) in the AST."""
    if isinstance(node, (Literal, FieldRef)):
        return 1
    if isinstance(node, UnaryOp):
        return _condition_count(node.operand)
    if isinstance(node, BinOp):
        if node.op in ('&&', '||'):
            return _condition_count(node.left) + _condition_count(node.right)
        return 1
    if isinstance(node, FuncCall):
        if node.name in ('AND', 'OR', 'NOT', 'IF'):
            return sum(_condition_count(a) for a in node.args)
        return 1
    return 1


def _is_adequate(description, branch_node, fixes):
    """Return False if the non-LLM explanation is too weak to show the user."""
    if _contains_func(branch_node, _INADEQUATE_FUNCS):
        return False
    if _ast_depth(branch_node) > 2:
        return False
    if any(term in description for term in _LEAKED_TERMS):
        return False
    if not fixes and _condition_count(branch_node) > 1:
        return False
    return True


def _llm_explain_branch(description, branch_node, record, label_map, org_id=None):
    """Call Claude to rewrite an inadequate branch explanation.

    Returns {description, fix, target_field} or None. `target_field` is the
    API name of the single field the user should change to apply the fix —
    needed because the LLM produces one fix sentence per branch (not per
    condition), so the caller has no other way to know which field to wire
    the click handler to. Validated against the branch's actual fields by
    the caller; never trust raw LLM output for control flow.

    Cache layering: in-process _llm_cache (L1) → cache.load_llm_explanation
    (L2: Redis or Mongo, per backend). L1 absorbs same-process repeats; L2
    survives restarts and is shared across workers. Both write on Haiku
    success. Memory backend has no L2 (the L1 dict is sufficient).
    """
    from quopilot import config
    if not config.ANTHROPIC_API_KEY:
        return None

    field_names = sorted(extract_fields(branch_node))
    field_values = {
        (label_map.get(f) or f): record.get(f)
        for f in field_names
    }
    cache_key = hashlib.sha256(
        (description + json.dumps(field_values, sort_keys=True, default=str)).encode()
    ).hexdigest()

    if cache_key in _llm_cache:
        return _llm_cache[cache_key]

    from quopilot.storage import cache as _cache_store
    l2 = _cache_store.load_llm_explanation(cache_key, org_id=org_id)
    if l2 is not None:
        log.debug("LLM explain L2 hit (org=%s, key=%s)", org_id or "global", cache_key[:12])
        _llm_cache[cache_key] = l2
        return l2

    # Show the LLM both the API name (which it must echo back as target_field)
    # and the human label (so it can write a fix that uses the friendly name).
    field_lines = '\n'.join(
        f"  - api_name: {api}, label: {label_map.get(api) or api!r}, "
        f"current value: {json.dumps(record.get(api), default=str)}"
        for api in field_names
    )
    api_name_list = ", ".join(field_names) if field_names else "(none)"

    try:
        from typing import Optional

        import anthropic
        from pydantic import BaseModel

        class _ExplainResult(BaseModel):
            description: str
            fix: str
            # Optional because some branches reference no fields (constant/system
            # conditions); in that case the renderer has nothing to click anyway.
            target_field: Optional[str] = None

        client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
        response = client.messages.parse(
            model="claude-haiku-4-5",
            max_tokens=1024,
            system=(
                "You are a Salesforce validation rule explainer. Convert technical validation "
                "conditions into plain English for non-technical business users. "
                "Populate `description` with one clear sentence explaining why the record failed, "
                "`fix` with one actionable sentence telling the user exactly what to change, "
                "and `target_field` with the API name (one of the api_name values from the field "
                "list provided) of the single field the user should change to apply the fix. "
                "Do not use technical terms like ISCHANGED, PRIORVALUE, NULLVALUE, formula syntax, "
                "or API names ending in __c in `description` or `fix`. Synthesize all conditions "
                "into a single coherent meaning."
            ),
            messages=[{
                "role": "user",
                "content": (
                    f"This validation condition failed:\n\n"
                    f"Technical description: {description}\n\n"
                    f"Field values at time of failure:\n{field_lines}\n\n"
                    f"Valid api_name values for target_field: {api_name_list}\n\n"
                    f"Rewrite as a plain-English explanation and fix for the end user."
                ),
            }],
            output_format=_ExplainResult,
        )
        parsed = response.parsed_output
        if parsed is None:
            log.warning("LLM explain fallback returned no parsed output (stop_reason=%s)",
                        getattr(response, "stop_reason", None))
            return None

        # Validate the LLM's choice against the branch's real fields.
        # Hallucinated or empty target_field → caller's fallback handles it.
        target = parsed.target_field
        if target and target not in field_names:
            log.debug("LLM target_field %r not in branch fields %s — caller will fall back",
                      target, field_names)
            target = None

        result = {
            "description": parsed.description,
            "fix": parsed.fix,
            "target_field": target,
        }
    except Exception as e:
        log.warning("LLM explain fallback failed: %s", e)
        return None

    if len(_llm_cache) >= _LLM_CACHE_MAX:
        _llm_cache.pop(next(iter(_llm_cache)))
    _llm_cache[cache_key] = result

    # Best-effort L2 write — never let a Redis/Mongo blip kill an otherwise
    # successful LLM response. The cost of a missed write is just one extra
    # Haiku call on the next miss across this process.
    try:
        _cache_store.store_llm_explanation(cache_key, result, org_id=org_id)
    except Exception as e:
        log.warning("LLM explain L2 write failed (org=%s): %s", org_id or "global", e)

    return result


def describe_triggered_branches(formula_str, record, is_new=True, label_map=None, org_id=None):
    """Find which top-level OR branches triggered and return targeted descriptions + fixes.

    Returns a list of dicts per triggered branch:
      - index: 1-based position of the branch in flatten_or(ast). The stable
        identity contract — admins aggregate "branch X of rule Y" by index,
        never by description. If the rule's formula is edited and branches
        reordered, the index legitimately changes (it's a different branch now).
      - description: plain-English description (LLM-rewritten when deterministic
        is inadequate). NOT a stable identifier — same branch may be described
        differently across runs (LLM nondeterminism). Snapshot only, for display.
      - fixes: list of fix sentences (alternatives — fixing any one resolves the AND-branch)
      - fields: per-field fix targets — list of {api_name, fix} pairing each fix
        sentence with the field whose value should change. Consumed by
        get_validation_error_details to populate field.suggestion. The renderer
        keys clickability off field.suggestion === fix exact-match, so this
        pairing must be the single source of truth (one AST walk, one
        _fix_for_condition call per condition).
      - source: 'deterministic' if describe_formula was sufficient, 'llm' if
        _llm_explain_branch produced (or returned a cached) rewrite. The renderer
        uses this to gate the feedback UI — only LLM-rewritten branches get
        thumbs because deterministic output isn't subject to model drift.

    org_id flows down to _llm_explain_branch so its L2 cache namespaces per
    tenant. Optional — None falls back to the global namespace.
    """
    try:
        ast = parse_formula(formula_str)
    except Exception:
        return []

    results = []
    # Enumerate the OR-branches in AST order so each gets a stable 1-based index.
    # The index is what we record into error_events.branches[].index; descriptions
    # ride along for display but never for grouping.
    for branch_index, branch in enumerate(flatten_or(ast), start=1):
        try:
            triggered = evaluate(branch, record, is_new)
        except Exception:
            continue
        if not triggered:
            continue

        description = describe_formula(branch, label_map)

        # One walk over the conditions yields both the deduped fix list (for
        # branch.fixes) and the per-field mapping (for branch.fields).
        fixes = []
        seen_fixes = set()
        per_field = []
        seen_field_pairs = set()
        for cond in flatten_and(branch):
            fix = _fix_for_condition(cond, record, label_map)
            if not fix:
                continue
            if fix not in seen_fixes:
                seen_fixes.add(fix)
                fixes.append(fix)
            for fname in extract_fields(cond):
                pair = (fname, fix)
                if pair in seen_field_pairs:
                    continue
                seen_field_pairs.add(pair)
                per_field.append({'api_name': fname, 'fix': fix})

        source = 'deterministic'
        if not _is_adequate(description, branch, fixes):
            llm = _llm_explain_branch(description, branch, record, label_map, org_id=org_id)
            if llm:
                log.info("LLM fallback used for branch: %s", description[:60])
                description = llm['description']
                fixes = [llm['fix']]
                source = 'llm'
                # The LLM produces ONE fix sentence per branch. Pair it with the
                # single API name the LLM picked (validated against the branch's
                # actual fields) so the renderer can wire it to a clickable target.
                # Falls back to the first referenced field if the LLM's choice is
                # invalid or absent — better some target than none.
                branch_fields = list(extract_fields(branch))
                target = llm.get('target_field')
                if target not in branch_fields:
                    target = branch_fields[0] if branch_fields else None
                per_field = (
                    [{'api_name': target, 'fix': llm['fix']}] if target else []
                )

        results.append({
            'index': branch_index,
            'description': description,
            'fixes': fixes,
            'fields': per_field,
            'source': source,
        })

    return results


# ── GitHub fetching ──

def parse_github_url(url):
    """Extract owner, repo, branch, and path from a GitHub URL."""
    url = url.rstrip('/')
    if url.endswith('.git'):
        url = url[:-4]
    m = re.match(r'https://github\.com/([^/]+)/([^/]+)(?:/tree/([^/]+)(?:/(.+))?)?', url)
    if not m:
        raise ValueError(f"Could not parse GitHub URL: {url}")
    return m.group(1), m.group(2), m.group(3) or 'main', m.group(4) or ''


def fetch_validation_rules(github_repo_url, object_type, github_token=None):
    """Fetch active validation rules from a GitHub repo's metadata XML files."""
    owner, repo, branch, path = parse_github_url(github_repo_url)

    if path and path.rstrip('/').endswith('validationRules'):
        rules_path = path
    elif path:
        rules_path = f"{path}/objects/{object_type}/validationRules"
    else:
        rules_path = f"force-app/main/default/objects/{object_type}/validationRules"

    headers = {'Accept': 'application/vnd.github.v3+json'}
    if github_token:
        headers['Authorization'] = f'token {github_token}'

    api_url = f"https://api.github.com/repos/{owner}/{repo}/contents/{rules_path}?ref={branch}"
    resp = requests.get(api_url, headers=headers, timeout=15)

    if resp.status_code == 404:
        return []
    if resp.status_code != 200:
        raise RuntimeError(f"GitHub API error ({resp.status_code}): {resp.text}")

    ns = {'sf': 'http://soap.sforce.com/2006/04/metadata'}
    rules = []

    for item in resp.json():
        if not item['name'].endswith('.validationRule-meta.xml'):
            continue
        file_resp = requests.get(item['download_url'], headers=headers, timeout=15)
        if file_resp.status_code != 200:
            continue

        root = ET.fromstring(file_resp.text)
        active_el = root.find('sf:active', ns)
        if active_el is None or active_el.text != 'true':
            continue

        name_el = root.find('sf:fullName', ns)
        formula_el = root.find('sf:errorConditionFormula', ns)
        message_el = root.find('sf:errorMessage', ns)

        if formula_el is not None and formula_el.text:
            rules.append({
                'name': name_el.text if name_el is not None else item['name'],
                'formula': formula_el.text.strip(),
                'error_message': message_el.text if message_el is not None else '',
            })

    return rules


def fetch_validation_rules_tooling(instance_url, access_token, object_type):
    """Fetch active validation rules from the Salesforce Tooling API.

    The Metadata field (which contains the formula) cannot be bulk-queried,
    so this does a list query first, then fetches each rule individually.
    """
    from quopilot.salesforce.api import API_VERSION

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }

    query = (
        "SELECT Id, ValidationName, ErrorMessage "
        "FROM ValidationRule "
        f"WHERE EntityDefinition.QualifiedApiName = '{object_type}' "
        "AND Active = true"
    )
    list_url = f"{instance_url}/services/data/{API_VERSION}/tooling/query/"
    resp = requests.get(list_url, headers=headers, params={"q": query}, timeout=30)

    if resp.status_code != 200:
        raise RuntimeError(f"Tooling API query failed ({resp.status_code}): {resp.text}")

    listing = resp.json().get("records", [])
    rules = []
    skipped_status = 0
    skipped_no_formula = 0
    for record in listing:
        detail_url = (
            f"{instance_url}/services/data/{API_VERSION}"
            f"/tooling/sobjects/ValidationRule/{record['Id']}"
        )
        detail = requests.get(detail_url, headers=headers, timeout=30)
        if detail.status_code != 200:
            log.warning(
                "Tooling API detail fetch failed for %s rule %s (%s, status=%d): %s",
                object_type, record.get("ValidationName", ""), record["Id"],
                detail.status_code, detail.text[:200],
            )
            skipped_status += 1
            continue

        metadata = detail.json().get("Metadata", {})
        formula = metadata.get("errorConditionFormula")
        if formula:
            rules.append({
                "name": record.get("ValidationName", ""),
                "formula": formula.strip(),
                "error_message": metadata.get("errorMessage", record.get("ErrorMessage", "")),
            })
        else:
            log.warning(
                "Tooling API returned no errorConditionFormula for %s rule %s (%s)",
                object_type, record.get("ValidationName", ""), record["Id"],
            )
            skipped_no_formula += 1

    if listing and not rules:
        log.error(
            "Tooling API listed %d rule(s) for %s but produced 0 cacheable rules "
            "(detail-fetch failures=%d, missing-formula=%d)",
            len(listing), object_type, skipped_status, skipped_no_formula,
        )
    elif skipped_status or skipped_no_formula:
        log.warning(
            "Tooling API sync for %s skipped %d rule(s): %d on detail-fetch, %d on missing formula",
            object_type, skipped_status + skipped_no_formula, skipped_status, skipped_no_formula,
        )

    return rules


# ── Main function ──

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


def get_validation_error_details(record, rules, is_new=True, label_map=None, org_id=None):
    """Return structured validation error data for UI rendering.

    Returns:
        List of dicts, each with 'rule', 'error_message', 'message',
        'triggered_branches', and 'fields' (per-field dicts with 'api_name',
        'value', 'suggestion'). field.suggestion is paired with branches[i].fixes[j]
        via exact-string match; the renderer keys clickability off that pairing.

    org_id is forwarded into describe_triggered_branches so the LLM L2 cache
    is namespaced per tenant.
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
        branches = describe_triggered_branches(rule['formula'], record, is_new, label_map, org_id=org_id)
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
