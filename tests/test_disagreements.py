"""Unit tests for the SF/quopilot disagreement detection scaffold.

These tests exercise the in-process logic only — the Mongo writer is patched
out so they don't depend on a live DB. Integration with the real collection
is covered by manual smoke-testing in dev.
"""

import unittest
from unittest.mock import patch

from quopilot.rules.validation import (
    _health_predictions,
    _pop_health_prediction,
    _store_health_prediction,
    report_save_completed,
)
from quopilot.storage.disagreements import (
    _redact_record,
    _summarize_errors,
    record_disagreement,
)


class HealthPredictionCacheTests(unittest.TestCase):
    """The cache that powers the false-positive detector."""

    def setUp(self):
        _health_predictions.clear()

    def test_store_and_pop_roundtrips_prediction(self):
        _store_health_prediction(
            'org1', 'SBQQ__Quote__c', 'a0q123',
            failing=[{'rule': 'StressTest', 'message': 'fail'}],
            record_fingerprint='abc123',
            salesforce_user_id='005xxx',
        )
        entry = _pop_health_prediction('org1', 'a0q123')
        self.assertIsNotNone(entry)
        self.assertEqual(entry['failing'], [{'rule': 'StressTest', 'message': 'fail'}])
        self.assertEqual(entry['salesforce_user_id'], '005xxx')

    def test_pop_clears_the_entry(self):
        _store_health_prediction('org1', 'SBQQ__Quote__c', 'a0q123',
                                 failing=[{'rule': 'X'}], record_fingerprint='abc',
                                 salesforce_user_id=None)
        self.assertIsNotNone(_pop_health_prediction('org1', 'a0q123'))
        # Second pop returns None — prevents double-logging.
        self.assertIsNone(_pop_health_prediction('org1', 'a0q123'))

    def test_pop_missing_returns_none(self):
        self.assertIsNone(_pop_health_prediction('org1', 'nonexistent'))

    def test_new_prediction_overwrites_prior_for_same_record(self):
        _store_health_prediction('org1', 'SBQQ__Quote__c', 'a0q123',
                                 failing=[{'rule': 'Old'}], record_fingerprint='fp1',
                                 salesforce_user_id=None)
        _store_health_prediction('org1', 'SBQQ__Quote__c', 'a0q123',
                                 failing=[{'rule': 'New'}], record_fingerprint='fp2',
                                 salesforce_user_id=None)
        entry = _pop_health_prediction('org1', 'a0q123')
        self.assertEqual(entry['failing'], [{'rule': 'New'}])
        self.assertEqual(entry['record_fingerprint'], 'fp2')

    def test_store_with_no_record_id_is_noop(self):
        _store_health_prediction('org1', 'SBQQ__Quote__c', None,
                                 failing=[{'rule': 'X'}], record_fingerprint='abc',
                                 salesforce_user_id=None)
        self.assertEqual(_health_predictions, {})

    def test_predictions_isolated_per_org(self):
        _store_health_prediction('org1', 'SBQQ__Quote__c', 'a0q123',
                                 failing=[{'rule': 'A'}], record_fingerprint='fp',
                                 salesforce_user_id=None)
        _store_health_prediction('org2', 'SBQQ__Quote__c', 'a0q123',
                                 failing=[{'rule': 'B'}], record_fingerprint='fp',
                                 salesforce_user_id=None)
        self.assertEqual(_pop_health_prediction('org1', 'a0q123')['failing'],
                         [{'rule': 'A'}])
        self.assertEqual(_pop_health_prediction('org2', 'a0q123')['failing'],
                         [{'rule': 'B'}])


class ReportSaveCompletedTests(unittest.TestCase):
    """The hook the /api/save-completed endpoint calls."""

    def setUp(self):
        _health_predictions.clear()

    def test_no_prediction_returns_none(self):
        # User saved a record we never proactively health-checked. Nothing to log.
        with patch('quopilot.rules.validation.record_disagreement') as mock:
            result = report_save_completed(
                org_id='org1', object_type='SBQQ__Quote__c', record_id='a0q123',
            )
        self.assertIsNone(result)
        mock.assert_not_called()

    def test_empty_failing_prediction_does_not_log_fp(self):
        # Predicted green, saved cleanly — agreement, no disagreement to log.
        _store_health_prediction('org1', 'SBQQ__Quote__c', 'a0q123',
                                 failing=[], record_fingerprint='fp',
                                 salesforce_user_id=None)
        with patch('quopilot.rules.validation.record_disagreement') as mock:
            result = report_save_completed(
                org_id='org1', object_type='SBQQ__Quote__c', record_id='a0q123',
            )
        self.assertIsNone(result)
        mock.assert_not_called()

    def test_non_empty_failing_prediction_logs_fp(self):
        # Predicted failures, saved cleanly — that's a false positive.
        _store_health_prediction('org1', 'SBQQ__Quote__c', 'a0q123',
                                 failing=[{'rule': 'StressTest', 'message': 'x'},
                                          {'rule': 'OtherRule', 'message': 'y'}],
                                 record_fingerprint='fp',
                                 salesforce_user_id='005xxx')
        with patch('quopilot.rules.validation.record_disagreement') as mock:
            result = report_save_completed(
                org_id='org1', object_type='SBQQ__Quote__c', record_id='a0q123',
            )
        self.assertEqual(result['predicted_count'], 2)
        self.assertEqual(set(result['rule_names']), {'StressTest', 'OtherRule'})
        mock.assert_called_once()
        kwargs = mock.call_args.kwargs
        self.assertEqual(kwargs['kind'], 'false_positive')
        self.assertEqual(kwargs['org_id'], 'org1')
        self.assertEqual(kwargs['record_id'], 'a0q123')
        self.assertEqual(set(kwargs['rule_names']), {'StressTest', 'OtherRule'})
        # dedup_key includes the record_fingerprint so identical states de-dup
        self.assertIn('fp', kwargs['dedup_key'])
        # salesforce_user_id falls back to the prediction's when not overridden
        self.assertEqual(kwargs['salesforce_user_id'], '005xxx')

    def test_fp_call_clears_prediction(self):
        # After logging, the entry is consumed — a second call no-ops.
        _store_health_prediction('org1', 'SBQQ__Quote__c', 'a0q123',
                                 failing=[{'rule': 'X'}], record_fingerprint='fp',
                                 salesforce_user_id=None)
        with patch('quopilot.rules.validation.record_disagreement'):
            report_save_completed(org_id='org1', object_type='SBQQ__Quote__c',
                                  record_id='a0q123')
            second = report_save_completed(org_id='org1', object_type='SBQQ__Quote__c',
                                           record_id='a0q123')
        self.assertIsNone(second)


