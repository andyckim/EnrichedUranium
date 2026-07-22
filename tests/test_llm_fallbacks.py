"""Unit tests for the LLM-fallback observability log.

Hermetic: the Mongo writer is patched out and the Anthropic key is patched
explicitly (never read from the ambient environment), so nothing here touches
Mongo, Salesforce, or the network.

The invariant these tests pin down: a row is written whenever the DETERMINISTIC
describer is judged inadequate — NOT when the LLM succeeds. The
determinism-failed-and-LLM-also-failed case is the one we most need to see, and
it is the easiest one to accidentally regress away.
"""

import unittest
from unittest.mock import patch

from quopilot.rules.formula.branches import get_validation_error_details
from quopilot.rules.formula.llm import (
    _adequacy_reason,
    _is_adequate,
    describe_triggered_branches,
)
from quopilot.rules.formula.parser import parse_formula
from quopilot.storage.llm_fallbacks import (
    _redact_fields,
    _write_llm_fallback,
    record_llm_fallback,
)

# A branch that both FIRES against the record below and is judged inadequate
# (AST depth 3 > 2), without needing PRIORVALUE hydration. References exactly
# one field — Amount — which is what makes it a clean redaction fixture.
_DEEP_FORMULA = '((Amount + 1) * 2) > 100'
_DEEP_NODE = parse_formula(_DEEP_FORMULA)


def _record(**extra):
    rec = {
        'Amount': 100,
        'attributes': {'type': 'SBQQ__Quote__c'},
    }
    rec.update(extra)
    return rec


class AdequacyReasonTaxonomyTests(unittest.TestCase):
    """_adequacy_reason reports WHICH criterion failed, in the documented order."""

    def test_unsupported_function(self):
        node = parse_formula('PRIORVALUE(Amount__c) > 100')
        reason, detail, unsupported = _adequacy_reason('anything', node, ['a fix'])
        self.assertEqual(reason, 'unsupported_function')
        self.assertEqual(detail, {'functions': ['PRIORVALUE']})
        self.assertEqual(unsupported, ['PRIORVALUE'])

    def test_too_deep(self):
        reason, detail, unsupported = _adequacy_reason('anything', _DEEP_NODE, ['a fix'])
        self.assertEqual(reason, 'too_deep')
        self.assertEqual(detail, {'depth': 3})
        self.assertEqual(unsupported, [])

    def test_leaked_term(self):
        # Shallow, fix-carrying branch — only the description text is at fault.
        node = parse_formula('Amount > 100')
        reason, detail, unsupported = _adequacy_reason(
            'Discount__c must be lower', node, ['a fix'],
        )
        self.assertEqual(reason, 'leaked_term')
        self.assertEqual(detail, {'leaked_terms': ['__c']})
        self.assertEqual(unsupported, [])

    def test_missing_fix(self):
        node = parse_formula('AND(Amount > 100, Quantity > 5)')
        reason, detail, unsupported = _adequacy_reason('clean text', node, [])
        self.assertEqual(reason, 'missing_fix')
        self.assertEqual(detail, {'condition_count': 2})
        self.assertEqual(unsupported, [])

    def test_adequate_returns_none(self):
        node = parse_formula('Amount > 100')
        self.assertEqual(_adequacy_reason('Amount is too high', node, ['a fix']),
                         (None, {}, []))

    def test_unsupported_function_wins_over_later_criteria(self):
        # Order matters: a PRIORVALUE branch that is ALSO deep reports the
        # function, because that's the actionable engine gap.
        node = parse_formula('((PRIORVALUE(Amount) + 1) * 2) > 100')
        reason, _, _ = _adequacy_reason('Discount__c', node, [])
        self.assertEqual(reason, 'unsupported_function')


class IsAdequateBackCompatTests(unittest.TestCase):
    """_is_adequate stays a boolean wrapper — existing callers must not break."""

    def test_adequate_branch_is_true(self):
        self.assertTrue(_is_adequate('Amount is too high', parse_formula('Amount > 100'), ['f']))

    def test_inadequate_branch_is_false(self):
        self.assertFalse(_is_adequate('anything', _DEEP_NODE, ['f']))

    def test_agrees_with_adequacy_reason(self):
        cases = [
            ('anything', parse_formula('PRIORVALUE(X__c) > 1'), ['f']),
            ('anything', _DEEP_NODE, ['f']),
            ('Discount__c', parse_formula('Amount > 100'), ['f']),
            ('clean', parse_formula('AND(Amount > 1, Quantity > 5)'), []),
            ('clean', parse_formula('Amount > 100'), ['f']),
        ]
        for desc, node, fixes in cases:
            with self.subTest(desc=desc):
                self.assertEqual(_is_adequate(desc, node, fixes),
                                 _adequacy_reason(desc, node, fixes)[0] is None)


