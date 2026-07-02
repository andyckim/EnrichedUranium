"""Jira escalation field scoping (privacy).

The escalation ticket's "Field Values at Time of Error" table must carry ONLY
the fired rule's referenced field values — the unsaved page values a triager
genuinely needs and can't recover from the saved SF record — and drop every
other scraped field. When the rule's fields can't be resolved, the table is
omitted entirely (privacy-safe), never falling back to the full scraped set.

Hermetic: seeds the in-memory cache directly; no SF/network/live Mongo.
"""

import unittest

from quopilot.jira import (
    _build_description,
    _filter_fields_by_allowlist,
    _resolve_rule_field_apis,
)
from quopilot.storage import cache

OBJ = "SBQQ__Quote__c"
ORG = "00DTEST000000001"


def _collect_text(node, out):
    """Walk an ADF doc collecting every `text` leaf."""
    if isinstance(node, dict):
        if node.get("type") == "text":
            out.append(node.get("text", ""))
        for child in node.get("content", []) or []:
            _collect_text(child, out)
    elif isinstance(node, list):
        for child in node:
            _collect_text(child, out)


def _has_table(doc):
    return any(c.get("type") == "expand" for c in doc["content"])


class FilterReconciliationTests(unittest.TestCase):
    """Pure label↔API reconciliation — no cache, small fixture."""

    def test_keeps_only_allowlisted_fields_via_label_map(self):
        all_fields = [
            {"label": "Discount (%)", "value": "45"},
            {"label": "Billing Country", "value": "France"},
            {"label": "Contact Email", "value": "a@b.com"},
        ]
        label_map = {
            "Discount (%)": "SBQQ__Discount__c",
            "Billing Country": "BillingCountry",
            "Contact Email": "Email__c",
        }
        allowlist = {"SBQQ__Discount__c"}

        kept = _filter_fields_by_allowlist(all_fields, allowlist, label_map)

        self.assertEqual(kept, [{"label": "Discount (%)", "value": "45"}])

    def test_label_itself_matches_when_already_api_name(self):
        all_fields = [{"label": "SBQQ__Discount__c", "value": "45"}]
        kept = _filter_fields_by_allowlist(all_fields, {"SBQQ__Discount__c"}, {})
        self.assertEqual(kept, all_fields)

    def test_unlabeled_fields_dropped(self):
        all_fields = [{"value": "orphan"}, {"label": "", "value": "x"}]
        kept = _filter_fields_by_allowlist(all_fields, {"anything"}, {})
        self.assertEqual(kept, [])


class ResolveRuleFieldApisTests(unittest.TestCase):
    def setUp(self):
        cache.store_validation_rules(
            OBJ,
            [{
                "name": "Discount_Too_High",
                "formula": "SBQQ__Discount__c > 40",
                "error_message": "Discount exceeds limit",
            }],
            org_id=ORG,
        )

    def test_resolves_referenced_fields(self):
        apis = _resolve_rule_field_apis("Discount_Too_High", OBJ, ORG)
        self.assertEqual(apis, {"SBQQ__Discount__c"})

    def test_none_when_object_type_missing(self):
        self.assertIsNone(_resolve_rule_field_apis("Discount_Too_High", None, ORG))

    def test_none_when_rule_not_cached(self):
        self.assertIsNone(_resolve_rule_field_apis("No_Such_Rule", OBJ, ORG))


class BuildDescriptionScopingTests(unittest.TestCase):
    def setUp(self):
        cache.store_validation_rules(
            OBJ,
            [{
                "name": "Discount_Too_High",
                "formula": "SBQQ__Discount__c > 40",
                "error_message": "Discount exceeds limit",
            }],
            org_id=ORG,
        )
        cache.store_field_metadata(
            OBJ,
            {
                "Discount (%)": "SBQQ__Discount__c",
                "Billing Country": "BillingCountry",
                "Contact Email": "Email__c",
            },
            org_id=ORG,
        )
        self.all_fields = [
            {"label": "Discount (%)", "value": "45"},
            {"label": "Billing Country", "value": "France"},
            {"label": "Contact Email", "value": "rep@customer.com"},
        ]

    def test_table_scoped_to_rule_fields_only(self):
        doc = _build_description(
            "a010000000000001AAA", "Discount_Too_High", self.all_fields,
            object_type=OBJ, org_id=ORG, error_message="Discount exceeds limit",
        )
        texts = []
        _collect_text(doc, texts)
        blob = "\n".join(texts)

        # Rule-referenced field kept with its value.
        self.assertIn("Discount (%)", blob)
        self.assertIn("45", blob)
        # Unrelated scraped fields dropped entirely — not even the label.
        self.assertNotIn("Billing Country", blob)
        self.assertNotIn("France", blob)
        self.assertNotIn("Contact Email", blob)
        self.assertNotIn("rep@customer.com", blob)
        # Always-kept context.
        self.assertIn("a010000000000001AAA", blob)
        self.assertIn("Discount_Too_High", blob)
        self.assertIn("Discount exceeds limit", blob)
        self.assertTrue(_has_table(doc))

    def test_table_omitted_when_rule_unresolved(self):
        # object_type omitted → allowlist can't be resolved → no table, but
        # record_id / rule / error still present. No scraped values leak.
        doc = _build_description(
            "a010000000000001AAA", "Discount_Too_High", self.all_fields,
            object_type=None, org_id=ORG, error_message="Discount exceeds limit",
        )
        texts = []
        _collect_text(doc, texts)
        blob = "\n".join(texts)

        self.assertFalse(_has_table(doc))
        self.assertNotIn("France", blob)
        self.assertNotIn("rep@customer.com", blob)
        self.assertNotIn("45", blob)
        self.assertIn("a010000000000001AAA", blob)
        self.assertIn("Discount_Too_High", blob)
        self.assertIn("Discount exceeds limit", blob)

    def test_table_omitted_when_no_scraped_field_matches(self):
        doc = _build_description(
            "a010000000000001AAA", "Discount_Too_High",
            [{"label": "Billing Country", "value": "France"}],
            object_type=OBJ, org_id=ORG,
        )
        self.assertFalse(_has_table(doc))
        texts = []
        _collect_text(doc, texts)
        self.assertNotIn("France", "\n".join(texts))


if __name__ == "__main__":
    unittest.main()