class RecordRedactionTests(unittest.TestCase):
    """Privacy guardrail: don't log underscore metadata or absurdly long strings."""

    def test_strips_underscore_prefixed_keys(self):
        out = _redact_record({
            'SBQQ__BillingCity__c': 'San Diego',
            '_prior': {'SBQQ__Primary__c': True},
            '_hydrated_fields': ['x'],
            '_field_types': {'a': 'string'},
        })
        self.assertEqual(out, {'SBQQ__BillingCity__c': 'San Diego'})

    def test_strips_attributes_key(self):
        out = _redact_record({
            'attributes': {'type': 'SBQQ__Quote__c'},
            'Name': 'Q-001',
        })
        self.assertEqual(out, {'Name': 'Q-001'})

    def test_truncates_long_strings(self):
        long_str = 'x' * 500
        out = _redact_record({'Notes': long_str})
        self.assertTrue(out['Notes'].endswith('…'))
        self.assertEqual(len(out['Notes']), 201)  # 200 + ellipsis

    def test_short_strings_unchanged(self):
        out = _redact_record({'Name': 'short'})
        self.assertEqual(out['Name'], 'short')

    def test_non_string_values_unchanged(self):
        out = _redact_record({'IsActive': True, 'Discount': 0.15, 'Count': None})
        self.assertEqual(out, {'IsActive': True, 'Discount': 0.15, 'Count': None})


class ErrorSummaryTests(unittest.TestCase):
    def test_summarize_keeps_rule_and_truncates_message(self):
        out = _summarize_errors([
            {'rule': 'StressTest', 'message': 'x' * 400, 'fields': [...], 'extra': 'noise'},
        ])
        self.assertEqual(out[0]['rule'], 'StressTest')
        self.assertEqual(len(out[0]['message']), 300)
        self.assertNotIn('extra', out[0])

    def test_summarize_falls_back_to_error_message_when_message_absent(self):
        out = _summarize_errors([{'rule': 'X', 'error_message': 'fallback text'}])
        self.assertEqual(out[0]['message'], 'fallback text')

    def test_summarize_handles_empty_list(self):
        self.assertEqual(_summarize_errors([]), [])


class RecordDisagreementValidationTests(unittest.TestCase):
    """Top-level validation in record_disagreement — invalid kinds, missing org."""

    def test_no_op_without_org_id(self):
        with patch('quopilot.storage.disagreements._writer.submit') as mock:
            record_disagreement(kind='false_negative', org_id=None,
                                object_type='SBQQ__Quote__c', record_id='a0q123')
        mock.assert_not_called()

    def test_no_op_on_invalid_kind(self):
        with patch('quopilot.storage.disagreements._writer.submit') as mock:
            record_disagreement(kind='unknown_kind', org_id='org1',
                                object_type='SBQQ__Quote__c', record_id='a0q123')
        mock.assert_not_called()

    def test_writes_when_valid(self):
        with patch('quopilot.storage.disagreements._writer.submit') as mock:
            record_disagreement(
                kind='false_negative', org_id='org1',
                object_type='SBQQ__Quote__c', record_id='a0q123',
                sf_error_messages=['some error'],
                rule_names=['RuleA'],
            )
        mock.assert_called_once()
        doc = mock.call_args.args[1]   # (_write_disagreement, doc)
        self.assertEqual(doc['kind'], 'false_negative')
        self.assertEqual(doc['org_id'], 'org1')
        self.assertEqual(doc['rule_names'], ['RuleA'])
        self.assertEqual(doc['sf_error_messages'], ['some error'])


if __name__ == '__main__':
    unittest.main()
