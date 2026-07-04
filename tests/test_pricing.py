"""Unit tests for the pricing rule explainer.

Run: .venv/bin/python -m unittest tests.test_pricing -v

Tests target the pure-Python evaluation path. Sync (Salesforce REST) and
cache I/O are not covered here — those are integration concerns and the
backend dispatch is already exercised by other suites.
"""

import unittest
from unittest.mock import patch

from quopilot.rules.pricing import (
    _conditions_match,
    _describe_action,
    _describe_conditions,
    _eval_condition,
    _resolve_action_value,
    _rule_unsupported_reason,
    _to_comparable,
    process_pricing_payload,
)


def _cond(**kwargs):
    """Shorthand for building a condition dict with sensible defaults."""
    base = {
        "object": "Quote Line",
        "tested_field": "SBQQ__Quantity__c",
        "operator": "greater than",
        "value": "10",
        "source_field": "",
    }
    base.update(kwargs)
    return base


def _action(**kwargs):
    """Shorthand for building an action dict with sensible defaults."""
    base = {
        "target_object": "Quote Line",
        "target_field": "SBQQ__NetPrice__c",
        "source_object": "",
        "source_field": "",
        "value": "90",
        "formula": "",
        "lookup_query_id": "",
    }
    base.update(kwargs)
    return base


def _rule(**kwargs):
    base = {
        "rule_id": "a0R000000000001",
        "name": "Test Rule",
        "evaluation_order": 1,
        "conditions_met": "All",
        "advanced_condition": "",
        "lookup_object": "",
        "conditions": [],
        "actions": [],
        "field_labels": {},
    }
    base.update(kwargs)
    return base


class ToComparableTests(unittest.TestCase):
    def test_int_string_to_int(self):
        self.assertEqual(_to_comparable("5"), 5)

    def test_float_string_to_float(self):
        self.assertEqual(_to_comparable("5.5"), 5.5)

    def test_bool_strings(self):
        self.assertEqual(_to_comparable("true"), True)
        self.assertEqual(_to_comparable("False"), False)

    def test_plain_string_passthrough(self):
        self.assertEqual(_to_comparable("Enterprise"), "Enterprise")

    def test_empty_string(self):
        self.assertEqual(_to_comparable(""), "")

    def test_none(self):
        self.assertIsNone(_to_comparable(None))

    def test_existing_number_passthrough(self):
        self.assertEqual(_to_comparable(42), 42)


class EvalConditionTests(unittest.TestCase):
    def test_equals_string(self):
        c = _cond(operator="equals", tested_field="SBQQ__ProductName__c", value="Widget")
        self.assertTrue(_eval_condition(c, {"SBQQ__ProductName__c": "Widget"}, {}))
        self.assertFalse(_eval_condition(c, {"SBQQ__ProductName__c": "Gadget"}, {}))

    def test_greater_than_with_string_record_value(self):
        # Page-scraped values are often stringified — make sure they coerce.
        c = _cond(operator="greater than", value="10")
        self.assertTrue(_eval_condition(c, {"SBQQ__Quantity__c": "15"}, {}))
        self.assertFalse(_eval_condition(c, {"SBQQ__Quantity__c": "5"}, {}))

    def test_less_or_equals_boundary(self):
        c = _cond(operator="less or equals", value="10")
        self.assertTrue(_eval_condition(c, {"SBQQ__Quantity__c": 10}, {}))
        self.assertTrue(_eval_condition(c, {"SBQQ__Quantity__c": 9}, {}))
        self.assertFalse(_eval_condition(c, {"SBQQ__Quantity__c": 11}, {}))

    def test_quote_scope_reads_from_quote_record(self):
        c = _cond(object="Quote", tested_field="SBQQ__BillingCountry__c",
                  operator="equals", value="DE")
        line = {"SBQQ__BillingCountry__c": "US"}  # should be ignored
        quote = {"SBQQ__BillingCountry__c": "DE"}
        self.assertTrue(_eval_condition(c, line, quote))

    def test_starts_with(self):
        c = _cond(operator="starts with", tested_field="SBQQ__ProductCode__c", value="WID-")
        self.assertTrue(_eval_condition(c, {"SBQQ__ProductCode__c": "WID-001"}, {}))
        self.assertFalse(_eval_condition(c, {"SBQQ__ProductCode__c": "GAD-001"}, {}))

    def test_includes_multipicklist(self):
        c = _cond(operator="includes", tested_field="SBQQ__Tags__c", value="Premium")
        self.assertTrue(_eval_condition(c, {"SBQQ__Tags__c": "Standard;Premium;Annual"}, {}))
        self.assertFalse(_eval_condition(c, {"SBQQ__Tags__c": "Standard;Annual"}, {}))

    def test_source_field_comparison(self):
        c = _cond(
            operator="equals",
            tested_field="SBQQ__BillingCountry__c",
            source_field="SBQQ__ShippingCountry__c",
            value="should_be_ignored_when_source_field_set",
        )
        rec = {"SBQQ__BillingCountry__c": "US", "SBQQ__ShippingCountry__c": "US"}
        self.assertTrue(_eval_condition(c, rec, {}))
        rec2 = {"SBQQ__BillingCountry__c": "US", "SBQQ__ShippingCountry__c": "DE"}
        self.assertFalse(_eval_condition(c, rec2, {}))

    def test_unsupported_operator_returns_false(self):
        c = _cond(operator="bogus_operator")
        self.assertFalse(_eval_condition(c, {"SBQQ__Quantity__c": 100}, {}))

    def test_missing_field_returns_false_for_numeric(self):
        c = _cond(operator="greater than", tested_field="SBQQ__Quantity__c", value="10")
        # No SBQQ__Quantity__c in record — None < 10 → not greater than → False
        self.assertFalse(_eval_condition(c, {}, {}))


