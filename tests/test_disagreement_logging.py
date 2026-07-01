import unittest

from quopilot.rules.validation import _log_evaluator_disagreement_diagnostic

# Unique sentinels that would only appear if a raw value were logged.
_DISCOUNT = "SENTINEL_DISCOUNT_9931"
_COUNTRY = "SENTINEL_COUNTRY_ZZ"
_STATE = "SENTINEL_STATE_QQ"
_STATUS = "SENTINEL_STATUS_WOBBLE"


class DisagreementDiagnosticRedactionTests(unittest.TestCase):
    def _run(self):
        record = {
            'SBQQ__CustomerDiscount__c': _DISCOUNT,
            'SBQQ__BillingCountry__c': _COUNTRY,
            'SBQQ__BillingState__c': _STATE,
            'SBQQ__ShippingCountry__c': _COUNTRY,
            'SBQQ__ShippingState__c': _STATE,
            'SBQQ__Primary__c': True,
            'SBQQ__Status__c': _STATUS,
            '_prior': {'SBQQ__Status__c': "SENTINEL_PRIOR_STALE"},
        }
        rules = [{'name': 'DiscountGuard',
                  'formula': 'SBQQ__CustomerDiscount__c > 50'}]
        with self.assertLogs('quopilot.rules.validation', level='WARNING') as cm:
            _log_evaluator_disagreement_diagnostic(
                record, rules, error_messages=['some SF toast'],
                is_new=False, org_id=None,            # org_id=None => no Mongo write
                object_type='SBQQ__Quote__c', record_id=None,
            )
        return "\n".join(cm.output)

    def test_no_raw_field_values_leak_to_logs(self):
        blob = self._run()
        for sentinel in (_DISCOUNT, _COUNTRY, _STATE, _STATUS, "SENTINEL_PRIOR_STALE"):
            self.assertNotIn(sentinel, blob)

    def test_diagnostic_value_preserved(self):
        blob = self._run()
        # Field NAMES and rule names still present (triage signal preserved).
        self.assertIn('SBQQ__CustomerDiscount__c', blob)
        self.assertIn('SBQQ__Status__c', blob)
        self.assertIn('DiscountGuard', blob)
        # Structural shape emitted instead of the value.
        self.assertIn('present(type=', blob)


if __name__ == '__main__':
    unittest.main()
