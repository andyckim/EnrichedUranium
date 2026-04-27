"""Unit tests for the formula parser/evaluator.

Run: python -m pytest tests/ -v
     python -m unittest tests.test_formula -v
"""

import unittest

from quopilot.rules.formula import parse_formula, evaluate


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


if __name__ == '__main__':
    unittest.main()