class WriterDocShapeTests(unittest.TestCase):
    """The submitted doc carries every field the dashboards will read."""

    def test_doc_carries_all_fields(self):
        with patch('quopilot.config.LLM_FALLBACK_FIELD_REDACTION', 'rule-fields'), \
                patch('quopilot.storage.llm_fallbacks._writer.submit') as mock:
            record_llm_fallback(
                org_id='org1', rule_name='StressTest', branch_index=3,
                object_type='SBQQ__Quote__c', reason='too_deep',
                reason_detail={'depth': 3}, unsupported_functions=[],
                rejected_description='Amount plus 1 times 2 is greater than 100',
                branch_node=_DEEP_NODE, record=_record(), label_map={},
                llm_result={'description': 'The total is too high.',
                            'fix': 'Lower the amount.'},
                salesforce_user_id='005xxx', record_id='a0q123',
            )
        mock.assert_called_once()
        doc = mock.call_args.args[1]  # (_write_llm_fallback, doc)

        self.assertEqual(doc['org_id'], 'org1')
        self.assertEqual(doc['rule_name'], 'StressTest')
        self.assertEqual(doc['branch_index'], 3)
        self.assertEqual(doc['object_type'], 'SBQQ__Quote__c')
        self.assertEqual(doc['reason'], 'too_deep')
        self.assertEqual(doc['reason_detail'], {'depth': 3})
        self.assertEqual(doc['unsupported_functions'], [])
        self.assertIsNone(doc['feature'])
        self.assertEqual(doc['rejected_description'],
                         'Amount plus 1 times 2 is greater than 100')
        self.assertEqual(doc['llm_status'], 'ok')
        self.assertEqual(doc['llm_description'], 'The total is too high.')
        self.assertEqual(doc['llm_fix'], 'Lower the amount.')
        self.assertEqual(doc['field_values'], {'Amount': 100})
        self.assertEqual(doc['salesforce_user_id'], '005xxx')
        self.assertEqual(doc['record_id'], 'a0q123')
        self.assertIsNotNone(doc['timestamp'])

    def test_feature_is_primary_unsupported_function(self):
        with patch('quopilot.storage.llm_fallbacks._writer.submit') as mock:
            record_llm_fallback(
                org_id='org1', rule_name='R', branch_index=1,
                reason='unsupported_function',
                reason_detail={'functions': ['ISCHANGED', 'PRIORVALUE']},
                unsupported_functions=['ISCHANGED', 'PRIORVALUE'],
            )
        self.assertEqual(mock.call_args.args[1]['feature'], 'ISCHANGED')

    def test_feature_is_leaked_term(self):
        with patch('quopilot.storage.llm_fallbacks._writer.submit') as mock:
            record_llm_fallback(
                org_id='org1', rule_name='R', branch_index=1,
                reason='leaked_term', reason_detail={'leaked_terms': ['__c']},
            )
        self.assertEqual(mock.call_args.args[1]['feature'], '__c')

    def test_long_text_truncated(self):
        with patch('quopilot.storage.llm_fallbacks._writer.submit') as mock:
            record_llm_fallback(
                org_id='org1', rule_name='R', branch_index=1, reason='too_deep',
                rejected_description='x' * 2000,
                llm_result={'description': 'y' * 2000, 'fix': 'z' * 2000},
            )
        doc = mock.call_args.args[1]
        self.assertEqual(len(doc['rejected_description']), 500)
        self.assertEqual(len(doc['llm_description']), 500)
        self.assertEqual(len(doc['llm_fix']), 500)

    def test_no_op_without_org_id(self):
        with patch('quopilot.storage.llm_fallbacks._writer.submit') as mock:
            record_llm_fallback(org_id=None, rule_name='R', branch_index=1,
                                reason='too_deep')
        mock.assert_not_called()


