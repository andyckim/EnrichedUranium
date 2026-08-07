"""AST node classes for parsed Salesforce formulas, plus the AST walkers that
the request pipeline uses to plan hydration (extract_fields / extract_global_refs
/ extract_prior_value_fields) and the OR/AND flatteners that the describer and
branch evaluator rely on.

GlobalRef is intentionally excluded from extract_fields — $-references resolve
from record['_globals'], not the record itself, and feeding them into the
hydration sets would push them into SOQL fetches that don't exist as record
fields. The dedicated extract_global_refs walker drives globals_hydrator's
index instead.
"""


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

    Counterpart to extract_fields, scoped to $-references. Cached per rule at
    sync time as `global_refs`, and read for two purposes: request-time
    hydration decides which $Setup / $User / $Profile values to fetch, and
    validation._partition_unevaluatable_rules drops a rule whose paths
    globals_hydrator cannot resolve. So it must stay exhaustive - a family we
    do NOT support ($Permission, ...) still belongs in the returned set."""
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