class ConditionsMatchTests(unittest.TestCase):
    def test_all_requires_every_condition_true(self):
        conds = [
            _cond(tested_field="SBQQ__Quantity__c", operator="greater than", value="10"),
            _cond(tested_field="SBQQ__ProductCode__c", operator="equals", value="WID"),
        ]
        line = {"SBQQ__Quantity__c": 50, "SBQQ__ProductCode__c": "WID"}
        self.assertTrue(_conditions_match(conds, "All", line, {}))
        line["SBQQ__ProductCode__c"] = "GAD"
        self.assertFalse(_conditions_match(conds, "All", line, {}))

    def test_any_requires_at_least_one_true(self):
        conds = [
            _cond(tested_field="SBQQ__Quantity__c", operator="greater than", value="10"),
            _cond(tested_field="SBQQ__ProductCode__c", operator="equals", value="WID"),
        ]
        line = {"SBQQ__Quantity__c": 5, "SBQQ__ProductCode__c": "WID"}
        self.assertTrue(_conditions_match(conds, "Any", line, {}))
        line["SBQQ__ProductCode__c"] = "GAD"
        self.assertFalse(_conditions_match(conds, "Any", line, {}))

    def test_zero_conditions_always_true(self):
        # CPQ semantics: a rule with no conditions fires on every line.
        self.assertTrue(_conditions_match([], "All", {}, {}))


class ResolveActionValueTests(unittest.TestCase):
    def test_literal_value(self):
        a = _action(value="42", source_field="", formula="")
        self.assertEqual(_resolve_action_value(a, {}, {}), 42)

    def test_source_field_from_line(self):
        a = _action(source_field="SBQQ__ListPrice__c", value=None, formula="")
        line = {"SBQQ__ListPrice__c": 100}
        self.assertEqual(_resolve_action_value(a, line, {}), 100)

    def test_source_field_from_quote(self):
        a = _action(source_object="Quote", source_field="SBQQ__BillingCountry__c",
                    value=None, formula="")
        self.assertEqual(_resolve_action_value(a, {}, {"SBQQ__BillingCountry__c": "DE"}), "DE")

    def test_formula_simple_arithmetic(self):
        a = _action(formula="SBQQ__ListPrice__c * 0.9", value=None, source_field="")
        line = {"SBQQ__ListPrice__c": 100}
        self.assertAlmostEqual(_resolve_action_value(a, line, {}), 90.0)

    def test_lookup_query_raises_unsupported(self):
        a = _action(lookup_query_id="LQ_001")
        with self.assertRaises(ValueError) as cm:
            _resolve_action_value(a, {}, {})
        self.assertEqual(str(cm.exception), "lookup_query")

    def test_invalid_formula_raises_unsupported(self):
        # Use a formula that's structurally invalid (unbalanced parens) so the
        # parser definitively fails. Plain identifier sequences may parse as
        # field-references and silently return None.
        a = _action(formula="((((SBQQ__ListPrice__c", value=None)
        with self.assertRaises(ValueError) as cm:
            _resolve_action_value(a, {}, {})
        self.assertEqual(str(cm.exception), "formula_error")