class EvalCapsuleTests(unittest.TestCase):
    """The replay capsule: branch-scoped, same masking as field_values.

    Without it a PRIORVALUE/ISCHANGED row can't be replayed at all — _prior and
    _field_types are underscore-prefixed and _redact_fields drops them. These
    tests pin both halves: the capsule carries what replay needs, and it never
    becomes a side channel around the redaction the main path applies.
    """

    def _capsule(self, **kwargs):
        with patch('quopilot.config.LLM_FALLBACK_FIELD_REDACTION', 'rule-fields'), \
                patch('quopilot.storage.llm_fallbacks._writer.submit') as mock:
            record_llm_fallback(
                org_id='org1', rule_name='R', branch_index=1, reason='too_deep',
                branch_node=_DEEP_NODE, **kwargs,
            )
        return mock.call_args.args[1]['eval_capsule']

    def test_capsule_carries_prior_types_and_is_new(self):
        capsule = self._capsule(
            record=_record(_prior={'Amount': 40},
                           _field_types={'Amount': 'currency'}),
            is_new=False,
        )
        self.assertEqual(capsule, {
            'is_new': False,
            'prior': {'Amount': 40},
            'field_types': {'Amount': 'currency'},
            'schema_version': 1,
        })

    def test_capsule_is_branch_scoped(self):
        # Off-branch priors and types are absent entirely, not merely masked —
        # the same structural narrowing field_values gets.
        capsule = self._capsule(
            record=_record(_prior={'Amount': 40, 'Customer_Email__c': 'bob@acme.com'},
                           _field_types={'Amount': 'currency',
                                         'Customer_Email__c': 'email'}),
            is_new=True,
        )
        self.assertEqual(capsule['prior'], {'Amount': 40})
        self.assertEqual(capsule['field_types'], {'Amount': 'currency'})
        self.assertNotIn('bob@acme.com', repr(capsule))

    def test_prior_uses_the_same_mask_as_field_values(self):
        # A static allowlist that excludes Amount must redact it in BOTH places,
        # or the capsule would be a way to read around the configured policy.
        with patch('quopilot.config.LLM_FALLBACK_FIELD_REDACTION', 'Other__c'), \
                patch('quopilot.storage.llm_fallbacks._writer.submit') as mock:
            record_llm_fallback(
                org_id='org1', rule_name='R', branch_index=1, reason='too_deep',
                branch_node=_DEEP_NODE,
                record=_record(_prior={'Amount': 40}), is_new=False,
            )
        doc = mock.call_args.args[1]
        self.assertEqual(doc['field_values'], {'Amount': '<redacted:type=int>'})
        self.assertEqual(doc['eval_capsule']['prior'], {'Amount': '<redacted:type=int>'})

    def test_missing_metadata_degrades_to_empty(self):
        capsule = self._capsule(record=_record(), is_new=None)
        self.assertEqual(capsule['prior'], {})
        self.assertEqual(capsule['field_types'], {})
        self.assertIsNone(capsule['is_new'])

    def test_non_dict_metadata_does_not_raise(self):
        capsule = self._capsule(record=_record(_prior='corrupt', _field_types=7),
                                is_new=True)
        self.assertEqual(capsule['prior'], {})
        self.assertEqual(capsule['field_types'], {})

    def test_is_new_is_threaded_from_the_describer(self):
        with patch('quopilot.config.ANTHROPIC_API_KEY', ''), \
                patch('quopilot.storage.llm_fallbacks._writer.submit') as mock:
            describe_triggered_branches(
                _DEEP_FORMULA, _record(), False, None, org_id='org1', rule_name='R',
            )
        self.assertIs(mock.call_args.args[1]['eval_capsule']['is_new'], False)


class LlmStatusDerivationTests(unittest.TestCase):
    """A None llm_result is ambiguous — the status splits 'off' from 'broken'."""

    def _status(self, llm_result, api_key):
        with patch('quopilot.config.ANTHROPIC_API_KEY', api_key), \
                patch('quopilot.storage.llm_fallbacks._writer.submit') as mock:
            record_llm_fallback(org_id='org1', rule_name='R', branch_index=1,
                                reason='too_deep', llm_result=llm_result)
        return mock.call_args.args[1]

    def test_none_without_key_is_no_api_key(self):
        doc = self._status(None, '')
        self.assertEqual(doc['llm_status'], 'no_api_key')
        self.assertIsNone(doc['llm_description'])
        self.assertIsNone(doc['llm_fix'])

    def test_none_with_key_is_failed(self):
        doc = self._status(None, 'sk-test')
        self.assertEqual(doc['llm_status'], 'failed')
        self.assertIsNone(doc['llm_description'])

    def test_dict_is_ok(self):
        doc = self._status({'description': 'd', 'fix': 'f'}, 'sk-test')
        self.assertEqual(doc['llm_status'], 'ok')
        self.assertEqual(doc['llm_description'], 'd')
        self.assertEqual(doc['llm_fix'], 'f')


