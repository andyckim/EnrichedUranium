"""In-process quopilot evaluation. No HTTP — calls the evaluator directly so
the sweep tests the formula engine, not the Flask cache layer."""

from quopilot.rules.formula import evaluate, parse_formula

# Map the matrix's input_type to the SF Describe `type` the evaluator's
# type-aware paths (NULLVALUE) expect. Without this, type-aware NULLVALUE can't
# activate and the sweep would falsely flag the text-null cases we already fixed.
_INPUT_TYPE_TO_SF_TYPE = {
    'text':     'string',
    'text2':    'string',
    'longtext': 'textarea',
    'number':   'double',
    'number2':  'double',
    'date':     'date',
    'datetime': 'datetime',
    'boolean':  'boolean',
    'picklist': 'picklist',
}


# Sentinels distinguish "quopilot raised" (gap/bug) from a real value.
class _Unsupported:
    """Quopilot couldn't parse or evaluate the formula — a coverage gap."""
    def __init__(self, reason):
        self.reason = reason
    def __repr__(self):
        return f"<UNSUPPORTED: {self.reason}>"


def evaluate_case(case):
    """Evaluate one TestCase through quopilot's engine.

    Mirrors production: stashes `_field_types` on the record so type-aware
    functions (e.g. NULLVALUE on text) behave as they do behind
    _prepare_evaluation_context. Returns the evaluated value, or an _Unsupported
    sentinel if parsing or evaluation raised (the differ treats that as a 'gap').
    """
    try:
        ast = parse_formula(case.spec.expression)
    except Exception as e:
        return _Unsupported(f"parse: {e}")

    record = dict(case.record)
    sf_type = _INPUT_TYPE_TO_SF_TYPE.get(case.spec.input_type)
    if sf_type:
        record['_field_types'] = {case.spec.input_field: sf_type}

    try:
        return evaluate(ast, record)
    except Exception as e:
        return _Unsupported(f"eval: {e}")
