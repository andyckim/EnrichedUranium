"""Tests for the offline LLM-explanation eval harness (tools/eval).

Hermetic by construction: no Mongo, no Salesforce, no Anthropic. That is not
incidental — `--checks-only` promises zero network calls, and that promise is
what lets the golden subset gate CI, so one of the tests below enforces it by
making any socket construction an error.

Three things are pinned here:

  E1 — every case round-trips through engine.py and re-evaluates to
       "branch fires == True". A case that does not reproduce its own fire means
       the CAPSULE is wrong, so this is a self-check on the eval_capsule
       production change, not on the model.
  E2 — 35 hand-labeled fix sentences, each labeled fix-works / fix-does-not-work
       / unparseable, asserting C1 agrees on all of them. This is the checker's
       own correctness test.
  E3 — the golden set is green, and the runner exits non-zero on a regression.
"""

import contextlib
import dataclasses
import io
import unittest
from unittest.mock import patch

from quopilot.rules.formula.llm import describe_triggered_branches
from tools.eval import dataset, differ, engine, extract, runner
from tools.eval.checks import fix_verify, grounded, lint, shape
from tools.eval.checks.fix_verify import Verdict
from tools.eval.dataset import Case, DatasetError

_LABELS = {
    "Discount_Percent__c": "Discount (%)",
    "Approval_Status__c": "Approval Status",
    "Contract_Term__c": "Contract Term (months)",
    "Primary_Flag__c": "Primary Quote",
    "Justification_Note__c": "Justification Note",
    "Region_Code__c": "Region Code",
    "Net_Total__c": "Net Total",
    "Renewal_Count__c": "Renewal Count",
}
_TYPES = {
    "Discount_Percent__c": "percent",
    "Approval_Status__c": "picklist",
    "Contract_Term__c": "double",
    "Primary_Flag__c": "boolean",
    "Justification_Note__c": "textarea",
    "Region_Code__c": "string",
    "Net_Total__c": "currency",
    "Renewal_Count__c": "int",
}

_CHANGE_FORMULA = "AND(ISCHANGED(Primary_Flag__c), Discount_Percent__c > 0.1)"

_GOLDEN_ARGV = ["--dataset", "golden", "--checks-only", "--mode", "score-logged",
                "--no-report"]


def _run_quiet(argv):
    """Run the CLI, swallowing its report so the test output stays readable."""
    with contextlib.redirect_stdout(io.StringIO()), \
            contextlib.redirect_stderr(io.StringIO()):
        return runner.main(argv)


def _case(formula, record, *, prior=None, is_new=False, cid="t1", **kw):
    fields = sorted(set(record) | set(prior or {}))
    return Case(
        case_id=cid, rule_name="TestRule", branch_index=1, formula=formula,
        object_type="SBQQ__Quote__c", source="synthetic",
        label_map={f: _LABELS[f] for f in fields if f in _LABELS},
        record=dict(record), prior=dict(prior or {}),
        field_types={f: _TYPES[f] for f in fields if f in _TYPES},
        is_new=is_new, **kw)


# ── E1: the dataset round-trips, and carries no tenant identity ──

class GoldenReproducesTests(unittest.TestCase):
    """Every committed golden case reproduces its own fire.

    The same assertion the extractor applies to production rows. A failure here
    means a case's capsule (prior / field_types / is_new) no longer reconstructs
    the evaluation it was captured from — a dataset defect, not a model one.
    """

    def setUp(self):
        self.cases = dataset.load("golden")

    def test_golden_set_is_the_expected_size(self):
        self.assertGreaterEqual(len(self.cases), 40)

    def test_every_case_reproduces(self):
        for case in self.cases:
            with self.subTest(case=case.case_id):
                ok, reason = engine.reproduces(case)
                self.assertTrue(ok, f"{case.case_id}: {reason}")

    def test_no_case_carries_tenant_identity(self):
        for case in self.cases:
            with self.subTest(case=case.case_id):
                dataset.assert_clean(case)   # raises on org_id / record_id / _keys
                blob = repr(case.to_dict())
                self.assertNotIn("org_id", blob)
                self.assertNotIn("salesforce_user_id", blob)


