"""Unit tests for the shared record-minimization helper (quopilot.privacy).

Pure dict-in / dict-out — no SF, network, or Mongo.
"""

import unittest

from quopilot.privacy import mask_record


class AllowlistModeTests(unittest.TestCase):
    """allowlist keeps values (truncated); everything else → shape token."""

    def test_allowlisted_values_kept(self):
        out = mask_record(
            {"SBQQ__CustomerDiscount__c": 45, "SBQQ__BillingCity__c": "San Diego"},
            allowlist={"SBQQ__CustomerDiscount__c"},
        )
        self.assertEqual(out["SBQQ__CustomerDiscount__c"], 45)

    def test_non_allowlisted_string_becomes_shape_token(self):
        out = mask_record(
            {"SBQQ__BillingCity__c": "San Diego"},
            allowlist={"SBQQ__CustomerDiscount__c"},
        )
        self.assertEqual(out["SBQQ__BillingCity__c"], "<redacted:type=str,len=9>")

    def test_non_allowlisted_null_becomes_null_token(self):
        out = mask_record({"SBQQ__BillingCity__c": None}, allowlist=set())
        self.assertEqual(out["SBQQ__BillingCity__c"], "<redacted:null>")

    def test_non_allowlisted_non_string_reports_type(self):
        out = mask_record({"IsActive": True, "Count": 7}, allowlist=set())
        self.assertEqual(out["IsActive"], "<redacted:type=bool>")
        self.assertEqual(out["Count"], "<redacted:type=int>")

    def test_key_always_retained(self):
        out = mask_record(
            {"a": "keep", "b": "mask", "c": None},
            allowlist={"a"},
        )
        self.assertEqual(set(out.keys()), {"a", "b", "c"})

    def test_allowlisted_long_string_truncated_to_200(self):
        out = mask_record({"Notes": "x" * 500}, allowlist={"Notes"})
        self.assertTrue(out["Notes"].endswith("…"))
        self.assertEqual(len(out["Notes"]), 201)  # 200 + ellipsis

    def test_empty_allowlist_masks_everything(self):
        out = mask_record({"a": "one", "b": 2}, allowlist=set())
        self.assertEqual(out["a"], "<redacted:type=str,len=3>")
        self.assertEqual(out["b"], "<redacted:type=int>")

    def test_keep_shape_false_uses_bare_redacted(self):
        out = mask_record({"a": "one"}, allowlist=set(), keep_shape=False)
        self.assertEqual(out["a"], "<redacted>")


class DenylistModeTests(unittest.TestCase):
    """denylist masks matching keys, passes the rest through (truncated)."""

    def test_matching_keys_masked(self):
        out = mask_record(
            {"SBQQ__BillingCity__c": "San Diego", "SBQQ__CustomerDiscount__c": 45},
            denylist_patterns=["billing"],
        )
        self.assertEqual(out["SBQQ__BillingCity__c"], "<redacted>")

    def test_non_matching_keys_pass_through(self):
        out = mask_record(
            {"SBQQ__BillingCity__c": "San Diego", "SBQQ__CustomerDiscount__c": 45},
            denylist_patterns=["billing"],
        )
        self.assertEqual(out["SBQQ__CustomerDiscount__c"], 45)

    def test_match_is_case_insensitive(self):
        out = mask_record({"CustomerName": "Acme"}, denylist_patterns=["customer"])
        self.assertEqual(out["CustomerName"], "<redacted>")

    def test_non_matching_long_string_truncated(self):
        out = mask_record({"Notes": "x" * 500}, denylist_patterns=["billing"])
        self.assertEqual(len(out["Notes"]), 201)

    def test_key_always_retained(self):
        out = mask_record(
            {"email": "a@b.com", "qty": 3}, denylist_patterns=["email"]
        )
        self.assertEqual(set(out.keys()), {"email", "qty"})


class NoPolicyTests(unittest.TestCase):
    """No allowlist and no denylist → pass values through, truncating strings."""

    def test_values_pass_through(self):
        out = mask_record({"a": "one", "b": 2, "c": None})
        self.assertEqual(out, {"a": "one", "b": 2, "c": None})

    def test_long_string_truncated(self):
        out = mask_record({"Notes": "x" * 500})
        self.assertEqual(len(out["Notes"]), 201)


class AllowlistPrecedenceTests(unittest.TestCase):
    """allowlist wins over denylist_patterns when both are given."""

    def test_allowlist_takes_precedence(self):
        out = mask_record(
            {"billing": "X", "discount": 45},
            allowlist={"discount"},
            denylist_patterns=["billing"],
        )
        # allowlist branch: discount kept, billing → shape token (not "<redacted>")
        self.assertEqual(out["discount"], 45)
        self.assertEqual(out["billing"], "<redacted:type=str,len=1>")


if __name__ == "__main__":
    unittest.main()
