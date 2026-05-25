"""The test matrix — single source of truth for the conformance sweep.

Each FunctionSpec defines one formula expression to evaluate on both sides.
The test bed (QATest__c) carries one formula field per spec; generate_testbed.py
emits that metadata from this list, so adding coverage is a single edit here.

Values are swept by mutating the spec's `input_field` on the persistent test
record through VALUES_BY_TYPE[input_type], then reading every formula field that
depends on that input in one SOQL query (see sf_oracle.evaluate_batch).

`supported=False` marks functions quopilot's evaluator doesn't implement yet —
the sweep still runs them so the report distinguishes "known gap" from
"value disagreement", but they're expected to surface as gaps.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class FunctionSpec:
    name: str            # display name, e.g. 'NULLVALUE'
    field_api: str       # SF formula field API name, e.g. 'F_NULLVALUE_TEXT__c'
    expression: str      # formula run in both SF (as the field) and quopilot
    return_type: str     # 'text' | 'number' | 'checkbox' | 'date' | 'datetime'
    input_field: str     # the input field swept for this spec
    input_type: str      # key into VALUES_BY_TYPE
    supported: bool = True


# Input fields available on QATest__c (see generate_testbed.py for their metadata).
# The sweep mutates these one at a time and reads dependent formula fields.
INPUT_FIELDS = {
    'text':     'TextField__c',
    'text2':    'TextField2__c',
    'longtext': 'LongTextField__c',
    'number':   'NumberField__c',
    'number2':  'NumberField2__c',
    'date':     'DateField__c',
    'datetime': 'DateTimeField__c',
    'boolean':  'BooleanField__c',
    'picklist': 'PicklistField__c',
}

# Edge-case values per input type. None models an empty SF field (which the
# REST layer returns as null). Strings cover the text-null/empty boundary,
# padding, numeric-looking text, and case. Numbers cover zero, negative,
# fractional, and magnitude. Dates cover null, leap day, and far future.
VALUES_BY_TYPE = {
    # No leading/trailing-space values: SF auto-trims text on save, so they
    # can't reach the evaluator in production. 'a b' keeps internal-space
    # coverage (internal whitespace IS preserved).
    'text':     [None, '', 'hello', 'ABABAB', 'ABC123', 'a b', '0', '00', 'DRAFT:x'],
    'longtext': [None, '', 'line1\nline2', 'TODO here'],
    'number':   [None, 0, -1, 1.5, 4, 100, 1000, 0.0001],
    # Dedicated value set for domain-restricted functions (EXP/LN/LOG/SQRT/
    # ASIN/ACOS). Stays inside every one of their valid domains so a single
    # formula field's domain error can't fail the shared batch update:
    # asin/acos need [-1,1]; ln/log need >0; exp must not overflow precision-18.
    'number2':  [None, 0.5, 1],
    'date':     [None, '2026-01-15', '2099-12-31', '2024-02-29'],
    'datetime': [None, '2026-01-15T10:30:00Z'],
    'boolean':  [True, False],
    'picklist': [None, 'A', 'B'],
}


def _spec(name, expr, return_type, input_type, input_field=None, supported=True):
    """Build a FunctionSpec, deriving the SF field API name from name+input_type."""
    field_api = f"F_{name}_{input_type.upper()}__c"
    return FunctionSpec(
        name=name,
        field_api=field_api,
        expression=expr,
        return_type=return_type,
        input_field=input_field or INPUT_FIELDS[input_type],
        input_type=input_type,
        supported=supported,
    )


# ── Function specs, grouped by category ──
# Each formula reads exactly one input field (the one being swept) plus literals,
# so the batched-by-input-field oracle works. Functions that intrinsically need
# two fields (binary operators) use the matching *2 input held at a fixed value.

FUNCTION_SPECS = [
    # ── Null / logical ──
    _spec('NULLVALUE',  'NULLVALUE(TextField__c, "DEF")',        'text',     'text'),
    _spec('NULLVALUE',  'NULLVALUE(NumberField__c, 0)',          'number',   'number'),
    _spec('BLANKVALUE', 'BLANKVALUE(TextField__c, "DEF")',       'text',     'text'),
    _spec('BLANKVALUE', 'BLANKVALUE(NumberField__c, 0)',         'number',   'number'),
    _spec('ISBLANK',    'ISBLANK(TextField__c)',                 'checkbox', 'text'),
    _spec('ISBLANK',    'ISBLANK(NumberField__c)',               'checkbox', 'number'),
    _spec('ISNULL',     'ISNULL(TextField__c)',                  'checkbox', 'text'),
    _spec('ISNULL',     'ISNULL(NumberField__c)',                'checkbox', 'number'),
    _spec('ISNUMBER',   'ISNUMBER(TextField__c)',                'checkbox', 'text'),
    _spec('AND',        'AND(BooleanField__c, TRUE)',            'checkbox', 'boolean'),
    _spec('OR',         'OR(BooleanField__c, FALSE)',            'checkbox', 'boolean'),
    _spec('NOT',        'NOT(BooleanField__c)',                  'checkbox', 'boolean'),
    _spec('IF',         'IF(BooleanField__c, "Y", "N")',         'text',     'boolean'),
    _spec('CASE',       'CASE(TEXT(PicklistField__c), "A", "isA", "B", "isB", "other")', 'text', 'picklist'),

    # ── Text ──
    _spec('LEFT',       'LEFT(TextField__c, 2)',                 'text',     'text'),
    _spec('RIGHT',      'RIGHT(TextField__c, 2)',                'text',     'text'),
    _spec('MID',        'MID(TextField__c, 2, 3)',              'text',     'text'),
    _spec('LEN',        'LEN(TextField__c)',                     'number',   'text'),
    _spec('TRIM',       'TRIM(TextField__c)',                    'text',     'text'),
    _spec('UPPER',      'UPPER(TextField__c)',                   'text',     'text'),
    _spec('LOWER',      'LOWER(TextField__c)',                   'text',     'text'),
    _spec('LPAD',       'LPAD(TextField__c, 10, "*")',           'text',     'text'),
    _spec('RPAD',       'RPAD(TextField__c, 10, ".")',           'text',     'text'),
    _spec('REVERSE',    'REVERSE(TextField__c)',                 'text',     'text'),
    _spec('SUBSTITUTE', 'SUBSTITUTE(TextField__c, "AB", "X")',   'text',     'text'),
    _spec('FIND',       'FIND("B", TextField__c)',               'number',   'text'),
    _spec('BEGINS',     'BEGINS(TextField__c, "AB")',            'checkbox', 'text'),
    _spec('CONTAINS',   'CONTAINS(TextField__c, "B")',           'checkbox', 'text'),
    _spec('VALUE',      'VALUE(TextField__c)',                   'number',   'text'),
    _spec('TEXT',       'TEXT(NumberField__c)',                  'text',     'number'),
    _spec('ISPICKVAL',  'ISPICKVAL(PicklistField__c, "A")',      'checkbox', 'picklist'),

    # ── Math ──
    _spec('ABS',        'ABS(NumberField__c)',                   'number',   'number'),
    _spec('CEILING',    'CEILING(NumberField__c)',               'number',   'number'),
    _spec('FLOOR',      'FLOOR(NumberField__c)',                 'number',   'number'),
    _spec('ROUND',      'ROUND(NumberField__c, 1)',              'number',   'number'),
    _spec('MOD',        'MOD(NumberField__c, 3)',                'number',   'number'),
    _spec('MAX',        'MAX(NumberField__c, 5)',                'number',   'number'),
    _spec('MIN',        'MIN(NumberField__c, 5)',                'number',   'number'),
    _spec('TRUNC',      'TRUNC(NumberField__c, 0)',              'number',   'number'),
    # Domain-restricted → dedicated NumberField2__c with the 'number2' value set.
    _spec('SQRT',       'SQRT(NumberField2__c)',                 'number',   'number2'),
    _spec('EXP',        'EXP(NumberField2__c)',                  'number',   'number2'),
    _spec('LN',         'LN(NumberField2__c)',                   'number',   'number2'),
    _spec('LOG',        'LOG(NumberField2__c)',                  'number',   'number2'),

    # ── Trig (quopilot supports these) ──
    _spec('SIN',        'SIN(NumberField__c)',                   'number',   'number'),
    _spec('COS',        'COS(NumberField__c)',                   'number',   'number'),
    _spec('TAN',        'TAN(NumberField__c)',                   'number',   'number'),
    _spec('ATAN',       'ATAN(NumberField__c)',                  'number',   'number'),
    # asin/acos domain is [-1,1] → dedicated NumberField2__c.
    _spec('ASIN',       'ASIN(NumberField2__c)',                 'number',   'number2'),
    _spec('ACOS',       'ACOS(NumberField2__c)',                 'number',   'number2'),

    # ── Operators (exercised as formula expressions) ──
    _spec('OP_EQ_TEXT', 'TextField__c = "hello"',                'checkbox', 'text'),
    _spec('OP_NE_TEXT', 'TextField__c <> "hello"',               'checkbox', 'text'),
    _spec('OP_GT_NUM',  'NumberField__c > 5',                    'checkbox', 'number'),
    _spec('OP_LT_NUM',  'NumberField__c < 5',                    'checkbox', 'number'),
    _spec('OP_GE_NUM',  'NumberField__c >= 5',                   'checkbox', 'number'),
    _spec('OP_ADD',     'NumberField__c + 1',                    'number',   'number'),
    _spec('OP_SUB',     'NumberField__c - 1',                    'number',   'number'),
    _spec('OP_MUL',     'NumberField__c * 2',                    'number',   'number'),
    _spec('OP_DIV',     'NumberField__c / 2',                    'number',   'number'),
    _spec('OP_POW',     'NumberField__c ^ 2',                    'number',   'number'),
    _spec('OP_CONCAT',  'TextField__c & "_x"',                   'text',     'text'),

    # ── Known gaps: SF functions quopilot does NOT implement (date/time, etc.) ──
    # Included so the sweep reports them as gaps rather than us forgetting them.
    _spec('YEAR',       'YEAR(DateField__c)',                    'number',   'date',     supported=False),
    _spec('MONTH',      'MONTH(DateField__c)',                   'number',   'date',     supported=False),
    _spec('DAY',        'DAY(DateField__c)',                     'number',   'date',     supported=False),
    _spec('DATEVALUE',  'DATEVALUE(DateTimeField__c)',           'date',     'datetime', supported=False),
    _spec('ADDMONTHS',  'ADDMONTHS(DateField__c, 1)',            'date',     'date',     supported=False),
    _spec('WEEKDAY',    'WEEKDAY(DateField__c)',                 'number',   'date',     supported=False),
]


@dataclass(frozen=True)
class TestCase:
    spec: FunctionSpec
    input_value: object

    @property
    def record(self) -> dict:
        """The record dict quopilot's evaluator sees for this case."""
        return {self.spec.input_field: self.input_value}


def build_matrix():
    """Expand FUNCTION_SPECS × their input type's value set into TestCases."""
    cases = []
    for spec in FUNCTION_SPECS:
        for value in VALUES_BY_TYPE[spec.input_type]:
            cases.append(TestCase(spec=spec, input_value=value))
    return cases


def group_by_input(cases):
    """Group cases by (input_field, input_value) so the SF oracle can set the
    field once and read every dependent formula field in a single SOQL query."""
    groups = {}
    for case in cases:
        key = (case.spec.input_field, case.input_value)
        groups.setdefault(key, []).append(case)
    return groups
