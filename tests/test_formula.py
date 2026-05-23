"""Unit tests for the formula parser/evaluator.

Run: python -m pytest tests/ -v
     python -m unittest tests.test_formula -v
"""

import unittest
from unittest.mock import patch

from quopilot.rules.formula import parse_formula, evaluate
from quopilot.rules.validation import _prepare_evaluation_context


def run(formula, record=None, is_new=True):
    return evaluate(parse_formula(formula), record or {}, is_new)


class OperatorTests(unittest.TestCase):
    def test_arithmetic_precedence(self):
        self.assertEqual(run('2 + 3 * 4'), 14)

    def test_exponent(self):
        self.assertEqual(run('2 ^ 3'), 8)

    def test_exponent_right_associative(self):
        self.assertEqual(run('2 ^ 3 ^ 2'), 512)

    def test_double_equals_equality(self):
        self.assertTrue(run('5 == 5'))
        self.assertFalse(run('5 == 6'))

    def test_single_equals_equality(self):
        self.assertTrue(run('5 = 5'))

    def test_bang_equals_and_diamond(self):
        self.assertTrue(run('5 != 6'))
        self.assertTrue(run('5 <> 6'))

    def test_string_concat(self):
        self.assertEqual(run('"hello" & " " & "world"'), 'hello world')


class MathFunctionTests(unittest.TestCase):
    def test_abs(self):
        self.assertEqual(run('ABS(-7)'), 7)

    def test_ceiling(self):
        self.assertEqual(run('CEILING(2.1)'), 3)

    def test_floor(self):
        self.assertEqual(run('FLOOR(2.9)'), 2)

    def test_round(self):
        self.assertEqual(run('ROUND(2.345, 2)'), 2.35)

    def test_mod(self):
        self.assertEqual(run('MOD(10, 3)'), 1)

    def test_sqrt(self):
        self.assertEqual(run('SQRT(16)'), 4.0)

    def test_max(self):
        self.assertEqual(run('MAX(1, 5, 3)'), 5)

    def test_min(self):
        self.assertEqual(run('MIN(1, 5, 3)'), 1)

    def test_trunc(self):
        self.assertEqual(run('TRUNC(3.7)'), 3.0)

    def test_value(self):
        self.assertEqual(run('VALUE("42")'), 42)


class TextFunctionTests(unittest.TestCase):
    def test_left(self):
        self.assertEqual(run('LEFT("hello", 3)'), 'hel')

    def test_right(self):
        self.assertEqual(run('RIGHT("hello", 3)'), 'llo')

    def test_mid(self):
        self.assertEqual(run('MID("hello", 2, 3)'), 'ell')

    def test_trim(self):
        self.assertEqual(run('TRIM("  hi  ")'), 'hi')

    def test_upper(self):
        self.assertEqual(run('UPPER("abc")'), 'ABC')

    def test_lower(self):
        self.assertEqual(run('LOWER("ABC")'), 'abc')

    def test_substitute(self):
        self.assertEqual(run('SUBSTITUTE("a-b-c", "-", "_")'), 'a_b_c')

    def test_find(self):
        self.assertEqual(run('FIND("lo", "hello")'), 4)

    def test_isnumber_true(self):
        self.assertTrue(run('ISNUMBER("12.5")'))

    def test_isnumber_false(self):
        self.assertFalse(run('ISNUMBER("abc")'))

    def test_rpad(self):
        self.assertEqual(run('RPAD("x", 3, "-")'), 'x--')

    def test_lpad(self):
        self.assertEqual(run('LPAD("x", 3, "-")'), '--x')

    def test_reverse(self):
        self.assertEqual(run('REVERSE("abc")'), 'cba')

    def test_br(self):
        self.assertEqual(run('BR()'), '\n')

    def test_includes_true(self):
        self.assertTrue(run('INCLUDES(Tags__c, "green")', {'Tags__c': 'red;green;blue'}))

    def test_includes_false(self):
        self.assertFalse(run('INCLUDES(Tags__c, "yellow")', {'Tags__c': 'red;green;blue'}))


