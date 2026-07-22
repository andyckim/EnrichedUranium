"""Hand-written precedence-climbing parser that turns a token stream into an AST.

Operator precedence (lowest → highest): || → && → = / == / != / <> →
< > <= >= → + - & → * / → ^ → ! - (unary) → primary.

`parse_formula` is memoized (see its docstring): the AST it hands back is a
SHARED, process-wide instance and every consumer must treat it as immutable.
"""

from functools import lru_cache

from .ast import BinOp, FieldRef, FuncCall, GlobalRef, Literal, UnaryOp
from .tokenizer import tokenize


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


@lru_cache(maxsize=4096)
def parse_formula(formula):
    """Parse a Salesforce formula string into an AST.

    Memoized per formula string. Parsing is deterministic — the same string
    always yields an equivalent AST — and the same handful of rule formulas is
    re-parsed on every /api/explain and /api/quote-health request (once per rule
    in get_at_risk_details, again in describe_triggered_branches) as well as at
    sync time when the field indexes are built. Caching collapses all of that to
    one parse per distinct formula per process.

    The returned AST is therefore a SHARED instance: callers may only READ it.
    Never assign to a node attribute or mutate `node.args` in place — that would
    leak across requests, rules and orgs. Every consumer in the package
    (evaluator, describer, branches, the ast.py walkers, llm) is read-only; keep
    it that way.

    maxsize bounds the memory (formulas are small strings and their ASTs a few
    dozen nodes); the cache is per-process, so each gunicorn worker keeps its
    own. Parse failures raise as before and are not cached.
    """
    return Parser(tokenize(formula)).parse()