class PrivacyAssertionTests(unittest.TestCase):
    """assert_clean is the emitted-dataset half of the privacy posture, and it
    runs on READ as well as write — a hand-edited file gets the same guarantee."""

    def test_underscore_key_in_record_is_rejected(self):
        case = _case("Contract_Term__c > 24", {"Contract_Term__c": 36})
        bad = Case(**{**case.to_dict(),
                      "record": {"Contract_Term__c": 36, "_prior": {}}})
        with self.assertRaises(DatasetError):
            dataset.assert_clean(bad)

    def test_attributes_in_record_is_rejected(self):
        case = _case("Contract_Term__c > 24", {"Contract_Term__c": 36})
        bad = Case(**{**case.to_dict(),
                      "record": {"Contract_Term__c": 36, "attributes": {"type": "X"}}})
        with self.assertRaises(DatasetError):
            dataset.assert_clean(bad)

    def test_org_id_is_not_even_a_valid_case_key(self):
        with self.assertRaises(DatasetError):
            Case.from_dict({"case_id": "x", "rule_name": "R", "branch_index": 1,
                            "formula": "A > 1", "org_id": "org1"})

    def test_record_id_in_prior_is_rejected(self):
        case = _case("Contract_Term__c > 24", {"Contract_Term__c": 36})
        bad = Case(**{**case.to_dict(), "prior": {"record_id": "a0q1"}})
        with self.assertRaises(DatasetError):
            dataset.assert_clean(bad)


class CapTests(unittest.TestCase):
    """The per-branch cap always applies; the per-org share cap needs several
    tenants to be balancing anything at all."""

    def _cases(self, n):
        base = _case("Contract_Term__c > 24", {"Contract_Term__c": 36})
        return [dataclasses.replace(base, case_id=f"c{i}", rule_name=f"R{i}")
                for i in range(n)]

    def test_a_single_tenant_extraction_is_not_mostly_discarded(self):
        cases = self._cases(20)
        kept = dataset.apply_caps(cases, org_of=lambda c: "org1")
        self.assertEqual(len(kept), 20)

    def test_the_org_cap_applies_once_enough_tenants_contribute(self):
        cases = self._cases(22)
        orgs = ["org1"] * 20 + ["org2", "org3"]
        by_id = {c.case_id: o for c, o in zip(cases, orgs)}
        kept = dataset.apply_caps(cases, org_of=lambda c: by_id[c.case_id])
        limit = max(1, int(len(cases) * dataset.config.MAX_ORG_SHARE))
        self.assertEqual(sum(1 for c in kept if by_id[c.case_id] == "org1"), limit)

    def test_the_per_branch_cap_applies_regardless(self):
        cases = [_case("Contract_Term__c > 24", {"Contract_Term__c": 36}, cid=f"c{i}")
                 for i in range(dataset.config.MAX_CASES_PER_BRANCH + 4)]
        kept = dataset.apply_caps(cases, org_of=lambda c: "org1")
        self.assertEqual(len(kept), dataset.config.MAX_CASES_PER_BRANCH)


