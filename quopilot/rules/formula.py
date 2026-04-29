"""
Salesforce validation rule formula engine.

Tokenizes, parses, evaluates, and describes Salesforce formula expressions.
Also fetches validation rule definitions from GitHub repos or the Tooling API.

Usage:
    python -m quopilot.rules.formula <record_json_file> <github_repo_url>
"""

import math
import re
import sys
import json
import xml.etree.ElementTree as ET
import requests


# ── Tokenizer ──

class Token:
    def __init__(self, kind, value):
        self.kind = kind
        self.value = value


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
            tokens.append(Token('STRING', formula[i+1:j]))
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

def evaluate(node, record, is_new=True):
    """Recursively evaluate an AST node against a Salesforce record dict."""
    if isinstance(node, Literal):
        return node.value
    if isinstance(node, FieldRef):
        return record.get(node.name)
    if isinstance(node, UnaryOp):
        val = evaluate(node.operand, record, is_new)
        if node.op == '!':
            return not val
        if node.op == '-':
            return -(val or 0)
    if isinstance(node, BinOp):
        if node.op == '&&':
            return bool(evaluate(node.left, record, is_new) and evaluate(node.right, record, is_new))
        if node.op == '||':
            return bool(evaluate(node.left, record, is_new) or evaluate(node.right, record, is_new))
        left = evaluate(node.left, record, is_new)
        right = evaluate(node.right, record, is_new)
        if node.op == '=':
            return left == right
        if node.op == '!=':
            return left != right
        if node.op == '<':
            return (left or 0) < (right or 0)
        if node.op == '>':
            return (left or 0) > (right or 0)
        if node.op == '<=':
            return (left or 0) <= (right or 0)
        if node.op == '>=':
            return (left or 0) >= (right or 0)
        if node.op == '+':
            return (left or 0) + (right or 0)
        if node.op == '-':
            return (left or 0) - (right or 0)
        if node.op == '*':
            return (left or 0) * (right or 0)
        if node.op == '/':
            return (left or 0) / (right or 1)
        if node.op == '^':
            return (left or 0) ** (right or 0)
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
            return str(v) if v is not None else None
        if n == 'IF':
            return evaluate(a[1], record, is_new) if evaluate(a[0], record, is_new) else evaluate(a[2], record, is_new)
        if n == 'AND':
            return all(evaluate(x, record, is_new) for x in a)
        if n == 'OR':
            return any(evaluate(x, record, is_new) for x in a)
        if n == 'NOT':
            return not evaluate(a[0], record, is_new)
        if n == 'CASE':
            v = evaluate(a[0], record, is_new)
            i = 1
            while i < len(a) - 1:
                if evaluate(a[i], record, is_new) == v:
                    return evaluate(a[i + 1], record, is_new)
                i += 2
            return evaluate(a[-1], record, is_new)
        if n in ('ISBLANK', 'ISNULL'):
            v = evaluate(a[0], record, is_new)
            return v is None or v == ''
        if n == 'LEN':
            v = evaluate(a[0], record, is_new)
            return len(str(v)) if v is not None else 0
        if n == 'BEGINS':
            return str(evaluate(a[0], record, is_new) or '').startswith(str(evaluate(a[1], record, is_new) or ''))
        if n == 'CONTAINS':
            return str(evaluate(a[1], record, is_new) or '') in str(evaluate(a[0], record, is_new) or '')
        if n in ('NULLVALUE', 'BLANKVALUE'):
            v = evaluate(a[0], record, is_new)
            return evaluate(a[1], record, is_new) if v is None or v == '' else v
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
        if n == 'MAX':
            vals = [evaluate(x, record, is_new) for x in a]
            vals = [v for v in vals if v is not None]
            return max(vals) if vals else None
        if n == 'MIN':
            vals = [evaluate(x, record, is_new) for x in a]
            vals = [v for v in vals if v is not None]
            return min(vals) if vals else None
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
            s = str(evaluate(a[0], record, is_new) or '')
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
            s = str(evaluate(a[0], record, is_new) or '')
            length = int(evaluate(a[1], record, is_new) or 0)
            pad = str(evaluate(a[2], record, is_new) or ' ') if len(a) > 2 else ' '
            if not pad:
                pad = ' '
            if len(s) >= length:
                return s[:length]
            return (s + pad * ((length - len(s)) // len(pad) + 1))[:length]
        if n == 'LPAD':
            s = str(evaluate(a[0], record, is_new) or '')
            length = int(evaluate(a[1], record, is_new) or 0)
            pad = str(evaluate(a[2], record, is_new) or ' ') if len(a) > 2 else ' '
            if not pad:
                pad = ' '
            if len(s) >= length:
                return s[:length]
            return (pad * ((length - len(s)) // len(pad) + 1) + s)[-length:]
        if n == 'REVERSE':
            s = str(evaluate(a[0], record, is_new) or '')
            return s[::-1]
        if n == 'BR':
            return '\n'
        if n == 'CASESAFEID':
            return evaluate(a[0], record, is_new)

        # ── Logical / informational functions ──
        if n == 'ISCHANGED':
            if not isinstance(a[0], FieldRef):
                return False
            prior = record.get('_prior', {})
            return prior.get(a[0].name) != record.get(a[0].name)
        if n == 'PRIORVALUE':
            if not isinstance(a[0], FieldRef):
                return None
            prior = record.get('_prior', {})
            return prior.get(a[0].name, record.get(a[0].name))

        raise ValueError(f"Unknown function: {n}")
    raise ValueError(f"Unknown node: {type(node)}")


# ── AST helpers ──

def extract_fields(node):
    """Return the set of all field API names referenced in the AST."""
    if isinstance(node, FieldRef):
        return {node.name}
    if isinstance(node, Literal):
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


# ── Plain-English formula description ──

def _humanize_field(name, label_map=None):
    """Return the display label for an API name, using label_map if available."""
    if label_map and name in label_map:
        return label_map[name]
    base = re.sub(r'__[a-zA-Z]+$', '', name)
    return re.sub(r'_+', ' ', base).strip()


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


def describe_formula(node, label_map=None):
    """Walk an AST and return a plain-English description of the condition.

    Args:
        node: An AST node from parse_formula().
        label_map: Optional dict mapping API field names to display labels.
    """
    lm = label_map

    if isinstance(node, Literal):
        if node.value is True:
            return "always"
        if node.value is False:
            return "never"
        if node.value is None:
            return "blank"
        if isinstance(node.value, str):
            return f'"{node.value}"'
        return str(node.value)

    if isinstance(node, FieldRef):
        return _humanize_field(node.name, lm)

    if isinstance(node, UnaryOp):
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
            return f"it is not the case that {describe_formula(a[0], lm)}"

        if n == 'IF':
            cond = describe_formula(a[0], lm)
            then = describe_formula(a[1], lm)
            els = describe_formula(a[2], lm)
            if then == "always" and els == "never":
                return cond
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
            return f"{describe_formula(a[0], lm)} matches the pattern {describe_formula(a[1], lm)}"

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

    rules = []
    for record in resp.json().get("records", []):
        detail_url = (
            f"{instance_url}/services/data/{API_VERSION}"
            f"/tooling/sobjects/ValidationRule/{record['Id']}"
        )
        detail = requests.get(detail_url, headers=headers, timeout=30)
        if detail.status_code != 200:
            continue

        metadata = detail.json().get("Metadata", {})
        formula = metadata.get("errorConditionFormula")
        if formula:
            rules.append({
                "name": record.get("ValidationName", ""),
                "formula": formula.strip(),
                "error_message": metadata.get("errorMessage", record.get("ErrorMessage", "")),
            })

    return rules


# ── Main function ──

def explain_validation_errors(record, rules, is_new=True, label_map=None):
    """
    Evaluate validation rules for the record's object type and return
    a string explaining any failures with suggested fixes.

    Args:
        record: Salesforce record dict (must include attributes.type).
        rules: List of rule dicts with 'name', 'formula', 'error_message'.
        is_new: Whether the record is being created (affects ISNEW()).

    Returns:
        A string describing each validation error and how to fix it.
    """
    object_type = record.get('attributes', {}).get('type')
    if not object_type:
        return "Error: Record is missing attributes.type — cannot determine object type."
    if not rules:
        return f"No active validation rules found for {object_type}."

    failures = []
    for rule in rules:
        try:
            ast = parse_formula(rule['formula'])
            if evaluate(ast, record, is_new):
                failures.append({
                    'rule': rule,
                    'fields': extract_fields(ast),
                    'conditions': flatten_and(ast),
                })
        except Exception as e:
            failures.append({
                'rule': rule,
                'fields': set(),
                'conditions': [],
                'parse_error': str(e),
            })

    if not failures:
        return f"No validation errors. All {len(rules)} active rule(s) passed."

    parts = []
    for f in failures:
        rule = f['rule']
        lines = [f"VALIDATION ERROR: {rule['name']}"]
        description = describe_rule(rule['formula'], label_map) or rule['error_message']
        lines.append(f"  {description}")

        if 'parse_error' in f:
            lines.append(f"  (Could not evaluate formula: {f['parse_error']})")
            lines.append(f"  Formula: {rule['formula']}")
        else:
            field_values = {
                field: record.get(field)
                for field in f['fields']
                if field in record
            }

            if field_values:
                lines.append("  Fields involved:")
                for field, val in field_values.items():
                    lines.append(f"    {field} = {json.dumps(val)}")

            seen = set()
            suggestions = []
            for cond in f['conditions']:
                for field in extract_fields(cond):
                    val = record.get(field)
                    if val is not None and field not in seen:
                        seen.add(field)
                        suggestions.append(
                            f"Change {field} from {json.dumps(val)} to a different value"
                        )

            if suggestions:
                lines.append("  Suggested fix (change any one):")
                for s in suggestions:
                    lines.append(f"    - {s}")

        parts.append('\n'.join(lines))

    return '\n\n'.join(parts)


def get_validation_error_details(record, rules, is_new=True, label_map=None):
    """Return structured validation error data for UI rendering.

    Returns:
        List of dicts, each with 'rule', 'message', and 'fields' (list of
        per-field dicts with 'api_name', 'value', 'suggestion').
    """
    object_type = record.get('attributes', {}).get('type')
    if not object_type:
        return []
    results = []

    for rule in rules:
        try:
            ast = parse_formula(rule['formula'])
            if not evaluate(ast, record, is_new):
                continue
        except Exception:
            continue

        conditions = flatten_and(ast)
        seen = set()
        fields = []
        for cond in conditions:
            for field_name in extract_fields(cond):
                val = record.get(field_name)
                if val is not None and field_name not in seen:
                    seen.add(field_name)
                    fields.append({
                        'api_name': field_name,
                        'value': val,
                        'suggestion': f'Change from {json.dumps(val)} to a different value',
                    })

        description = describe_rule(rule['formula'], label_map) or rule['error_message']
        results.append({
            'rule': rule['name'],
            'message': description,
            'fields': fields,
        })

    return results


if __name__ == '__main__':
    if len(sys.argv) < 3:
        print(f"Usage: python {sys.argv[0]} <record.json> <github_repo_url>")
        print(f"       python {sys.argv[0]} - <github_repo_url>  (read from stdin)")
        sys.exit(1)

    source = sys.argv[1]
    if source == '-':
        record = json.load(sys.stdin)
    else:
        with open(source) as f:
            record = json.load(f)

    object_type = record.get('attributes', {}).get('type')
    from quopilot import config
    token = getattr(config, 'GITHUB_TOKEN', None)
    rules = fetch_validation_rules(sys.argv[2], object_type, token)
    print(explain_validation_errors(record, rules))
