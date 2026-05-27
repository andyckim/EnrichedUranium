"""Unit tests for the formula parser/evaluator.

Run: python -m pytest tests/ -v
     python -m unittest tests.test_formula -v
"""

import unittest

from quopilot.rules.formula import parse_formula, evaluate, describe_formula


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


class DescribeFormulaTests(unittest.TestCase):
    def test_not_isnew(self):
        self.assertEqual(
            describe_formula(parse_formula('NOT(ISNEW())')),
            'The record is not new',
        )

    def test_bang_isnew(self):
        self.assertEqual(
            describe_formula(parse_formula('!ISNEW()')),
            'The record is not new',
        )

    def test_not_isblank(self):
        self.assertEqual(
            describe_formula(parse_formula('NOT(ISBLANK(Rating))')),
            'The Rating is not empty',
        )

    def test_not_ispickval(self):
        self.assertEqual(
            describe_formula(parse_formula('NOT(ISPICKVAL(Rating, "Hot"))')),
            'The Rating is not Hot',
        )

    def test_ischanged(self):
        self.assertEqual(
            describe_formula(parse_formula('ISCHANGED(Rating)')),
            'Rating was changed',
        )

    def test_ischanged_with_label_map(self):
        self.assertEqual(
            describe_formula(
                parse_formula('ISCHANGED(SBQQ__Status__c)'),
                {'SBQQ__Status__c': 'Status'},
            ),
            'Status was changed',
        )

    def test_status_not_approved(self):
        self.assertEqual(
            describe_formula(
                parse_formula('TEXT(SBQQ__Status__c) <> "Approved"'),
                {'SBQQ__Status__c': 'Status'},
            ),
            'The Status is no longer Approved',
        )

    def test_approved_status_transition_branch(self):
        formula = (
            'AND(NOT(ISNEW()), ISCHANGED(SBQQ__Status__c), '
            'TEXT(PRIORVALUE(SBQQ__Status__c)) == "Approved", '
            'TEXT(SBQQ__Status__c) <> "Approved")'
        )
        labels = {'SBQQ__Status__c': 'Status'}
        self.assertEqual(
            describe_formula(parse_formula(formula), labels),
            'On an existing record, Status was changed from Approved to a different value.',
        )

    def test_approved_status_transition_with_record_context(self):
        formula = (
            'AND(NOT(ISNEW()), ISCHANGED(SBQQ__Status__c), '
            'TEXT(PRIORVALUE(SBQQ__Status__c)) == "Approved", '
            'TEXT(SBQQ__Status__c) <> "Approved")'
        )
        labels = {'SBQQ__Status__c': 'Status'}
        record = {
            'attributes': {'type': 'SBQQ__Quote__c'},
            'Name': 'Q-00055',
            'Quote Number': 'Q-00055',
        }
        self.assertEqual(
            describe_formula(parse_formula(formula), labels, record),
            'On the Quote: Q-00055, Status was changed from Approved to a different value.',
        )

    def test_mod_not_multiple(self):
        self.assertEqual(
            describe_formula(parse_formula('MOD(Term__c, 12) <> 0')),
            'The Term is not a multiple of 12',
        )


class RecordContextTests(unittest.TestCase):
    def test_asia_cant_be_hot_includes_account_name(self):
        from quopilot.rules.formula import parse_formula, _describe_branch, flatten_or

        formula = (
            'IF( AND(TEXT(Global_Region__c ) = "Asia" ,ISPICKVAL(Rating, "Hot")),TRUE,FALSE)'
        )
        record = {
            'attributes': {'type': 'Account'},
            'Name': 'Nvidia',
            'Global_Region__c': 'Asia',
            'Rating': 'Hot',
        }
        ast = parse_formula(formula)
        branch = list(flatten_or(ast))[0]
        desc = _describe_branch(
            branch,
            {'Rating': 'Account Rating', 'Global_Region__c': 'Global Region'},
            record,
        )
        self.assertIn('On the Account: Nvidia', desc)
        self.assertIn('Asia', desc)
        self.assertIn('Hot', desc)


if __name__ == '__main__':
    unittest.main()