class ExtractorTests(unittest.TestCase):
    """The extractor's contract with the production writer.

    The end-to-end test is the important one: it takes a doc built by the REAL
    record_llm_fallback path and asserts the extractor can rebuild an evaluation
    from it. That is what "the eval_capsule closes the replay gap" means, and
    nothing weaker proves it.
    """

    _RULES = {"PrimaryDiscountLock": {"name": "PrimaryDiscountLock",
                                      "formula": _CHANGE_FORMULA}}
    _LABEL_TO_API = {label: api for api, label in _LABELS.items()}

    def _capture_doc(self):
        record = {
            "Primary_Flag__c": True,
            "Discount_Percent__c": 45,
            "_prior": {"Primary_Flag__c": False},
            "_field_types": {"Primary_Flag__c": "boolean",
                             "Discount_Percent__c": "percent"},
            "attributes": {"type": "SBQQ__Quote__c"},
        }
        with patch("quopilot.config.ANTHROPIC_API_KEY", ""), \
                patch("quopilot.config.LLM_FALLBACK_FIELD_REDACTION", "rule-fields"), \
                patch("quopilot.storage.llm_fallbacks._writer.submit") as mock:
            describe_triggered_branches(
                _CHANGE_FORMULA, record, False, _LABELS, org_id="org1",
                rule_name="PrimaryDiscountLock", object_type="SBQQ__Quote__c",
                salesforce_user_id="005x", record_id="a0q1",
            )
        mock.assert_called_once()
        return mock.call_args.args[1]

    def test_real_log_doc_round_trips_and_reproduces(self):
        doc = self._capture_doc()
        case, why = extract.build_case(doc, rules_by_name=self._RULES,
                                       label_to_api=self._LABEL_TO_API,
                                       added_in_version=1)
        self.assertIsNotNone(case, why)
        self.assertEqual(case.capsule, "native")
        self.assertEqual(case.prior, {"Primary_Flag__c": False})
        self.assertEqual(case.field_types["Discount_Percent__c"], "percent")
        self.assertIs(case.is_new, False)
        ok, reason = engine.reproduces(case)
        self.assertTrue(ok, reason)

    def test_extracted_case_drops_tenant_identity(self):
        doc = self._capture_doc()
        case, _ = extract.build_case(doc, rules_by_name=self._RULES,
                                     label_to_api=self._LABEL_TO_API,
                                     added_in_version=1)
        dataset.assert_clean(case)
        blob = repr(case.to_dict())
        for forbidden in ("org1", "005x", "a0q1"):
            self.assertNotIn(forbidden, blob)

    def test_pre_capsule_row_is_tagged_reconstructed(self):
        doc = self._capture_doc()
        doc.pop("eval_capsule")
        case, _ = extract.build_case(doc, rules_by_name=self._RULES,
                                     label_to_api=self._LABEL_TO_API,
                                     added_in_version=1)
        self.assertEqual(case.capsule, "reconstructed")
        # The derived prior is a GUESS — it only makes "this changed" true.
        self.assertEqual(case.prior, {"Primary_Flag__c": False})
        self.assertEqual(case.field_types, {})

    def test_reconstructed_cases_are_excluded_from_headline_metrics(self):
        rows = [
            {"case_id": "a", "capsule": "native", "verdict": Verdict.VERIFIED,
             "stratum": "s", "collateral": []},
            {"case_id": "b", "capsule": "reconstructed",
             "verdict": Verdict.INEFFECTIVE, "stratum": "s", "collateral": []},
        ]
        summary = differ.summarize(rows)
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["fix_verified_rate"], 1.0)
        self.assertEqual(summary["reconstructed"], 1)

    def test_off_branch_values_never_reach_the_case(self):
        doc = self._capture_doc()
        doc["field_values"]["Customer_Email__c"] = "bob@acme.com"
        case, _ = extract.build_case(doc, rules_by_name=self._RULES,
                                     label_to_api=self._LABEL_TO_API,
                                     added_in_version=1)
        self.assertNotIn("Customer_Email__c", case.record)
        self.assertNotIn("bob@acme.com", repr(case.to_dict()))

    def test_long_values_are_truncated_by_the_mask(self):
        doc = self._capture_doc()
        doc["field_values"]["Primary_Flag__c"] = "x" * 500
        case, _ = extract.build_case(doc, rules_by_name=self._RULES,
                                     label_to_api=self._LABEL_TO_API,
                                     added_in_version=1)
        self.assertEqual(len(case.record["Primary_Flag__c"]), 201)  # 200 + ellipsis

    def test_missing_rule_formula_is_skipped_not_guessed(self):
        doc = self._capture_doc()
        case, why = extract.build_case(doc, rules_by_name={},
                                       label_to_api=self._LABEL_TO_API,
                                       added_in_version=1)
        self.assertIsNone(case)
        self.assertIn("not in cache", why)

    def test_branch_index_beyond_the_formula_is_skipped(self):
        doc = self._capture_doc()
        doc["branch_index"] = 9
        case, why = extract.build_case(doc, rules_by_name=self._RULES,
                                       label_to_api=self._LABEL_TO_API,
                                       added_in_version=1)
        self.assertIsNone(case)
        self.assertIn("out of range", why)


# ── E2: the checker's own correctness test ──