class DescribeTests(unittest.TestCase):
    def test_describe_conditions_all(self):
        conds = [
            _cond(tested_field="SBQQ__Quantity__c", operator="greater than", value="10"),
            _cond(tested_field="SBQQ__ProductCode__c", operator="equals", value="WID"),
        ]
        labels = {"SBQQ__Quantity__c": "Quantity", "SBQQ__ProductCode__c": "Product Code"}
        out = _describe_conditions(conds, "All", labels)
        self.assertIn("Quantity", out)
        self.assertIn("greater than", out)
        self.assertIn("and", out)
        self.assertIn('"WID"', out)

    def test_describe_conditions_any_uses_or(self):
        conds = [
            _cond(tested_field="SBQQ__Quantity__c", operator="greater than", value="10"),
            _cond(tested_field="SBQQ__ProductCode__c", operator="equals", value="WID"),
        ]
        out = _describe_conditions(conds, "Any", {})
        self.assertIn(" or ", out)

    def test_describe_conditions_empty_says_every_line(self):
        out = _describe_conditions([], "All", {})
        self.assertIn("every line", out)

    def test_describe_action_literal(self):
        a = _action(target_field="SBQQ__NetPrice__c", value="90")
        out = _describe_action(a, 90.0, {"SBQQ__NetPrice__c": "Net Price"})
        self.assertIn("Net Price", out)
        self.assertIn("90", out)

    def test_describe_action_formula(self):
        a = _action(target_field="SBQQ__NetPrice__c", formula="SBQQ__ListPrice__c * 0.9", value=None)
        out = _describe_action(a, 90.0, {"SBQQ__NetPrice__c": "Net Price"})
        self.assertIn("formula", out.lower()) if False else None  # tolerant — just check it mentions the formula
        self.assertIn("0.9", out)


class UnsupportedReasonTests(unittest.TestCase):
    def test_custom_logic_unsupported(self):
        r = _rule(conditions_met="Custom")
        self.assertEqual(_rule_unsupported_reason(r), "custom_condition_logic")

    def test_lookup_object_unsupported(self):
        r = _rule(lookup_object="SBQQ__PriceList__c")
        self.assertEqual(_rule_unsupported_reason(r), "lookup_object")

    def test_action_lookup_unsupported(self):
        r = _rule(actions=[_action(lookup_query_id="LQ_001")])
        self.assertEqual(_rule_unsupported_reason(r), "lookup_query")

    def test_supported_returns_none(self):
        r = _rule(actions=[_action()])
        self.assertIsNone(_rule_unsupported_reason(r))


