"""Unit tests for the parse_formula memoization.

parse_formula is lru_cache'd, so the AST it returns is a SHARED process-wide
instance reused across every request, rule and org. That is only safe while
every consumer treats the tree as read-only, so the tests here cover both
halves: that the cache actually shares the object, and that walking it
(evaluate / describe_formula / extract_fields) leaves it structurally identical
and produces per-record-correct output with no cross-contamination.

Run: python -m unittest tests.test_parse_cache -v
"""

import unittest

from quopilot.rules.formula import (
    describe_formula,
    evaluate,
    extract_fields,
    flatten_and,
    flatten_or,
    parse_formula,
)
from quopilot.rules.formula.ast import (
    BinOp,
    FieldRef,
    FuncCall,
    GlobalRef,
    Literal,
    UnaryOp,
)


def _snapshot(node):
    """Structural + identity snapshot of an AST subtree.

    Records each node's id() alongside its type and payload, so a diff catches
    both an in-place attribute change and a node quietly swapped for another.
    (The caller holds the tree alive, so ids can't be recycled underneath us.)
    """
    if isinstance(node, Literal):
        return ('Literal', id(node), node.value)
    if isinstance(node, FieldRef):
        return ('FieldRef', id(node), node.name)
    if isinstance(node, GlobalRef):
        return ('GlobalRef', id(node), node.path)
    if isinstance(node, UnaryOp):
        return ('UnaryOp', id(node), node.op, _snapshot(node.operand))
    if isinstance(node, BinOp):
        return ('BinOp', id(node), node.op, _snapshot(node.left), _snapshot(node.right))
    if isinstance(node, FuncCall):
        return ('FuncCall', id(node), node.name, tuple(_snapshot(a) for a in node.args))
    raise AssertionError(f"unknown AST node type: {type(node)}")


class MemoizationIdentityTests(unittest.TestCase):
    def test_same_string_returns_the_same_object(self):
        formula = 'AND(SBQQ__Primary__c = TRUE, SBQQ__Discount__c > 20)'
        self.assertIs(parse_formula(formula), parse_formula(formula))

    def test_equal_strings_from_different_sources_share_the_cache_entry(self):
        # Rules come out of JSON, so the two callers rarely hold the same str
        # object — the cache must key on value, not identity.
        a = ''.join(['Amount__c', ' > 100'])   # built at runtime, not interned
        b = 'Amount__c > 100'
        self.assertIsNot(a, b)
        self.assertIs(parse_formula(a), parse_formula(b))

    def test_different_strings_return_different_objects(self):
        self.assertIsNot(parse_formula('Amount__c > 100'),
                         parse_formula('Amount__c > 200'))

    def test_repeat_call_is_a_cache_hit(self):
        formula = 'Unique_For_Cache_Info__c > 41'
        parse_formula(formula)                      # prime
        before = parse_formula.cache_info().hits
        parse_formula(formula)
        self.assertEqual(parse_formula.cache_info().hits, before + 1)

    def test_cache_is_bounded(self):
        self.assertEqual(parse_formula.cache_info().maxsize, 4096)

    def test_parse_failure_still_raises_every_time(self):
        # lru_cache doesn't memoize exceptions — a bad formula must keep
        # raising, not turn into a cached None on the second call.
        for _ in range(2):
            with self.assertRaises(ValueError):
                parse_formula('AND(')