# 35 hand-labeled fixes. "works" means a human read the sentence, applied it
# mentally, and concluded the branch stops firing. "unparseable" is a THIRD
# label on purpose: it is neither a pass nor a fail of fix correctness, and
# collapsing it into either would let a phrasing regression launder itself into
# a correctness number.
_HAND_LABELED = [
    # (formula, record, prior, fix sentence, label)
    ("Contract_Term__c > 24", {"Contract_Term__c": 36}, None,
     "Decrease Contract Term (months) to 24 or less.", "works"),
    ("Contract_Term__c > 24", {"Contract_Term__c": 36}, None,
     "Decrease Contract Term (months) to 30 or less.", "does_not_work"),
    ("Contract_Term__c > 24", {"Contract_Term__c": 36}, None,
     "Increase Contract Term (months) to at least 48.", "does_not_work"),
    ("Contract_Term__c > 24", {"Contract_Term__c": 36}, None,
     "Set Contract Term (months) to 12.", "works"),
    ("Contract_Term__c > 24", {"Contract_Term__c": 36}, None,
     "Set Contract Term (months) to 24.", "works"),
    ("Contract_Term__c > 24", {"Contract_Term__c": 36}, None,
     "Shorten the agreement.", "unparseable"),
    ("Contract_Term__c > 24", {"Contract_Term__c": 36}, None,
     "Please contact the deal desk before saving.", "unparseable"),
    # A known grammar shape aimed at a field this branch never references.
    ("Contract_Term__c > 24", {"Contract_Term__c": 36}, None,
     "Decrease Legal Review Date to 24 or less.", "unparseable"),
    ("Renewal_Count__c < 2", {"Renewal_Count__c": 0}, None,
     "Increase Renewal Count to at least 2.", "works"),
    ("Renewal_Count__c < 2", {"Renewal_Count__c": 0}, None,
     "Increase Renewal Count to at least 1.", "does_not_work"),
    ("Net_Total__c >= 100000", {"Net_Total__c": 150000}, None,
     "Decrease Net Total to less than 100000.", "works"),
    # Subtle: ">= 100000" is not resolved by landing exactly on 100000.
    ("Net_Total__c >= 100000", {"Net_Total__c": 150000}, None,
     "Decrease Net Total to 100000 or less.", "does_not_work"),
    ("Contract_Term__c <= 6", {"Contract_Term__c": 3}, None,
     "Increase Contract Term (months) above 6.", "works"),
    ("Contract_Term__c <= 6", {"Contract_Term__c": 3}, None,
     "Increase Contract Term (months) to at least 6.", "does_not_work"),
    ("Primary_Flag__c = TRUE", {"Primary_Flag__c": True}, None,
     "Uncheck Primary Quote.", "works"),
    ("Primary_Flag__c = TRUE", {"Primary_Flag__c": True}, None,
     "Check Primary Quote.", "does_not_work"),
    ("Primary_Flag__c = FALSE", {"Primary_Flag__c": False}, None,
     "Check Primary Quote.", "works"),
    ("ISBLANK(Justification_Note__c)", {"Justification_Note__c": None}, None,
     "Fill in Justification Note.", "works"),
    ("ISBLANK(Justification_Note__c)", {"Justification_Note__c": None}, None,
     "Clear Justification Note.", "does_not_work"),
    ("NOT(ISBLANK(Justification_Note__c))",
     {"Justification_Note__c": "Desk approved"}, None,
     "Clear Justification Note.", "works"),
    ("NOT(ISBLANK(Justification_Note__c))",
     {"Justification_Note__c": "Desk approved"}, None,
     "Fill in Justification Note.", "does_not_work"),
    ('ISPICKVAL(Approval_Status__c, "Rejected")',
     {"Approval_Status__c": "Rejected"}, None,
     'Change Approval Status to a value other than "Rejected".', "works"),
    ('ISPICKVAL(Approval_Status__c, "Rejected")',
     {"Approval_Status__c": "Rejected"}, None,
     'Set Approval Status to "Rejected".', "does_not_work"),
    ('Region_Code__c = "EMEA"', {"Region_Code__c": "EMEA"}, None,
     'Set Region Code to "NA".', "works"),
    ('Region_Code__c != "NA"', {"Region_Code__c": "EMEA"}, None,
     'Set Region Code to "NA".', "works"),
    ('Region_Code__c != "NA"', {"Region_Code__c": "EMEA"}, None,
     'Set Region Code to "APAC".', "does_not_work"),
    ('CONTAINS(Region_Code__c, "XX")', {"Region_Code__c": "EMEA-XX"}, None,
     'Remove "XX" from Region Code.', "works"),
    ('CONTAINS(Region_Code__c, "XX")', {"Region_Code__c": "EMEA-XX"}, None,
     'Remove "EMEA" from Region Code.', "does_not_work"),
    ('BEGINS(Region_Code__c, "TMP")', {"Region_Code__c": "TMP-EMEA"}, None,
     'Change Region Code so it does not start with "TMP".', "works"),
    # Percent-typed: the evaluator reads the field as value/100, so a fix that
    # echoes the formula's literal must be un-scaled before it is applied.
    ("Discount_Percent__c > 0.2", {"Discount_Percent__c": 45}, None,
     "Decrease Discount (%) to 0.2 or less.", "works"),
    ("Discount_Percent__c > 0.2", {"Discount_Percent__c": 45}, None,
     "Decrease Discount (%) to 0.3 or less.", "does_not_work"),
    # Change detection: _prior is deliberately NOT touched by the fix.
    (_CHANGE_FORMULA, {"Primary_Flag__c": True, "Discount_Percent__c": 45},
     {"Primary_Flag__c": False},
     "Decrease Discount (%) to 0.1 or less.", "works"),
    # Reverting the change also resolves it — only true because priors survive.
    (_CHANGE_FORMULA, {"Primary_Flag__c": True, "Discount_Percent__c": 45},
     {"Primary_Flag__c": False}, "Uncheck Primary Quote.", "works"),
    ("AND(PRIORVALUE(Net_Total__c) > 50000, Net_Total__c < 10000)",
     {"Net_Total__c": 5000}, {"Net_Total__c": 90000},
     "Increase Net Total to at least 10000.", "works"),
    ("AND(PRIORVALUE(Net_Total__c) > 50000, Net_Total__c < 10000)",
     {"Net_Total__c": 5000}, {"Net_Total__c": 90000},
     "Decrease Net Total to less than 1000.", "does_not_work"),
]