class FieldRedactionTests(unittest.TestCase):
    """Only the branch's OWN fields are ever collected, then masked."""

    def test_off_branch_fields_never_collected(self):
        with patch('quopilot.config.LLM_FALLBACK_FIELD_REDACTION', 'rule-fields'), \
                patch('quopilot.storage.llm_fallbacks._writer.submit') as mock:
            record_llm_fallback(
                org_id='org1', rule_name='R', branch_index=1, reason='too_deep',
                branch_node=_DEEP_NODE,
                record=_record(Customer_Email__c='bob@acme.com',
                               Billing_Street__c='123 Main St'),
            )
        values = mock.call_args.args[1]['field_values']
        self.assertEqual(values, {'Amount': 100})
        # Not merely masked — the off-branch keys are absent entirely, and no
        # raw value leaks anywhere else in the doc.
        self.assertNotIn('Customer_Email__c', values)
        self.assertNotIn('Billing_Street__c', values)
        self.assertNotIn('bob@acme.com', repr(mock.call_args.args[1]))

    def test_off_branch_fields_absent_in_off_mode_too(self):
        # 'off' relaxes MASKING, not COLLECTION — the branch-scope narrowing is
        # structural, so unrelated PII still can't reach the doc.
        with patch('quopilot.config.LLM_FALLBACK_FIELD_REDACTION', 'off'), \
                patch('quopilot.storage.llm_fallbacks._writer.submit') as mock:
            record_llm_fallback(
                org_id='org1', rule_name='R', branch_index=1, reason='too_deep',
                branch_node=_DEEP_NODE,
                record=_record(Customer_Email__c='bob@acme.com'),
            )
        values = mock.call_args.args[1]['field_values']
        self.assertEqual(values, {'Amount': 100})
        self.assertNotIn('bob@acme.com', repr(mock.call_args.args[1]))

    def test_allowlisted_long_string_truncated(self):
        with patch('quopilot.config.LLM_FALLBACK_FIELD_REDACTION', 'rule-fields'):
            out = _redact_fields({'Amount': 'x' * 500}, {'Amount'})
        self.assertTrue(out['Amount'].endswith('…'))
        self.assertEqual(len(out['Amount']), 201)  # 200 + ellipsis

    def test_metadata_and_attributes_dropped(self):
        with patch('quopilot.config.LLM_FALLBACK_FIELD_REDACTION', 'rule-fields'):
            out = _redact_fields(
                {'Amount': 100, '_prior': {'Amount': 1}, '_field_types': {},
                 'attributes': {'type': 'SBQQ__Quote__c'}},
                {'Amount', '_prior', 'attributes'},
            )
        self.assertEqual(out, {'Amount': 100})

    def test_no_branch_node_collects_nothing(self):
        with patch('quopilot.storage.llm_fallbacks._writer.submit') as mock:
            record_llm_fallback(
                org_id='org1', rule_name='R', branch_index=1, reason='too_deep',
                branch_node=None, record=_record(Customer_Email__c='bob@acme.com'),
            )
        self.assertEqual(mock.call_args.args[1]['field_values'], {})


class HotPathIsolationTests(unittest.TestCase):
    """A logging failure must never alter or block the returned branch list."""

    def _assert_branches_intact(self, branches):
        self.assertEqual(len(branches), 1)
        self.assertEqual(branches[0]['index'], 1)
        self.assertIn('description', branches[0])

    def test_submit_raising_does_not_propagate(self):
        with patch('quopilot.config.ANTHROPIC_API_KEY', ''), \
                patch('quopilot.storage.llm_fallbacks._writer.submit',
                      side_effect=RuntimeError('pool is down')):
            branches = describe_triggered_branches(
                _DEEP_FORMULA, _record(), True, None, org_id='org1',
                rule_name='StressTest',
            )
        self._assert_branches_intact(branches)

    def test_record_llm_fallback_raising_does_not_propagate(self):
        with patch('quopilot.config.ANTHROPIC_API_KEY', ''), \
                patch('quopilot.storage.llm_fallbacks.record_llm_fallback',
                      side_effect=RuntimeError('boom')):
            branches = describe_triggered_branches(
                _DEEP_FORMULA, _record(), True, None, org_id='org1',
                rule_name='StressTest',
            )
        self._assert_branches_intact(branches)

    def test_insert_one_raising_is_swallowed_by_the_writer(self):
        # The pool-thread half of the contract: _write_llm_fallback owns the
        # Mongo exception so it can never surface anywhere.
        class _Boom:
            def insert_one(self, doc):
                raise RuntimeError('mongo down')

        with patch('quopilot.storage.llm_fallbacks.get_llm_fallback_events',
                   return_value=_Boom()):
            _write_llm_fallback({'org_id': 'org1', 'rule_name': 'R',
                                 'branch_index': 1})  # must not raise


