"""Sync-time aggregation of $-reference paths into a per-object index.

Phase 2 plumbing: rules are parsed once at sync, each rule carries its
`global_refs` (dotted SF notation, e.g. "Setup.Bypass__c.Bypass_Validation__c"),
and the union across all rules for one object is cached as `global_ref_index`.
Phase 3's hydrator will read this index to decide what to fetch.

Mirrors the prior_field_index / formula_field_index pattern. No behavioral
change at evaluation time — these tests only exercise sync + cache.
"""

import unittest

from quopilot.rules.formula import parse_formula, extract_global_refs
from quopilot.storage import cache


def _rule(name, formula, message="msg"):
    """Build a rule dict shaped the way sync_validation_rules produces it,
    skipping the SOQL fetch. Mirrors the validation.py:244-251 block."""
    try:
        ast = parse_formula(formula)
        # Dotted-string serialization per the design decision: $-refs round-trip
        # through JSON cleanly and read naturally in cache dumps.
        global_refs = sorted('.'.join(p) for p in extract_global_refs(ast))
    except Exception:
        global_refs = []
    return {
        "name": name,
        "formula": formula,
        "error_message": message,
        "prior_fields": [],
        "formula_fields": [],
        "global_refs": global_refs,
    }


class ExtractGlobalRefsHelperTests(unittest.TestCase):
    """The extractor must surface every $-ref path in a rule and ignore
    record fields — Phase 1 territory, asserted again here against a real
    bypass-wrapped formula so a regression in either component fails here."""

    def test_bypass_rule_yields_setup_path(self):
        formula = (
            'AND(NOT($Setup.Bypass__c.Bypass_Validation__c), '
            'OR(SBQQ__Status__c == "Approved"))'
        )
        refs = extract_global_refs(parse_formula(formula))
        self.assertEqual(
            refs, {('Setup', 'Bypass__c', 'Bypass_Validation__c')}
        )

    def test_mixed_families_yield_distinct_paths(self):
        formula = (
            'OR($User.ProfileId == "x", '
            '$Permission.ModifyAllData, '
            '$Setup.Bypass__c.Bypass_Validation__c)'
        )
        refs = extract_global_refs(parse_formula(formula))
        self.assertEqual(refs, {
            ('User', 'ProfileId'),
            ('Permission', 'ModifyAllData'),
            ('Setup', 'Bypass__c', 'Bypass_Validation__c'),
        })

    def test_no_dollar_refs_yields_empty(self):
        refs = extract_global_refs(parse_formula('SBQQ__Status__c = "Approved"'))
        self.assertEqual(refs, set())


class GlobalRefIndexAggregationTests(unittest.TestCase):
    """Aggregating per-rule global_refs into a union per object_type, and
    round-tripping through the (memory) cache as dotted strings."""

    OBJ = "SBQQ__Quote__c"
    ORG = "_phase2_test_org"  # isolated namespace to avoid cross-test bleed

    def tearDown(self):
        # Clear the test org's namespace so reruns / other tests start clean.
        # The memory backend keeps namespaces in a module-level dict.
        from quopilot.storage import cache as _cache
        _cache._mem.pop(_cache._ns(self.ORG), None)

    def test_per_rule_global_refs_populated_as_dotted_strings(self):
        rule = _rule("R1", 'NOT($Setup.Bypass__c.Bypass_Validation__c)')
        self.assertEqual(
            rule["global_refs"],
            ["Setup.Bypass__c.Bypass_Validation__c"],
        )

    def test_aggregated_index_unions_paths_across_rules(self):
        rules = [
            _rule("R1", 'NOT($Setup.Bypass__c.Bypass_Validation__c)'),
            _rule("R2", 'OR($User.ProfileId == "x", '
                        '$Setup.Bypass__c.Bypass_Validation__c)'),
            _rule("R3", 'SBQQ__Status__c = "Approved"'),  # no $-refs
        ]
        cache.store_validation_rules(self.OBJ, rules, org_id=self.ORG)
        index = cache.load_global_ref_index(self.OBJ, org_id=self.ORG)
        self.assertEqual(
            sorted(index),
            ["Setup.Bypass__c.Bypass_Validation__c", "User.ProfileId"],
        )

    def test_empty_when_no_rules_have_dollar_refs(self):
        cache.store_validation_rules(
            self.OBJ,
            [_rule("R1", 'SBQQ__Status__c = "Approved"')],
            org_id=self.ORG,
        )
        self.assertEqual(
            cache.load_global_ref_index(self.OBJ, org_id=self.ORG),
            [],
        )

    def test_empty_index_for_unknown_object(self):
        # No store call for "Other__c" → empty list, not None / KeyError.
        self.assertEqual(
            cache.load_global_ref_index("Other__c", org_id=self.ORG),
            [],
        )

    def test_unparseable_rule_does_not_break_aggregation(self):
        # A malformed rule contributes [] for global_refs (the sync_validation_rules
        # exception handler does the same). The aggregate still includes the
        # other rule's path.
        good = _rule("Good", 'NOT($Setup.Bypass__c.X)')
        bad = {
            "name": "Bad",
            "formula": "this is not a formula",
            "error_message": "msg",
            "prior_fields": [],
            "formula_fields": [],
            "global_refs": [],   # what sync produces on parse failure
        }
        cache.store_validation_rules(self.OBJ, [good, bad], org_id=self.ORG)
        self.assertEqual(
            cache.load_global_ref_index(self.OBJ, org_id=self.ORG),
            ["Setup.Bypass__c.X"],
        )


if __name__ == "__main__":
    unittest.main()