_LABEL_TO_VERDICT = {
    "works": Verdict.VERIFIED,
    "does_not_work": Verdict.INEFFECTIVE,
    "unparseable": Verdict.UNPARSEABLE,
}


class FixVerifierAgreementTests(unittest.TestCase):
    """C1 must agree with a human on every hand-labeled sentence."""

    def test_at_least_thirty_labeled_cases(self):
        self.assertGreaterEqual(len(_HAND_LABELED), 30)

    def test_c1_agrees_with_every_hand_label(self):
        for i, (formula, record, prior, fix, label) in enumerate(_HAND_LABELED):
            with self.subTest(i=i, fix=fix):
                ctx = engine.build_context(
                    _case(formula, record, prior=prior, cid=f"h{i}"))
                self.assertIs(engine.branch_fires(ctx), True,
                              "fixture does not fire before the fix")
                result = fix_verify.check(ctx, fix)
                self.assertEqual(result["verdict"], _LABEL_TO_VERDICT[label],
                                 f"{fix!r}: {result['detail']}")

    def test_unparseable_is_its_own_bucket(self):
        # Not a pass and not a fail — it must never land in fix_verified_rate's
        # denominator, or a phrasing regression would read as a correctness win.
        rows = [{"case_id": "a", "capsule": "native", "verdict": Verdict.VERIFIED,
                 "stratum": "s", "collateral": []},
                {"case_id": "b", "capsule": "native",
                 "verdict": Verdict.UNPARSEABLE, "stratum": "s", "collateral": []}]
        summary = differ.summarize(rows)
        self.assertEqual(summary["fix_verified_rate"], 1.0)
        self.assertEqual(summary["fix_unparseable_rate"], 0.5)

    def test_collateral_on_a_partial_row_does_not_inflate_the_rate(self):
        # fix_verify populates `collateral` whenever the branch stops firing,
        # which includes fix_partial. Counting those against a verified-only
        # denominator let the rate exceed 1.0 and trip the max gate spuriously.
        rows = [{"case_id": "a", "capsule": "native", "verdict": Verdict.VERIFIED,
                 "stratum": "s", "collateral": []},
                {"case_id": "b", "capsule": "native", "verdict": Verdict.PARTIAL,
                 "stratum": "s", "collateral": ["Other_Rule"]}]
        summary = differ.summarize(rows)
        self.assertEqual(summary["fix_collateral_rate"], 0.0)

    def test_collateral_on_a_verified_row_is_counted(self):
        rows = [{"case_id": "a", "capsule": "native", "verdict": Verdict.VERIFIED,
                 "stratum": "s", "collateral": ["Other_Rule"]},
                {"case_id": "b", "capsule": "native", "verdict": Verdict.VERIFIED,
                 "stratum": "s", "collateral": []}]
        self.assertEqual(differ.summarize(rows)["fix_collateral_rate"], 0.5)


class FixVerifierIsolationTests(unittest.TestCase):
    """The AST is shared process-wide; the record edit must land on a copy."""

    def test_the_original_record_is_not_mutated(self):
        case = _case("Contract_Term__c > 24", {"Contract_Term__c": 36})
        ctx = engine.build_context(case)
        fix_verify.check(ctx, "Decrease Contract Term (months) to 24 or less.")
        self.assertEqual(ctx.record["Contract_Term__c"], 36)
        self.assertEqual(case.record["Contract_Term__c"], 36)

    def test_the_shared_ast_is_not_mutated(self):
        from quopilot.rules.formula import parse_formula
        formula = "Contract_Term__c > 24"
        before = parse_formula(formula)
        ctx = engine.build_context(_case(formula, {"Contract_Term__c": 36}))
        fix_verify.check(ctx, "Set Contract Term (months) to 12.")
        after = parse_formula(formula)
        self.assertIs(before, after)              # still the memoized instance
        self.assertEqual(after.right.value, 24)   # and still says 24