class FiresWhenLlmFailsTests(unittest.TestCase):
    """The load-bearing decision: the trigger is `reason is not None`, NOT
    `source == 'llm'`. Determinism-failed + LLM-failed is invisible otherwise."""

    def test_logged_even_though_llm_returned_none(self):
        with patch('quopilot.config.ANTHROPIC_API_KEY', ''), \
                patch('quopilot.rules.formula.llm._llm_explain_branch',
                      return_value=None) as llm_mock, \
                patch('quopilot.storage.llm_fallbacks.record_llm_fallback') as mock:
            branches = describe_triggered_branches(
                _DEEP_FORMULA, _record(), True, None, org_id='org1',
                rule_name='StressTest', object_type='SBQQ__Quote__c',
            )

        llm_mock.assert_called_once()
        mock.assert_called_once()
        kwargs = mock.call_args.kwargs
        self.assertEqual(kwargs['reason'], 'too_deep')
        self.assertIsNone(kwargs['llm_result'])
        # The branch still renders deterministically to the user.
        self.assertEqual(branches[0]['source'], 'deterministic')

    def test_llm_status_no_api_key_when_key_absent(self):
        with patch('quopilot.config.ANTHROPIC_API_KEY', ''), \
                patch('quopilot.storage.llm_fallbacks._writer.submit') as mock:
            describe_triggered_branches(
                _DEEP_FORMULA, _record(), True, None, org_id='org1',
                rule_name='StressTest',
            )
        mock.assert_called_once()
        self.assertEqual(mock.call_args.args[1]['llm_status'], 'no_api_key')

    def test_llm_status_failed_when_key_present_but_call_fails(self):
        with patch('quopilot.config.ANTHROPIC_API_KEY', 'sk-test'), \
                patch('quopilot.rules.formula.llm._llm_explain_branch',
                      return_value=None), \
                patch('quopilot.storage.llm_fallbacks._writer.submit') as mock:
            describe_triggered_branches(
                _DEEP_FORMULA, _record(), True, None, org_id='org1',
                rule_name='StressTest',
            )
        mock.assert_called_once()
        self.assertEqual(mock.call_args.args[1]['llm_status'], 'failed')

    def test_adequate_branch_logs_nothing(self):
        with patch('quopilot.storage.llm_fallbacks.record_llm_fallback') as mock:
            branches = describe_triggered_branches(
                'Amount > 50', _record(), True, None, org_id='org1', rule_name='R',
            )
        self.assertEqual(len(branches), 1)
        mock.assert_not_called()


class IdentityThreadingTests(unittest.TestCase):
    """get_validation_error_details forwards stable identity + attribution."""

    def test_identity_reaches_the_writer(self):
        rule = {'name': 'DeepRule', 'formula': _DEEP_FORMULA,
                'error_message': 'Amount too high'}
        with patch('quopilot.config.ANTHROPIC_API_KEY', ''), \
                patch('quopilot.storage.llm_fallbacks.record_llm_fallback') as mock:
            errors = get_validation_error_details(
                _record(), [rule], is_new=True, label_map={}, org_id='org1',
                salesforce_user_id='005x', record_id='a0q1',
            )

        self.assertEqual(len(errors), 1)
        mock.assert_called_once()
        kwargs = mock.call_args.kwargs
        self.assertEqual(kwargs['org_id'], 'org1')
        self.assertEqual(kwargs['rule_name'], 'DeepRule')
        self.assertEqual(kwargs['branch_index'], 1)
        self.assertEqual(kwargs['object_type'], 'SBQQ__Quote__c')
        self.assertEqual(kwargs['salesforce_user_id'], '005x')
        self.assertEqual(kwargs['record_id'], 'a0q1')

    def test_object_type_falls_back_to_the_record(self):
        # tools/ harnesses call describe_triggered_branches directly without an
        # object_type; the record's attributes block still supplies it.
        with patch('quopilot.config.ANTHROPIC_API_KEY', ''), \
                patch('quopilot.storage.llm_fallbacks.record_llm_fallback') as mock:
            describe_triggered_branches(
                _DEEP_FORMULA, _record(), True, None, org_id='org1', rule_name='R',
            )
        self.assertEqual(mock.call_args.kwargs['object_type'], 'SBQQ__Quote__c')


class ConfigKnobTests(unittest.TestCase):
    def test_retention_defaults_to_90_days(self):
        from quopilot import config
        self.assertEqual(config.LLM_FALLBACK_RETENTION_SECONDS, 90 * 24 * 60 * 60)

    def test_redaction_defaults_to_rule_fields(self):
        from quopilot import config
        self.assertEqual(config.LLM_FALLBACK_FIELD_REDACTION, 'rule-fields')


if __name__ == '__main__':
    unittest.main()
