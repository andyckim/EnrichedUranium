"""Hand-written precedence-climbing parser that turns a token stream into an AST.

Operator precedence (lowest → highest): || → && → = / == / != / <> →
< > <= >= → + - & → * / → ^ → ! - (unary) → primary.
"""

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


def parse_formula(formula):
    """Parse a Salesforce formula string into an AST."""
    return Parser(tokenize(formula)).parse()