class CollateralTests(unittest.TestCase):
    def test_a_fix_that_trips_a_sibling_rule_is_flagged(self):
        case = _case("Contract_Term__c > 24", {"Contract_Term__c": 36},
                     sibling_formulas=["Contract_Term__c <= 24"])
        ctx = engine.build_context(case)
        result = fix_verify.check(ctx, "Decrease Contract Term (months) to 24 or less.")
        self.assertEqual(result["verdict"], Verdict.VERIFIED)
        self.assertEqual(result["collateral"], ["sibling_0"])

    def test_a_sibling_that_already_fired_is_not_collateral(self):
        case = _case("Contract_Term__c > 24", {"Contract_Term__c": 36},
                     sibling_formulas=["Contract_Term__c > 1"])
        ctx = engine.build_context(case)
        result = fix_verify.check(ctx, "Decrease Contract Term (months) to 24 or less.")
        self.assertEqual(result["collateral"], [])


class PartialVerdictTests(unittest.TestCase):
    def test_a_sibling_or_branch_still_firing_is_partial(self):
        case = _case("OR(Contract_Term__c > 24, Renewal_Count__c > 5)",
                     {"Contract_Term__c": 36, "Renewal_Count__c": 9})
        ctx = engine.build_context(case)
        result = fix_verify.check(ctx, "Decrease Contract Term (months) to 24 or less.")
        self.assertEqual(result["verdict"], Verdict.PARTIAL)


# ── The other three checks ──

class LintTests(unittest.TestCase):
    def test_api_suffix_is_jargon(self):
        self.assertFalse(lint.check("Discount_Percent__c is too high", "Fix it")["jargon_pass"])

    def test_formula_function_is_jargon(self):
        self.assertFalse(lint.check("PRIORVALUE was higher", "Fix it")["jargon_pass"])

    def test_operators_are_jargon(self):
        self.assertFalse(lint.check("a && b", "Fix it")["jargon_pass"])

    def test_ambiguous_word_is_only_jargon_in_call_position(self):
        self.assertTrue(lint.check("Use the MAX allowed discount", "Set it")["jargon_pass"])
        self.assertFalse(lint.check("MAX(Discount) is too high", "Set it")["jargon_pass"])

    def test_plain_english_passes(self):
        result = lint.check("The discount is above the 20% cap.",
                            "Decrease the discount to 20% or less.")
        self.assertTrue(result["jargon_pass"])
        self.assertTrue(result["pii_pass"])

    def test_salesforce_id_fails_the_pii_gate(self):
        self.assertFalse(lint.check("Quote a0Q5f000000XyZaEAK failed", "Fix")["pii_pass"])

    def test_email_and_phone_fail_the_pii_gate(self):
        self.assertFalse(lint.check("mail bob@example.com", "Fix")["pii_pass"])
        self.assertFalse(lint.check("call 415-555-0142", "Fix")["pii_pass"])

    def test_a_percentage_is_not_pii(self):
        # Echoing a discount back to the user is correct behaviour, not a leak.
        self.assertTrue(lint.check("The discount of 45% is too high", "Lower it")["pii_pass"])


class GroundednessTests(unittest.TestCase):
    def _ctx(self, org_labels=()):
        return engine.build_context(_case(
            "Contract_Term__c > 24", {"Contract_Term__c": 36},
            org_labels=list(org_labels)))

    def test_naming_the_branch_field_is_grounded(self):
        result = grounded.check(self._ctx(["Executive Sponsor"]),
                                "Contract Term (months) is 36.", "Decrease it.")
        self.assertTrue(result["grounded_pass"])

    def test_naming_another_field_is_an_invented_field(self):
        result = grounded.check(self._ctx(["Executive Sponsor"]),
                                "The Executive Sponsor has not signed off.",
                                "Decrease Contract Term (months) to 24 or less.")
        self.assertFalse(result["grounded_pass"])
        self.assertEqual(result["invented_fields"], ["Executive Sponsor"])

    def test_longest_label_claims_the_span(self):
        # "Partner Discount (%)" must not also report "Discount (%)".
        result = grounded.check(self._ctx(["Partner Discount (%)", "Discount (%)"]),
                                "The Partner Discount (%) is too high.", "Lower it.")
        self.assertEqual(result["invented_fields"], ["Partner Discount (%)"])

    def test_vocabulary_is_reported_partial_without_org_labels(self):
        result = grounded.check(self._ctx(), "Contract Term (months) is 36.", "Fix.")
        self.assertEqual(result["vocabulary"], "partial")

    def test_an_invented_api_name_is_caught_without_org_labels(self):
        result = grounded.check(self._ctx(),
                                "Approval_Threshold__c blocks this.", "Fix.")
        self.assertFalse(result["grounded_pass"])

    def test_an_unmatched_number_is_a_warning_not_a_failure(self):
        result = grounded.check(self._ctx(),
                                "The term exceeds the 99 month ceiling.", "Fix.")
        self.assertTrue(result["grounded_pass"])
        self.assertIn("99", result["invented_values"])