class SharedAstImmutabilityTests(unittest.TestCase):
    """Evaluating/describing a cached AST must not mutate it."""

    FORMULA = 'AND(SBQQ__Primary__c = TRUE, SBQQ__Discount__c > 20)'
    FIRING = {'SBQQ__Primary__c': True, 'SBQQ__Discount__c': 30}
    PASSING = {'SBQQ__Primary__c': True, 'SBQQ__Discount__c': 5}

    def test_evaluate_two_records_against_one_cached_ast(self):
        ast = parse_formula(self.FORMULA)
        before = _snapshot(ast)

        self.assertTrue(evaluate(ast, dict(self.FIRING), is_new=False))
        self.assertEqual(_snapshot(ast), before)

        self.assertFalse(evaluate(ast, dict(self.PASSING), is_new=False))
        self.assertEqual(_snapshot(ast), before)

        # And back again — a second pass over the shared tree still agrees with
        # the first, i.e. no evaluation state was left behind on the nodes.
        self.assertTrue(evaluate(ast, dict(self.FIRING), is_new=False))
        self.assertEqual(_snapshot(ast), before)

    def test_evaluate_honours_per_record_field_types(self):
        # _field_types drives percent scaling and the text-null quirks; it lives
        # on the record, so the same cached AST must give different (correct)
        # answers for two records that differ only in their type map.
        ast = parse_formula('Rate__c > 1')
        before = _snapshot(ast)

        as_percent = {'Rate__c': 110, '_field_types': {'Rate__c': 'percent'}}
        as_number = {'Rate__c': 110, '_field_types': {'Rate__c': 'double'}}

        self.assertTrue(evaluate(ast, as_percent, is_new=False))   # 110/100 = 1.1
        self.assertTrue(evaluate(ast, as_number, is_new=False))    # 110
        self.assertFalse(evaluate(ast, {'Rate__c': 0.5, '_field_types': {}}, is_new=False))
        self.assertEqual(_snapshot(ast), before)

    def test_describe_and_extract_do_not_mutate(self):
        ast = parse_formula(self.FORMULA)
        before = _snapshot(ast)

        plain = describe_formula(ast)
        labelled = describe_formula(ast, {'SBQQ__Discount__c': 'Discount'})
        self.assertIn('is checked', plain)
        self.assertIn('Discount', labelled)
        self.assertEqual(_snapshot(ast), before)

        self.assertEqual(extract_fields(ast), {'SBQQ__Primary__c', 'SBQQ__Discount__c'})
        self.assertEqual(_snapshot(ast), before)

    def test_flatteners_do_not_mutate(self):
        ast = parse_formula(
            'OR(AND(A__c > 1, B__c > 2), $Setup.Bypass__c.Skip__c = FALSE, !ISBLANK(C__c))'
        )
        before = _snapshot(ast)

        branches = flatten_or(ast)
        self.assertEqual(len(branches), 3)
        self.assertEqual(len(flatten_and(branches[0])), 2)
        # The flatteners hand back the shared child nodes themselves, not copies.
        self.assertIs(branches[0], ast.args[0])
        self.assertEqual(_snapshot(ast), before)


class NoCrossRequestContaminationTests(unittest.TestCase):
    """The end-to-end shape: two 'requests' over one cached AST stay independent."""

    FORMULA = 'OR(SBQQ__Discount__c > 20, ISBLANK(SBQQ__Account__c))'

    def _branches_that_fire(self, record):
        ast = parse_formula(self.FORMULA)
        return [i for i, b in enumerate(flatten_or(ast), start=1)
                if evaluate(b, record, is_new=False)]

    def test_interleaved_evaluations_are_independent(self):
        high = {'SBQQ__Discount__c': 50, 'SBQQ__Account__c': '001xx'}
        blank_account = {'SBQQ__Discount__c': 1, 'SBQQ__Account__c': ''}
        clean = {'SBQQ__Discount__c': 1, 'SBQQ__Account__c': '001xx'}

        self.assertEqual(self._branches_that_fire(high), [1])
        self.assertEqual(self._branches_that_fire(blank_account), [2])
        self.assertEqual(self._branches_that_fire(clean), [])
        # Repeat in reverse order — a stale per-node result would show up here.
        self.assertEqual(self._branches_that_fire(clean), [])
        self.assertEqual(self._branches_that_fire(blank_account), [2])
        self.assertEqual(self._branches_that_fire(high), [1])


if __name__ == '__main__':
    unittest.main()
