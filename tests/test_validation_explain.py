"""Tests for validation explain fallbacks when scrape and Salesforce disagree."""

import unittest
from unittest.mock import patch

from quopilot.rules.formula import (
    build_trusted_rule_explanations,
    evaluate,
    parse_formula,
)
from quopilot.rules.validation import payload_to_record, _resolve_eval_mismatch


ASIA_CANT_BE_HOT = {
    "name": "AsiaCantBeHot",
    "formula": "IF( AND(TEXT(Global_Region__c ) = \"Asia\" ,ISPICKVAL(Rating, \"Hot\")),TRUE,FALSE)",
    "error_message": "AsiaCantBeHot",
}


class PayloadMappingTests(unittest.TestCase):
    def test_api_name_from_extension_payload(self):
        payload = {
            "objectType": "Account",
            "recordId": "001xx",
            "allFields": [
                {"label": "Account Rating", "apiName": "Rating", "value": "Hot"},
            ],
        }
        record = payload_to_record(payload, label_map={"Account Rating": "Rating"})
        self.assertEqual(record["Rating"], "Hot")

    def test_fuzzy_label_maps_rating(self):
        payload = {
            "objectType": "Account",
            "recordId": "001xx",
            "allFields": [{"label": "Rating", "value": "Hot"}],
        }
        record = payload_to_record(payload, label_map={"Account Rating": "Rating"})
        self.assertEqual(record["Rating"], "Hot")


class TrustedExplainTests(unittest.TestCase):
    def test_trusted_explain_when_evaluate_false(self):
        record = {
            "attributes": {"type": "Account"},
            "Global_Region__c": "Asia",
            "Rating": "Warm",
        }
        self.assertFalse(
            evaluate(parse_formula(ASIA_CANT_BE_HOT["formula"]), record, is_new=False)
        )
        errors = build_trusted_rule_explanations(
            record, [ASIA_CANT_BE_HOT], is_new=False, label_map=None,
        )
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["rule"], "AsiaCantBeHot")
        self.assertTrue(errors[0]["triggered_branches"])
        self.assertTrue(errors[0]["fields"])


class ResolveMismatchTests(unittest.TestCase):
    @patch("quopilot.rules.validation._fetch_persisted_values")
    def test_sf_only_retry_matches_when_scrape_wrong(self, mock_fetch):
        mock_fetch.return_value = {
            "Global_Region__c": "Asia",
            "Rating": "Hot",
        }
        scraped = {
            "attributes": {"type": "Account"},
            "Id": "001bm00001j1WTFAA2",
            "Rating": "Warm",
            "Global Region": "Asia",
        }
        errors, _ = _resolve_eval_mismatch(
            scraped,
            "001bm00001j1WTFAA2",
            "Account",
            "org1",
            [ASIA_CANT_BE_HOT],
            [ASIA_CANT_BE_HOT],
            is_new=False,
            api_to_label={"Rating": "Account Rating", "Global_Region__c": "Global Region"},
        )
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["rule"], "AsiaCantBeHot")
        self.assertNotIn("unmatched", errors[0])