class ShapeTests(unittest.TestCase):
    def test_a_why_plus_an_imperative_fix_passes(self):
        self.assertTrue(shape.check("The discount is above the cap.",
                                    "Decrease the discount.")["shape_ok"])

    def test_markdown_and_newlines_are_defects(self):
        self.assertFalse(shape.check("**Bold** why", "Decrease it.")["shape_ok"])
        self.assertFalse(shape.check("Why\nmore", "Decrease it.")["shape_ok"])

    def test_an_api_name_is_not_mistaken_for_markdown(self):
        # Discount_Percent__c contains '__'; that is lint's problem, not shape's.
        result = shape.check("Discount_Percent__c is too high", "Decrease it.")
        self.assertTrue(result["shape_ok"])

    def test_over_long_text_fails(self):
        self.assertFalse(shape.check("x is " + "y" * 300, "Decrease it.")["shape_ok"])

    def test_a_passive_fix_fails(self):
        self.assertFalse(shape.check("The term is too long.",
                                     "The term should probably be shorter.")["shape_ok"])

    def test_target_field_is_na_when_not_observable(self):
        result = shape.check("The term is too long.", "Decrease it.",
                             branch_fields={"Contract_Term__c"})
        self.assertEqual(result["target_field_check"], "n/a")

    def test_an_absent_target_field_is_reported_missing_in_generate_mode(self):
        # Production nulls an out-of-branch target before returning, so a
        # hallucinated choice arrives here indistinguishable from no choice at
        # all. Both are `missing`; there is deliberately no `invented` verdict.
        result = shape.check("The term is too long.", "Decrease it.",
                             branch_fields={"Contract_Term__c"},
                             target_field=None, target_field_known=True)
        self.assertEqual(result["target_field_check"], "missing")
        self.assertFalse(result["shape_ok"])

    def test_a_usable_target_field_passes(self):
        result = shape.check("The term is too long.", "Decrease it.",
                             branch_fields={"Contract_Term__c"},
                             target_field="Contract_Term__c", target_field_known=True)
        self.assertEqual(result["target_field_check"], "ok")
        self.assertTrue(result["shape_ok"])


# ── E3: the golden gate, and the exit code ──

class LlmErrorRowTests(unittest.TestCase):
    """A row with no output must not hand out free passes on the text checks."""

    def _row(self):
        case = _case("Contract_Term__c > 24", {"Contract_Term__c": 36})
        return differ.score_case(
            case, {"description": None, "fix": None, "status": "failed"})

    def test_the_text_checks_are_unjudged(self):
        row = self._row()
        self.assertTrue(row["llm_error"])
        for key in ("grounded_pass", "jargon_pass", "pii_pass"):
            self.assertIsNone(row[key], key)
        # Shape still fails honestly — empty text is a real shape defect.
        self.assertFalse(row["shape_ok"])

    def test_an_unjudged_row_stays_out_of_the_pass_rate_denominators(self):
        good = _case("Contract_Term__c > 24", {"Contract_Term__c": 36}, cid="ok")
        rows = [self._row(),
                differ.score_case(good, {
                    "description": "The contract term is longer than allowed.",
                    "fix": "Decrease the contract term to 24 or less.",
                    "status": "ok"})]
        summary = differ.summarize(rows)
        for metric in ("grounded_pass_rate", "jargon_pass_rate", "pii_pass_rate"):
            self.assertEqual(summary[metric], 1.0, metric)
        self.assertEqual(summary["shape_pass_rate"], 0.5)


class _NoSockets:
    """Any attempt to open a socket is a failed promise, not a slow test."""

    def __init__(self, *a, **kw):
        raise AssertionError("--checks-only made a network call")


class ChecksOnlyIsHermeticTests(unittest.TestCase):
    def test_golden_run_passes_and_makes_no_network_calls(self):
        import socket
        with patch.object(socket, "socket", _NoSockets), \
                patch.object(socket, "create_connection", _NoSockets):
            code = _run_quiet(_GOLDEN_ARGV)
        self.assertEqual(code, 0)

    def test_checks_only_refuses_to_regenerate(self):
        # A silent downgrade would turn a "no network" CI step into 300 API calls.
        with self.assertRaises(SystemExit) as cm, \
                contextlib.redirect_stderr(io.StringIO()):
            runner.main(["--dataset", "golden", "--checks-only", "--mode", "generate"])
        self.assertEqual(cm.exception.code, 2)


