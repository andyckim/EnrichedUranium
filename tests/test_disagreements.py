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


class RecordRedactionOffModeTests(unittest.TestCase):
    """DISAGREEMENT_FIELD_REDACTION="off": legacy truncate-only, no masking."""

    def setUp(self):
        p = patch('quopilot.config.DISAGREEMENT_FIELD_REDACTION', 'off')
        p.start()
        self.addCleanup(p.stop)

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
        out = _redact_record({'Notes': 'x' * 500})
        self.assertTrue(out['Notes'].endswith('…'))
        self.assertEqual(len(out['Notes']), 201)  # 200 + ellipsis

    def test_values_kept_unmasked(self):
        out = _redact_record({'IsActive': True, 'Discount': 0.15, 'Count': None,
                              'Name': 'short'})
        self.assertEqual(out, {'IsActive': True, 'Discount': 0.15, 'Count': None,
                               'Name': 'short'})


class RecordRedactionRuleFieldsModeTests(unittest.TestCase):
    """DISAGREEMENT_FIELD_REDACTION="rule-fields": keep allowlisted values,
    mask the rest to name+shape; metadata still stripped, kept strings truncated."""

    def setUp(self):
        p = patch('quopilot.config.DISAGREEMENT_FIELD_REDACTION', 'rule-fields')
        p.start()
        self.addCleanup(p.stop)

    def test_allowlisted_fields_keep_values(self):
        out = _redact_record(
            {'SBQQ__CustomerDiscount__c': 45, 'SBQQ__BillingCity__c': 'San Diego'},
            allowlist_fields={'SBQQ__CustomerDiscount__c'},
        )
        self.assertEqual(out['SBQQ__CustomerDiscount__c'], 45)

    def test_non_allowlisted_fields_become_shape_tokens(self):
        out = _redact_record(
            {'SBQQ__CustomerDiscount__c': 45, 'SBQQ__BillingCity__c': 'San Diego'},
            allowlist_fields={'SBQQ__CustomerDiscount__c'},
        )
        self.assertEqual(out['SBQQ__BillingCity__c'], '<redacted:type=str,len=9>')

    def test_keys_retained_for_masked_fields(self):
        out = _redact_record(
            {'SBQQ__CustomerDiscount__c': 45, 'SBQQ__BillingCity__c': 'San Diego'},
            allowlist_fields={'SBQQ__CustomerDiscount__c'},
        )
        self.assertEqual(set(out.keys()),
                         {'SBQQ__CustomerDiscount__c', 'SBQQ__BillingCity__c'})

    def test_metadata_and_attributes_still_dropped(self):
        out = _redact_record(
            {
                'SBQQ__CustomerDiscount__c': 45,
                '_prior': {'SBQQ__Primary__c': True},
                '_field_types': {'a': 'string'},
                'attributes': {'type': 'SBQQ__Quote__c'},
            },
            allowlist_fields={'SBQQ__CustomerDiscount__c'},
        )
        self.assertEqual(out, {'SBQQ__CustomerDiscount__c': 45})

    def test_allowlisted_long_string_still_truncated(self):
        out = _redact_record(
            {'Notes': 'x' * 500},
            allowlist_fields={'Notes'},
        )
        self.assertTrue(out['Notes'].endswith('…'))
        self.assertEqual(len(out['Notes']), 201)

    def test_no_allowlist_masks_everything(self):
        # rule-fields default with no caller-supplied allowlist → redact-on.
        out = _redact_record({'SBQQ__BillingCity__c': 'San Diego', 'Discount': 45})
        self.assertEqual(out['SBQQ__BillingCity__c'], '<redacted:type=str,len=9>')
        self.assertEqual(out['Discount'], '<redacted:type=int>')


class RecordRedactionStaticAllowlistModeTests(unittest.TestCase):
    """DISAGREEMENT_FIELD_REDACTION set to a comma-separated static API-name list."""

    def setUp(self):
        p = patch('quopilot.config.DISAGREEMENT_FIELD_REDACTION',
                  'SBQQ__CustomerDiscount__c, SBQQ__Status__c')
        p.start()
        self.addCleanup(p.stop)

    def test_static_listed_fields_kept_others_masked(self):
        out = _redact_record({
            'SBQQ__CustomerDiscount__c': 45,
            'SBQQ__Status__c': 'Draft',
            'SBQQ__BillingCity__c': 'San Diego',
        })
        self.assertEqual(out['SBQQ__CustomerDiscount__c'], 45)
        self.assertEqual(out['SBQQ__Status__c'], 'Draft')
        self.assertEqual(out['SBQQ__BillingCity__c'], '<redacted:type=str,len=9>')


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


class RecordDisagreementCallSiteRedactionTests(unittest.TestCase):
    """record_disagreement threads allowlist_fields into the redactor so the
    persisted doc's record_state masks non-allowlisted fields."""

    def test_allowlist_fields_masks_non_allowlisted_in_persisted_doc(self):
        with patch('quopilot.config.DISAGREEMENT_FIELD_REDACTION', 'rule-fields'), \
                patch('quopilot.storage.disagreements._writer.submit') as mock:
            record_disagreement(
                kind='false_negative', org_id='org1',
                object_type='SBQQ__Quote__c', record_id='a0q123',
                rule_names=['RuleA'],
                record_state={
                    'SBQQ__CustomerDiscount__c': 45,
                    'SBQQ__BillingCity__c': 'San Diego',
                    '_prior': {'x': 1},
                },
                allowlist_fields={'SBQQ__CustomerDiscount__c'},
            )
        mock.assert_called_once()
        doc = mock.call_args.args[1]  # (_write_disagreement, doc)
        state = doc['record_state']
        self.assertEqual(state['SBQQ__CustomerDiscount__c'], 45)
        self.assertEqual(state['SBQQ__BillingCity__c'], '<redacted:type=str,len=9>')
        self.assertNotIn('_prior', state)


class ConfigKnobTests(unittest.TestCase):
    """The docstring-promised knob now actually exists with the right default."""

    def test_redaction_knob_exists_and_defaults_to_rule_fields(self):
        from quopilot import config
        self.assertTrue(hasattr(config, 'DISAGREEMENT_FIELD_REDACTION'))
        self.assertEqual(config.DISAGREEMENT_FIELD_REDACTION, 'rule-fields')


if __name__ == '__main__':
    unittest.main()
