"""Lex a Salesforce formula string into a list of Token objects.

`$IDENT(.IDENT)+` tokens are surfaced as `GLOBAL_REF` carrying the tuple of
path segments — the parser turns them into GlobalRef AST nodes, resolved
against record['_globals'] at evaluation time (never against the record dict).
"""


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