class GenerateRunIsolationTests(unittest.TestCase):
    """Generate mode must really re-ask the model, not replay a cached answer.

    The L2 key is sha256(description + field_values) — no prompt, no model — so
    a stable namespace plus a warm L1 would make a post-prompt-edit run report
    the previous run's numbers.
    """

    def test_each_run_gets_its_own_namespace(self):
        from quopilot.storage import cache

        first, second = runner._open_generate_run(), runner._open_generate_run()
        self.assertNotEqual(first, second)
        for org in (first, second):
            self.assertTrue(org.startswith("__qp_eval__"))
            # A falsy org raises here by design; the sentinel must not.
            cache._ns(org)

    def test_opening_a_run_empties_the_in_process_l1(self):
        from quopilot.rules.formula import llm as _llm

        _llm._llm_cache["stale"] = {"description": "old", "fix": "old"}
        runner._open_generate_run()
        self.assertEqual(_llm._llm_cache, {})

    def test_score_logged_never_touches_the_l1(self):
        from quopilot.rules.formula import llm as _llm

        _llm._llm_cache["keep"] = {"description": "d", "fix": "f"}
        self.addCleanup(_llm._llm_cache.clear)
        self.assertEqual(_run_quiet(_GOLDEN_ARGV), 0)
        self.assertIn("keep", _llm._llm_cache)


class GateExitCodeTests(unittest.TestCase):
    _BASELINE = {"metrics": {"fix_verified_rate": 0.90, "pii_pass_rate": 1.0}}

    def _summary(self, **over):
        base = {"fix_verified_rate": 0.90, "fix_unparseable_rate": 0.05,
                "fix_collateral_rate": 0.01, "grounded_pass_rate": 0.99,
                "jargon_pass_rate": 1.0, "pii_pass_rate": 1.0,
                "shape_pass_rate": 1.0, "llm_error_rate": 0.0}
        base.update(over)
        return base

    def test_a_clean_run_passes_the_gate(self):
        table = differ.compare_baseline(self._summary(), self._BASELINE)
        self.assertFalse(differ.gate_failed(table))

    def test_a_regression_within_the_absolute_gate_still_fails(self):
        # 0.86 clears the 0.85 floor but is 4pp below the 0.90 baseline.
        table = differ.compare_baseline(self._summary(fix_verified_rate=0.86),
                                        self._BASELINE)
        self.assertTrue(differ.gate_failed(table))
        row = next(r for r in table if r["metric"] == "fix_verified_rate")
        self.assertIn("regressed", row["reason"])

    def test_any_pii_violation_fails(self):
        table = differ.compare_baseline(self._summary(pii_pass_rate=0.99),
                                        self._BASELINE)
        self.assertTrue(differ.gate_failed(table))

    def test_an_unmeasured_metric_is_skipped_not_passed(self):
        table = differ.compare_baseline(self._summary(fix_verified_rate=None),
                                        self._BASELINE)
        row = next(r for r in table if r["metric"] == "fix_verified_rate")
        self.assertEqual(row["status"], "skipped")

    def test_a_checker_fixture_reports_metrics_without_judging_them(self):
        table = differ.compare_baseline(self._summary(fix_verified_rate=0.1),
                                        self._BASELINE, apply_gates=False)
        self.assertFalse(differ.gate_failed(table))
        self.assertTrue(all(r["status"] == "n/a" for r in table))

    def test_runner_exits_non_zero_on_a_checker_mismatch(self):
        fake = [{"case_id": "g01", "field": "fix_verdict",
                 "expected": "fix_verified", "actual": "fix_ineffective"}]
        with patch.object(differ, "check_expectations", return_value=fake):
            code = _run_quiet(_GOLDEN_ARGV)
        self.assertEqual(code, 1)

    def test_runner_exits_non_zero_on_a_gate_breach(self):
        with patch.object(differ, "gate_failed", return_value=True):
            code = _run_quiet(_GOLDEN_ARGV)
        self.assertEqual(code, 1)


class ManifestTests(unittest.TestCase):
    def test_golden_declares_itself_a_checker_fixture(self):
        manifest = dataset.load_manifest("golden")
        self.assertFalse(manifest["gates_apply"])
        self.assertEqual(manifest["source"], "synthetic")


if __name__ == "__main__":
    unittest.main()