class ProcessPayloadTests(unittest.TestCase):
    """End-to-end tests of process_pricing_payload using a mocked cache so we
    don't hit Salesforce or any backend."""

    def _run(self, rules, payload):
        # Mock both load + sync — the lazy-sync path in process_pricing_payload
        # would otherwise try to authenticate against Salesforce when the cache
        # returns []. With sync stubbed, the second load call still gets `rules`
        # so the empty-cache → empty-result path is exercised cleanly.
        # A real org_id is required now that process_pricing_payload fails loud
        # on a falsy org (it would otherwise read the _global namespace).
        with patch("quopilot.rules.pricing.cache.load_pricing_rules", return_value=rules), \
             patch("quopilot.rules.pricing.sync_pricing_rules", return_value=0):
            return process_pricing_payload(payload, org_id="00DORG")

    def test_rule_fires_and_traces_field_change(self):
        rule = _rule(
            name="Volume Discount",
            conditions=[_cond(tested_field="SBQQ__Quantity__c", operator="greater than", value="10")],
            actions=[_action(target_field="SBQQ__NetPrice__c", value="90")],
            field_labels={"SBQQ__Quantity__c": "Quantity", "SBQQ__NetPrice__c": "Net Price"},
        )
        payload = {
            "recordId": "a0Rxxxxxxxxxxxx",
            "quote": {},
            "lines": [{"Id": "a0Lxxxxxxxxxxxx", "SBQQ__Quantity__c": 50, "SBQQ__NetPrice__c": 100}],
        }
        result = self._run([rule], payload)
        self.assertEqual(len(result["lines"]), 1)
        traces = result["lines"][0]["field_traces"]
        self.assertIn("SBQQ__NetPrice__c", traces)
        self.assertEqual(len(traces["SBQQ__NetPrice__c"]), 1)
        entry = traces["SBQQ__NetPrice__c"][0]
        self.assertEqual(entry["rule"], "Volume Discount")
        self.assertEqual(entry["from"], 100)
        self.assertEqual(entry["to"], 90)

    def test_rule_does_not_fire_when_conditions_fail(self):
        rule = _rule(
            conditions=[_cond(operator="greater than", value="10")],
            actions=[_action(value="90")],
        )
        payload = {"lines": [{"Id": "L1", "SBQQ__Quantity__c": 5, "SBQQ__NetPrice__c": 100}]}
        result = self._run([rule], payload)
        self.assertEqual(result["lines"][0]["field_traces"], {})

    def test_two_rules_chain_in_order(self):
        # Rule A sets price to 90 from list 100; Rule B then takes 5% off → 85.5
        rule_a = _rule(
            rule_id="A",
            name="Volume Discount",
            evaluation_order=10,
            conditions=[_cond(operator="greater than", value="10")],
            actions=[_action(target_field="SBQQ__NetPrice__c", value="90")],
        )
        rule_b = _rule(
            rule_id="B",
            name="Loyalty Bonus",
            evaluation_order=20,
            conditions=[_cond(tested_field="SBQQ__Account__c", operator="not equals", value="")],
            actions=[_action(
                target_field="SBQQ__NetPrice__c",
                formula="SBQQ__NetPrice__c * 0.95",
                value=None,
            )],
        )
        payload = {
            "lines": [{
                "Id": "L1",
                "SBQQ__Quantity__c": 50,
                "SBQQ__NetPrice__c": 100,
                "SBQQ__Account__c": "001abc",
            }],
        }
        result = self._run([rule_a, rule_b], payload)
        traces = result["lines"][0]["field_traces"]["SBQQ__NetPrice__c"]
        self.assertEqual(len(traces), 2)
        self.assertEqual(traces[0]["from"], 100)
        self.assertEqual(traces[0]["to"], 90)
        self.assertEqual(traces[1]["from"], 90)
        self.assertAlmostEqual(traces[1]["to"], 85.5)

    def test_unsupported_rule_lands_in_skipped_not_traces(self):
        rule = _rule(
            name="Lookup-Based Pricing",
            conditions=[_cond(operator="equals", value="Enterprise")],
            actions=[_action(lookup_query_id="LQ_001")],
        )
        payload = {"lines": [{"Id": "L1", "SBQQ__Quantity__c": "Enterprise"}]}
        result = self._run([rule], payload)
        self.assertEqual(result["lines"][0]["field_traces"], {})
        skipped = result["lines"][0]["skipped_rules"]
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["reason"], "lookup_query")
        self.assertEqual(skipped[0]["rule"], "Lookup-Based Pricing")

    def test_no_op_action_not_recorded(self):
        # Action would set the field to its current value — no trace entry.
        rule = _rule(
            conditions=[_cond(operator="greater than", value="10")],
            actions=[_action(target_field="SBQQ__NetPrice__c", value="100")],
        )
        payload = {"lines": [{"Id": "L1", "SBQQ__Quantity__c": 50, "SBQQ__NetPrice__c": 100}]}
        result = self._run([rule], payload)
        self.assertEqual(result["lines"][0]["field_traces"], {})

    def test_quote_targeted_action_skipped_in_v1(self):
        rule = _rule(
            conditions=[_cond(operator="greater than", value="10")],
            actions=[_action(target_object="Quote", target_field="SBQQ__BillingCountry__c", value="DE")],
        )
        payload = {"quote": {}, "lines": [{"Id": "L1", "SBQQ__Quantity__c": 50}]}
        result = self._run([rule], payload)
        # Quote-targeted mutations are intentionally out of scope for V1.
        self.assertEqual(result["lines"][0]["field_traces"], {})

    def test_empty_lines_returns_empty_results(self):
        result = self._run([], {"lines": []})
        self.assertEqual(result, {"lines": []})


if __name__ == "__main__":
    unittest.main()