class LogicalFunctionTests(unittest.TestCase):
    def test_and(self):
        self.assertFalse(run('AND(TRUE, TRUE, FALSE)'))

    def test_or(self):
        self.assertTrue(run('OR(FALSE, FALSE, TRUE)'))

    def test_if(self):
        self.assertEqual(run('IF(TRUE, 1, 2)'), 1)

    def test_ischanged(self):
        record = {'Rating': 'Hot', '_prior': {'Rating': 'Warm'}}
        self.assertTrue(run('ISCHANGED(Rating)', record))

    def test_priorvalue(self):
        record = {'Rating': 'Hot', '_prior': {'Rating': 'Warm'}}
        self.assertEqual(run('PRIORVALUE(Rating)', record), 'Warm')


class NullSemanticsTests(unittest.TestCase):
    """Regression tests for Salesforce null/empty divergences in text functions.
    See Comprehensive_Quote_Stress_Test investigation, May 2026."""

    def test_nullvalue_does_not_substitute_empty_string(self):
        # SF NULLVALUE only substitutes strict null, NOT empty string.
        # (BLANKVALUE is the one that treats both as missing.)
        self.assertEqual(
            run('NULLVALUE(SBQQ__ShippingCountry__c, "US")',
                {'SBQQ__ShippingCountry__c': ''}),
            ''
        )
        self.assertEqual(
            run('NULLVALUE(SBQQ__ShippingCountry__c, "US")',
                {'SBQQ__ShippingCountry__c': None}),
            'US'
        )

    def test_blankvalue_substitutes_both_null_and_empty(self):
        self.assertEqual(
            run('BLANKVALUE(SBQQ__ShippingCountry__c, "US")',
                {'SBQQ__ShippingCountry__c': ''}),
            'US'
        )
        self.assertEqual(
            run('BLANKVALUE(SBQQ__ShippingCountry__c, "US")',
                {'SBQQ__ShippingCountry__c': None}),
            'US'
        )

    def test_ship_to_country_branch_fires_on_empty_string(self):
        # The exact branch from Comprehensive_Quote_Stress_Test that SF fires
        # but quopilot used to miss when Ship to Country was emptied.
        formula = 'MID(NULLVALUE(SBQQ__ShippingCountry__c, "US"), 1, 2) <> "US"'
        self.assertTrue(run(formula, {'SBQQ__ShippingCountry__c': ''}))
        self.assertFalse(run(formula, {'SBQQ__ShippingCountry__c': 'US'}))

    def test_text_functions_propagate_null(self):
        # RPAD/LPAD/REVERSE return null when input is null, matching SF.
        self.assertIsNone(run('RPAD(SBQQ__BillingCity__c, 20, ".")',
                              {'SBQQ__BillingCity__c': None}))
        self.assertIsNone(run('LPAD(SBQQ__BillingCity__c, 30, "*")',
                              {'SBQQ__BillingCity__c': None}))
        self.assertIsNone(run('REVERSE(SBQQ__BillingCity__c)',
                              {'SBQQ__BillingCity__c': None}))

    def test_text_equality_treats_null_and_empty_as_equivalent(self):
        # SF text comparison: null == "" is true.
        self.assertTrue(run('SBQQ__BillingCity__c = ""',
                            {'SBQQ__BillingCity__c': None}))
        self.assertTrue(run('"" = SBQQ__BillingCity__c',
                            {'SBQQ__BillingCity__c': None}))

    def test_bill_to_city_branch_fires_on_empty(self):
        # The exact Comprehensive_Quote_Stress_Test branch — combines null
        # propagation through nested text functions + null/empty equality.
        formula = 'REVERSE(LPAD(RPAD(SBQQ__BillingCity__c, 20, "."), 30, "*")) == ""'
        self.assertTrue(run(formula, {'SBQQ__BillingCity__c': None}))
        # Sanity: a real city does NOT fire the branch (string is 30 chars).
        self.assertFalse(run(formula, {'SBQQ__BillingCity__c': 'San Diego'}))


class IngressTextCoercionTests(unittest.TestCase):
    """Salesforce stores empty text as null at the database/REST layer but the
    formula engine evaluates text fields as "" (never null). The extension
    scrapes empty inputs as None; _prepare_evaluation_context must coerce
    text-typed Nones to "" so NULLVALUE / equality semantics match SF.
    Without this, validation rules like
    `MID(NULLVALUE(SBQQ__ShippingCountry__c, "US"), 1, 2) <> "US"`
    fire in SF but silently no-op in quopilot.
    """

    def _ctx_with_types(self, label_map, type_map, all_fields):
        with patch('quopilot.rules.validation.cache.load_field_metadata',
                   return_value=label_map), \
             patch('quopilot.rules.validation.cache.load_field_types',
                   return_value=type_map):
            return _prepare_evaluation_context({
                'objectType': 'SBQQ__Quote__c',
                'recordId': None,
                'allFields': all_fields,
            }, org_id=None)

    def test_text_field_none_coerced_to_empty_string(self):
        ctx = self._ctx_with_types(
            label_map={'Ship To Country': 'SBQQ__ShippingCountry__c'},
            type_map={'SBQQ__ShippingCountry__c': 'string'},
            all_fields=[{'label': 'Ship To Country', 'value': None}],
        )
        self.assertEqual(ctx.record['SBQQ__ShippingCountry__c'], '')

    def test_picklist_field_none_coerced_to_empty_string(self):
        ctx = self._ctx_with_types(
            label_map={'Status': 'SBQQ__Status__c'},
            type_map={'SBQQ__Status__c': 'picklist'},
            all_fields=[{'label': 'Status', 'value': None}],
        )
        self.assertEqual(ctx.record['SBQQ__Status__c'], '')

    def test_textarea_field_none_coerced_to_empty_string(self):
        ctx = self._ctx_with_types(
            label_map={'Notes': 'SBQQ__Notes__c'},
            type_map={'SBQQ__Notes__c': 'textarea'},
            all_fields=[{'label': 'Notes', 'value': None}],
        )
        self.assertEqual(ctx.record['SBQQ__Notes__c'], '')

    def test_numeric_field_none_preserved(self):
        # Numeric fields ARE null in SF formulas — must not be coerced.
        ctx = self._ctx_with_types(
            label_map={'Discount': 'SBQQ__Discount__c'},
            type_map={'SBQQ__Discount__c': 'double'},
            all_fields=[{'label': 'Discount', 'value': None}],
        )
        self.assertIsNone(ctx.record['SBQQ__Discount__c'])

    def test_date_field_none_preserved(self):
        ctx = self._ctx_with_types(
            label_map={'Expiration': 'SBQQ__ExpirationDate__c'},
            type_map={'SBQQ__ExpirationDate__c': 'date'},
            all_fields=[{'label': 'Expiration', 'value': None}],
        )
        self.assertIsNone(ctx.record['SBQQ__ExpirationDate__c'])

    def test_text_field_with_value_unchanged(self):
        ctx = self._ctx_with_types(
            label_map={'Ship To Country': 'SBQQ__ShippingCountry__c'},
            type_map={'SBQQ__ShippingCountry__c': 'string'},
            all_fields=[{'label': 'Ship To Country', 'value': 'US'}],
        )
        self.assertEqual(ctx.record['SBQQ__ShippingCountry__c'], 'US')

    def test_missing_type_metadata_preserves_none(self):
        # Defensive: if type cache hasn't been synced yet, current behavior
        # (None preserved) should hold rather than throwing.
        ctx = self._ctx_with_types(
            label_map={'Mystery Field': 'SBQQ__Mystery__c'},
            type_map={},
            all_fields=[{'label': 'Mystery Field', 'value': None}],
        )
        self.assertIsNone(ctx.record['SBQQ__Mystery__c'])

    def test_ship_to_country_branch_fires_via_full_context(self):
        # End-to-end: payload has None for SBQQ__ShippingCountry__c.
        # Ingress coerces to "". NULLVALUE keeps "". MID returns "". <> "US" -> true.
        ctx = self._ctx_with_types(
            label_map={'Ship To Country': 'SBQQ__ShippingCountry__c'},
            type_map={'SBQQ__ShippingCountry__c': 'string'},
            all_fields=[{'label': 'Ship To Country', 'value': None}],
        )
        formula = 'MID(NULLVALUE(SBQQ__ShippingCountry__c, "US"), 1, 2) <> "US"'
        self.assertTrue(evaluate(parse_formula(formula), ctx.record))


if __name__ == '__main__':
    unittest.main()
