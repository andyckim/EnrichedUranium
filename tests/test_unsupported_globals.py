"""Fail-loud coverage for $-global references the hydrator cannot resolve.

Before this contract, an unresolvable $-path (any family outside $User/$Setup,
or a field of a partially-supported family) silently resolved to None and the
3VL evaluator produced BOTH failure modes, neither observable from outside:

    AND(NOT($Permission.X), Discount > 50)        -> None  -> rule never fires
    AND($Profile.UserLicenseId != "…", D > 50)    -> True  -> rule fires for all

The first is a green quote that should be red (the cardinal failure); the second
burns rep trust in the opposite direction. The fix has two halves and both are
pinned here:

  1. `unsupported_global_paths` classifies coverage FIELD-granularly, and
     `_partition_unevaluatable_rules` EXCLUDES the affected rules from
     evaluation entirely — an unevaluatable rule must produce neither a fire nor
     a pass.
  2. The response says so: `evaluation_status: "degraded"` with
     `unsupported_global_ref` (we never built this family) or
     `globals_unavailable` (a supported family failed to hydrate — retry), plus
     `unchecked_rules`. Unlike the four total-failure reasons, these keep every
     error we DID find; see `_apply_partial_degradation`.

Hermetic: no Salesforce, no Mongo, no network.
"""

import unittest
from unittest.mock import MagicMock, patch

from quopilot.rules import cascades, globals_hydrator
from quopilot.rules.globals_hydrator import (
    SUPPORTED_GLOBALS,
    unsupported_global_paths,
)
from quopilot.rules.validation import (
    _partition_unevaluatable_rules,
    process_health_payload,
    process_payload,
    stream_health_payload,
)
from quopilot.storage import cache

OBJ = "SBQQ__Quote__c"
_LABEL_MAP = {"Discount": "SBQQ__Discount__c"}
# 'double' (not 'percent'): a percent type scales "60" -> 0.6, which wouldn't
# clear the > 50 threshold.
_FIELD_TYPES = {"SBQQ__Discount__c": "double"}

_PLAIN_MSG = "Discount cannot exceed 50%."
_PERM_MSG = "Discount over 50% needs the bypass permission."
_PROFILE_MSG = "Only System Administrators may discount over 50%."
_SETUP_MSG = "Discount over 50% is blocked unless bypass is on."

# Fires when Discount > 50. No $-refs at all — the control.
_RULE_PLAIN = {
    "name": "Max_Discount",
    "formula": "SBQQ__Discount__c > 50",
    "error_message": _PLAIN_MSG,
    "global_refs": [],
}
# Anti-FALSE-NEGATIVE pin: $Permission is not implemented, so the bare formula
# evaluates to None and the rule silently never fires (verified: a green quote).
_RULE_PERM = {
    "name": "Permission_Gated",
    "formula": "AND(NOT($Permission.Bypass_Validation), SBQQ__Discount__c > 50)",
    "error_message": _PERM_MSG,
    "global_refs": ["Permission.Bypass_Validation"],
}
# Anti-FALSE-POSITIVE pin: text inequality against a null collapses to a
# DEFINITE True, so the bare formula fires for every user — including the ones
# Salesforce would exempt. $Profile.UserLicenseId also pins FIELD granularity:
# $Profile is a supported family, but only its {Id, Name} resolve.
_RULE_PROFILE_FIELD = {
    "name": "Profile_Field_Gated",
    "formula": 'AND($Profile.UserLicenseId != "0PL000000000001AAA", SBQQ__Discount__c > 50)',
    "error_message": _PROFILE_MSG,
    "global_refs": ["Profile.UserLicenseId"],
}
# A relationship-style $User path. $User covers arbitrary FIELDS, not traversal:
# the SELECT is valid SOQL but SF returns a nested record, so the flat read is
# None with ok=True — a silent null that no failure report would ever mention.
_MANAGER_MSG = "Discount over 50% needs your manager's sign-off."
_RULE_USER_TRAVERSAL = {
    "name": "Manager_Gated",
    "formula": 'AND($User.Manager.Email != "vp@example.com", SBQQ__Discount__c > 50)',
    "error_message": _MANAGER_MSG,
    "global_refs": ["User.Manager.Email"],
}
# $Setup IS supported — this rule is evaluatable. It exists to exercise the
# hydration-FAILURE path (globals_unavailable), which is a different thing.
_RULE_SETUP = {
    "name": "Setup_Gated",
    "formula": "AND(NOT($Setup.Bypass__c.Bypass_Validation__c), SBQQ__Discount__c > 50)",
    "error_message": _SETUP_MSG,
    "global_refs": ["Setup.Bypass__c.Bypass_Validation__c"],
}


def _payload(discount="60", error_messages=None):
    p = {
        "objectType": OBJ,
        "recordId": "a0R000000000001AAA",
        "allFields": [{"label": "Discount", "value": discount}],
    }
    if error_messages is not None:
        p["errorMessages"] = error_messages
    return p


def _warm(org, rules):
    """Populate an org namespace so no lazy sync is needed. store_validation_rules
    also unions each rule's global_refs into the per-object global_ref_index the
    hydrator reads."""
    cache.store_validation_rules(OBJ, rules, org_id=org)
    cache.store_field_metadata(OBJ, _LABEL_MAP, org_id=org)
    cache.store_field_types(OBJ, _FIELD_TYPES, org_id=org)


def _no_sf_calls():
    """Assert-by-construction that hydration made no Salesforce call: if the
    hydrator tried, get_org_auth raises, attach_globals reports the family as
    failed, and the reason code flips to `globals_unavailable` — which every
    caller of this helper asserts is NOT what it got.

    Unsupported families need no hydration by definition, so this also pins that
    an org whose only $-refs are unsupported stays on the zero-round-trip path.
    """
    return patch.object(globals_hydrator, "get_org_auth",
                        side_effect=AssertionError("no Salesforce call expected"))


def _rule_names(errors):
    return sorted(e.get("rule") for e in errors if e.get("rule"))


class UnsupportedGlobalPathsTests(unittest.TestCase):
    """The pure coverage classifier. No cache, no patching, no network."""

    def test_unsupported_family_is_reported_whole(self):
        self.assertEqual(
            unsupported_global_paths(["Permission.Bypass_Validation"]),
            ["Permission.Bypass_Validation"])
        self.assertEqual(
            unsupported_global_paths(["CustomMetadata.Bypass__mdt.Default.On__c"]),
            ["CustomMetadata.Bypass__mdt.Default.On__c"])

    def test_open_set_of_families_needs_no_enumeration(self):
        # $Organization / $Label / $System / $Api / $Site / $RecordType all lex
        # into a GlobalRef and all fall into the unsupported bucket generically —
        # the reason fail-loud beats implementing families one at a time.
        paths = ["Organization.Name", "Label.Custom_Warning", "System.OriginDateTime",
                 "Api.Session_ID", "Site.Name", "RecordType.DeveloperName"]
        self.assertEqual(unsupported_global_paths(paths), sorted(paths))

    def test_supported_paths_are_empty(self):
        self.assertEqual(unsupported_global_paths(["Setup.Bypass__c.Bypass_Validation__c"]), [])
        self.assertEqual(unsupported_global_paths(["User.ProfileId"]), [])
        self.assertEqual(unsupported_global_paths([]), [])
        self.assertEqual(unsupported_global_paths(None), [])

    def test_arbitrary_user_field_is_supported(self):
        # $User resolves ANY field: the four UserInfo claims directly, everything
        # else through the SOQL fallback (_extend_user_fields). A fetch that then
        # FAILS is reported via failed_families, never as a silent null.
        self.assertEqual(unsupported_global_paths(["User.Email", "User.ManagerId"]), [])

    def test_relationship_style_user_path_is_unsupported(self):
        # A dotted $User field segment is NOT covered by the arbitrary-field
        # SOQL: `SELECT Manager.Email FROM User WHERE Id = '…'` is valid SOQL and
        # Salesforce answers 200 with a NESTED {"Manager": {"Email": …}} record,
        # so the flat `records[0].get("Manager.Email")` is None and the fetch
        # reports ok=True — a silent null under evaluation_status "ok". Excluding
        # the rule is the only honest answer: neither a fire nor a pass.
        self.assertEqual(unsupported_global_paths(["User.Manager.Email"]),
                         ["User.Manager.Email"])
        # A family with no field segment at all resolves nothing either.
        self.assertEqual(unsupported_global_paths(["User"]), ["User"])
        # $Setup's legitimately 3-segment paths keep working.
        self.assertEqual(
            unsupported_global_paths(["Setup.Bypass__c.Bypass_Validation__c"]), [])

    def test_field_granularity_within_a_partially_supported_family(self):
        # Sub-gap 1a, at the level that matters: $Profile is a "supported" family,
        # but a family-level allowlist would call EVERY $Profile field supported
        # and hand the evaluator a null. Only {Id, Name} actually resolve.
        self.assertEqual(unsupported_global_paths(["Profile.Name", "Profile.Id"]), [])
        self.assertEqual(
            unsupported_global_paths(["Profile.Name", "Profile.UserLicenseId"]),
            ["Profile.UserLicenseId"])

    def test_result_is_sorted_and_deduplicated(self):
        self.assertEqual(
            unsupported_global_paths(["Permission.B", "Permission.A", "Permission.B"]),
            ["Permission.A", "Permission.B"])

    def test_partially_supported_families_declare_their_fields(self):
        # Anti-drift pin. A family mapped to None claims EVERY field resolves, so
        # it must have a dynamic resolver behind it ($User: SOQL fallback; $Setup:
        # three-tier query). A family that can only resolve a fixed set must say
        # so with a frozenset, or sub-gap 1a comes straight back.
        self.assertIsNone(SUPPORTED_GLOBALS["User"])
        self.assertIsNone(SUPPORTED_GLOBALS["Setup"])
        self.assertEqual(SUPPORTED_GLOBALS["Profile"], frozenset({"Id", "Name"}))
        # $Permission / $CustomMetadata are deliberately absent (deferred), which
        # is what routes them to the fail-loud path.
        self.assertNotIn("Permission", SUPPORTED_GLOBALS)
        self.assertNotIn("CustomMetadata", SUPPORTED_GLOBALS)

    def test_userinfo_projection_is_a_subset_of_what_user_claims_to_cover(self):
        # The UserInfo projection is the fast path, not the coverage boundary:
        # every claim it maps must be a real $User field name, and $User must not
        # narrow to less than it already returns.
        self.assertEqual(
            set(globals_hydrator._USERINFO_TO_SF.values()),
            {"Id", "ProfileId", "UserType", "OrganizationId"})


class PartitionUnevaluatableRulesTests(unittest.TestCase):
    """The pure per-rule split. Per-RULE, not per-object: one rule mentioning
    $Permission must not blind us to the others on the same object."""

    def test_splits_mixed_list_and_preserves_order(self):
        rules = [_RULE_PLAIN, _RULE_PERM, _RULE_SETUP, _RULE_PROFILE_FIELD]
        evaluatable, skipped = _partition_unevaluatable_rules(rules)

        self.assertEqual([r["name"] for r in evaluatable], ["Max_Discount", "Setup_Gated"])
        self.assertEqual(skipped, [
            {"rule": "Permission_Gated", "paths": ["Permission.Bypass_Validation"]},
            {"rule": "Profile_Field_Gated", "paths": ["Profile.UserLicenseId"]},
        ])

    def test_all_evaluatable_yields_no_skips(self):
        evaluatable, skipped = _partition_unevaluatable_rules([_RULE_PLAIN, _RULE_SETUP])
        self.assertEqual(len(evaluatable), 2)
        self.assertEqual(skipped, [])

    def test_missing_global_refs_key_is_treated_as_no_refs(self):
        # Rules cached before global_refs existed (and the offline harnesses'
        # hand-built rules) must not be mistaken for unevaluatable.
        evaluatable, skipped = _partition_unevaluatable_rules(
            [{"name": "Legacy", "formula": "SBQQ__Discount__c > 50"}])
        self.assertEqual(len(evaluatable), 1)
        self.assertEqual(skipped, [])

    def test_empty_and_none_inputs(self):
        self.assertEqual(_partition_unevaluatable_rules([]), ([], []))
        self.assertEqual(_partition_unevaluatable_rules(None), ([], []))


class UnsupportedGlobalDegradesButKeepsFindingsTests(unittest.TestCase):
    """The deliberate deviation from _degraded_explain_result: a PARTIAL-coverage
    response carries the degraded markers AND the errors it did find. Discarding
    real findings to signal partial coverage would be a net trust loss."""

    def setUp(self):
        self.org = "00Dunsupported_partial"
        _warm(self.org, [_RULE_PLAIN, _RULE_PERM])

    def test_explain_is_degraded_and_still_returns_the_plain_error(self):
        with _no_sf_calls():
            result = process_payload(_payload(error_messages=[_PLAIN_MSG, _PERM_MSG]),
                                     org_id=self.org, salesforce_user_id="005X")

        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "unsupported_global_ref")
        self.assertEqual(result["object_type"], OBJ)
        self.assertEqual(result["unchecked_rules"], ["Permission_Gated"])
        # The half we COULD check is still reported, in full.
        self.assertEqual(_rule_names(result["errors"]), ["Max_Discount"])
        self.assertTrue(result["explanation"])

    def test_health_is_degraded_and_still_returns_the_plain_failure(self):
        with _no_sf_calls():
            result = process_health_payload(_payload(), org_id=self.org, salesforce_user_id="005X")

        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "unsupported_global_ref")
        self.assertEqual(result["unchecked_rules"], ["Permission_Gated"])
        self.assertEqual(_rule_names(result["failing"]), ["Max_Discount"])
        # A real failure still reads red, not 'unknown'.
        self.assertEqual(result["status"], "red")

    def test_unchecked_rules_carries_names_only(self):
        # Privacy: rule names are org metadata (already in error_events). The
        # $-paths and every field value stay out of the response.
        with _no_sf_calls():
            result = process_payload(_payload(error_messages=[_PLAIN_MSG]),
                                     org_id=self.org, salesforce_user_id="005X")
        self.assertEqual(result["unchecked_rules"], ["Permission_Gated"])
        # The $-path itself never ships: it names an org's permission/setting
        # scheme, and the reason code already says all the renderer needs.
        self.assertNotIn("Permission.Bypass_Validation", repr(result))
        self.assertNotIn("paths", result)


class DeliberateExclusionIsNotAFalseNegativeTests(unittest.TestCase):
    """`disagreements` is a backlog of ENGINE bugs — tools/triage drains it as
    such, and a `false_negative` there means "SF errored, we found nothing, and
    nobody knew". A rule we deliberately declined to evaluate is neither silent
    (the response says `unsupported_global_ref` + names it in `unchecked_rules`)
    nor a bug, so logging it dilutes the signal the collection exists to carry.

    `globals_unavailable` is deliberately NOT suppressed: a hydration failure IS
    a real evaluator-side miss worth triaging."""

    def setUp(self):
        self.org = "00Dunsupported_fn"
        _warm(self.org, [_RULE_PLAIN, _RULE_PERM])

    def _log_calls(self, error_messages, org=None):
        with _no_sf_calls(), \
             patch("quopilot.rules.validation._log_evaluator_disagreement_diagnostic") as fn:
            process_payload(_payload(error_messages=error_messages),
                            org_id=org or self.org, salesforce_user_id="005X")
        return fn.call_args_list

    def test_no_row_when_the_only_miss_is_an_excluded_rule(self):
        # SF reported the $Permission rule's message; we found nothing because we
        # deliberately never evaluated it.
        self.assertEqual(self._log_calls([_PERM_MSG]), [])

    def test_an_ordinary_miss_with_full_coverage_still_logs(self):
        # The guard this must not weaken: SF errored, every rule was evaluated,
        # and we still found nothing. That IS a silent engine-side miss.
        org = "00Dunsupported_fn_covered"
        _warm(org, [_RULE_PLAIN])
        with _no_sf_calls(), \
             patch("quopilot.rules.validation._log_evaluator_disagreement_diagnostic") as fn:
            result = process_payload(_payload(discount="10", error_messages=[_PLAIN_MSG]),
                                     org_id=org, salesforce_user_id="005X")

        self.assertEqual(result["evaluation_status"], "ok")
        self.assertEqual(len(fn.call_args_list), 1)

    def test_a_hydration_failure_still_logs(self):
        org = "00Dunsupported_fn_unavailable"
        _warm(org, [_RULE_PLAIN, _RULE_SETUP, _RULE_PERM])
        with patch.object(globals_hydrator, "get_org_auth",
                          side_effect=ConnectionError("dns")), \
             patch("quopilot.rules.validation._log_evaluator_disagreement_diagnostic") as fn:
            result = process_payload(_payload(discount="10", error_messages=[_SETUP_MSG]),
                                     org_id=org, salesforce_user_id="005X")

        self.assertEqual(result["degraded_reason"], "globals_unavailable")
        self.assertEqual(len(fn.call_args_list), 1)


class HealthNeverReadsGreenOnPartialCoverageTests(unittest.TestCase):
    """When the ONLY rules on the object are unevaluatable, there is nothing to
    fail — but 'green' would be a lie. It must read 'unknown'."""

    def setUp(self):
        self.org = "00Dunsupported_only"
        _warm(self.org, [_RULE_PERM])

    def test_status_is_unknown_not_green(self):
        with _no_sf_calls():
            result = process_health_payload(_payload(), org_id=self.org, salesforce_user_id="005X")

        self.assertEqual(result["status"], "unknown")
        self.assertNotEqual(result["status"], "green")
        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "unsupported_global_ref")
        self.assertEqual(result["failing"], [])
        self.assertEqual(result["unchecked_rules"], ["Permission_Gated"])


class AntiFalsePositivePinTests(unittest.TestCase):
    """`$Profile.UserLicenseId != "…"` against an unresolved path collapses to a
    DEFINITE True, so the bare formula fires for every user. Verified: with the
    rule left in the evaluated set, Profile_Field_Gated appears in errors. The
    exclusion in _partition_unevaluatable_rules is what kills it."""

    def setUp(self):
        self.org = "00Dunsupported_fp"
        _warm(self.org, [_RULE_PLAIN, _RULE_PROFILE_FIELD])

    def test_bare_formula_really_does_fire_without_globals(self):
        # Pins the premise, so this suite fails loudly if the evaluator's text
        # null-comparison semantics ever change and quietly make the pin vacuous.
        from quopilot.rules.formula import evaluate, parse_formula
        self.assertIs(
            evaluate(parse_formula(_RULE_PROFILE_FIELD["formula"]),
                     {"SBQQ__Discount__c": 60}),
            True)

    def test_explain_does_not_report_the_unevaluatable_rule(self):
        # Both messages are supplied so the message-text filter can't be what
        # hides the false positive — this also drives the message-index shortcut,
        # which is re-partitioned rather than trusted.
        with _no_sf_calls():
            result = process_payload(_payload(error_messages=[_PLAIN_MSG, _PROFILE_MSG]),
                                     org_id=self.org, salesforce_user_id="005X")

        self.assertNotIn("Profile_Field_Gated", _rule_names(result["errors"]))
        self.assertEqual(_rule_names(result["errors"]), ["Max_Discount"])
        self.assertEqual(result["degraded_reason"], "unsupported_global_ref")
        self.assertEqual(result["unchecked_rules"], ["Profile_Field_Gated"])

    def test_health_full_scan_does_not_report_it_either(self):
        # Health has no errorMessages, so this is the full-scan path.
        with _no_sf_calls():
            result = process_health_payload(_payload(), org_id=self.org, salesforce_user_id="005X")

        self.assertNotIn("Profile_Field_Gated", _rule_names(result["failing"]))
        self.assertEqual(_rule_names(result["failing"]), ["Max_Discount"])
        self.assertEqual(result["unchecked_rules"], ["Profile_Field_Gated"])


class RelationshipStyleUserPathIsExcludedTests(unittest.TestCase):
    """$User.Manager.Email is the one unresolvable path the fetch layer CANNOT
    report: the SOQL succeeds, so `failed_families` stays empty and the value is
    a plain None. Classifying it unsupported is what keeps it out of evaluation
    — otherwise the `!=` collapses to a definite True and the rule fires for
    everyone, exactly like the $Profile.UserLicenseId pin."""

    def setUp(self):
        self.org = "00Dunsupported_traversal"
        _warm(self.org, [_RULE_PLAIN, _RULE_USER_TRAVERSAL])

    def test_bare_formula_really_does_fire_without_globals(self):
        from quopilot.rules.formula import evaluate, parse_formula
        self.assertIs(
            evaluate(parse_formula(_RULE_USER_TRAVERSAL["formula"]),
                     {"SBQQ__Discount__c": 60}),
            True)

    def test_explain_excludes_it_and_says_so(self):
        with _no_sf_calls():
            result = process_payload(
                _payload(error_messages=[_PLAIN_MSG, _MANAGER_MSG]),
                org_id=self.org, salesforce_user_id="005X")

        self.assertEqual(result["degraded_reason"], "unsupported_global_ref")
        self.assertEqual(result["unchecked_rules"], ["Manager_Gated"])
        self.assertEqual(_rule_names(result["errors"]), ["Max_Discount"])

    def test_health_does_not_report_it_either(self):
        with _no_sf_calls():
            result = process_health_payload(_payload(), org_id=self.org,
                                            salesforce_user_id="005X")

        self.assertEqual(_rule_names(result["failing"]), ["Max_Discount"])
        self.assertEqual(result["unchecked_rules"], ["Manager_Gated"])


class AntiFalseNegativePinTests(unittest.TestCase):
    """`AND(NOT($Permission.X), D > 50)` null-poisons to None, so the rule never
    fires and the quote reads green. Excluding it doesn't make it fire — nothing
    can, we don't know the answer — but the response must say so."""

    def setUp(self):
        self.org = "00Dunsupported_fn"
        _warm(self.org, [_RULE_PERM])

    def test_bare_formula_really_does_null_poison(self):
        from quopilot.rules.formula import evaluate, parse_formula
        self.assertIsNone(
            evaluate(parse_formula(_RULE_PERM["formula"]), {"SBQQ__Discount__c": 60}))

    def test_explain_is_degraded_not_a_silent_clean_pass(self):
        with _no_sf_calls():
            result = process_payload(_payload(), org_id=self.org, salesforce_user_id="005X")

        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "unsupported_global_ref")
        self.assertEqual(result["unchecked_rules"], ["Permission_Gated"])

    def test_health_is_degraded_not_green(self):
        with _no_sf_calls():
            result = process_health_payload(_payload(), org_id=self.org, salesforce_user_id="005X")

        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertNotEqual(result["status"], "green")


class NoDollarRefsIsUnchangedTests(unittest.TestCase):
    """The no-regression gate. The overwhelming majority of orgs use no $-refs at
    all; their responses must be byte-identical to before this contract."""

    def setUp(self):
        self.org = "00Dno_dollar_refs"
        _warm(self.org, [_RULE_PLAIN])

    def test_explain_body_is_unchanged(self):
        with _no_sf_calls():
            result = process_payload(_payload(error_messages=[_PLAIN_MSG]),
                                     org_id=self.org, salesforce_user_id="005X")

        self.assertEqual(set(result), {"evaluation_status", "explanation", "errors"})
        self.assertEqual(result["evaluation_status"], "ok")
        self.assertEqual(_rule_names(result["errors"]), ["Max_Discount"])

    def test_health_body_is_unchanged(self):
        with _no_sf_calls():
            result = process_health_payload(_payload(), org_id=self.org, salesforce_user_id="005X")

        self.assertEqual(set(result), {"evaluation_status", "status", "failing", "at_risk"})
        self.assertEqual(result["evaluation_status"], "ok")
        self.assertEqual(result["status"], "red")

    def test_clean_quote_still_reads_green(self):
        with _no_sf_calls():
            result = process_health_payload(_payload(discount="10"),
                                            org_id=self.org, salesforce_user_id="005X")
        self.assertEqual(result["status"], "green")
        self.assertEqual(result["evaluation_status"], "ok")


class GlobalsUnavailableIsDistinctTests(unittest.TestCase):
    """Sub-gap 1b: a SUPPORTED family that fails to hydrate is a different
    problem from one we never built. `globals_unavailable` means "retry";
    `unsupported_global_ref` means "this rule wasn't checked, and won't be".
    Collapsing them makes the retry advice wrong — the same argument that split
    llm_status into `failed` vs `no_api_key`."""

    def setUp(self):
        self.org = "00Dglobals_unavailable"
        _warm(self.org, [_RULE_PLAIN, _RULE_SETUP])
        for c in (globals_hydrator._user_globals_cache,
                  globals_hydrator._org_default_cache,
                  globals_hydrator._profile_cache,
                  globals_hydrator._setup_values_cache,
                  globals_hydrator._setup_field_types_cache,
                  globals_hydrator._negative_cache):
            c.clear()

    @staticmethod
    def _resp(status=200, body=None):
        m = MagicMock()
        m.status_code = status
        m.json.return_value = body or {}
        m.text = str(body or "")
        return m

    def _setup_soql_fails(self):
        """The rep's $User SOQL and the org-Id UserInfo both succeed; the
        $Setup rows query 500s."""
        return patch("quopilot.rules.globals_hydrator.requests.get", side_effect=[
            self._resp(200, {"records": [{"Id": "005X", "ProfileId": "00eX",
                                          "UserType": "STANDARD"}]}),
            self._resp(200, {"organization_id": "00DX"}),
            self._resp(500, {"error": "boom"}),
        ])

    def test_setup_soql_failure_is_globals_unavailable(self):
        with patch.object(globals_hydrator, "get_org_auth",
                          return_value=("tok", "https://x.my.salesforce.com")), \
             self._setup_soql_fails():
            result = process_payload(_payload(error_messages=[_PLAIN_MSG]),
                                     org_id=self.org, salesforce_user_id="005X")

        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "globals_unavailable")
        self.assertEqual(result["object_type"], OBJ)
        # Distinct from the unsupported reason, and no rule was SKIPPED — $Setup
        # is implemented, it just couldn't be fetched this time.
        self.assertNotIn("unchecked_rules", result)
        # And the errors we did find still come back.
        self.assertEqual(_rule_names(result["errors"]), ["Max_Discount"])

    def test_hydration_failure_dominates_an_unsupported_path(self):
        # Both problems at once: the rules we DID evaluate saw nulls they
        # shouldn't have, so the answer itself is untrustworthy and "retry" is
        # the actionable advice. unchecked_rules is still attached, so naming the
        # retryable reason costs no information.
        org = "00Dglobals_both"
        _warm(org, [_RULE_PLAIN, _RULE_SETUP, _RULE_PERM])
        with patch.object(globals_hydrator, "get_org_auth",
                          return_value=("tok", "https://x.my.salesforce.com")), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=ConnectionError("dns")):
            result = process_health_payload(_payload(), org_id=org, salesforce_user_id="005X")

        self.assertEqual(result["degraded_reason"], "globals_unavailable")
        self.assertEqual(result["unchecked_rules"], ["Permission_Gated"])


class StreamingCarriesTheMarkersTests(unittest.TestCase):
    """The frozen NDJSON contract is unaffected: streaming and non-streaming run
    the same _load_health_context / _evaluate_health, so the markers ride on the
    single terminal `result` event. No new phase event."""

    def setUp(self):
        self.org = "00Dunsupported_stream"
        _warm(self.org, [_RULE_PLAIN, _RULE_PERM])

    def test_one_terminal_result_with_markers_and_no_extra_phases(self):
        with _no_sf_calls():
            events = list(stream_health_payload(_payload(), org_id=self.org,
                                                salesforce_user_id="005X"))

        results = [e for e in events if e.get("event") == "result"]
        self.assertEqual(len(results), 1)
        self.assertIs(results[0], events[-1])
        # Warm namespace -> evaluating, result. Nothing new was added.
        self.assertEqual([e.get("phase") for e in events if e.get("event") == "phase"],
                         ["evaluating"])

        self.assertEqual(results[0]["evaluation_status"], "degraded")
        self.assertEqual(results[0]["degraded_reason"], "unsupported_global_ref")
        self.assertEqual(results[0]["unchecked_rules"], ["Permission_Gated"])

    def test_result_event_equals_the_non_streaming_body(self):
        with _no_sf_calls():
            events = list(stream_health_payload(_payload(), org_id=self.org,
                                                salesforce_user_id="005X"))
            plain = process_health_payload(_payload(), org_id=self.org,
                                           salesforce_user_id="005X")

        streamed = {k: v for k, v in events[-1].items() if k != "event"}
        self.assertEqual(streamed, plain)


class CascadeSiblingGetsGlobalsTests(unittest.TestCase):
    """Sub-gap 1c: the cascade path evaluates a synthesized SIBLING record with
    the same rules, so it needs the same $-globals. Without hydration every
    $-reference there resolved to None — including the fully-supported families —
    so a bypass-wrapped rule could never be reported as a cascade."""

    def setUp(self):
        self.org = "00Dcascade_globals"
        _warm(self.org, [_RULE_PLAIN, _RULE_PERM])
        # `attributes.type` is what the real _build_simulated_sibling carries
        # down from the REST fetch; get_validation_error_details reads it.
        self.sibling = {"attributes": {"type": OBJ},
                        "Id": "a0Rsibling", "SBQQ__Discount__c": 60}
        patch.object(cascades, "_resolve_opportunity_id", return_value="006OPP").start()
        patch.object(cascades, "_find_primary_sibling",
                     return_value=("a0Rsibling", "Q-0001")).start()
        patch.object(cascades, "_build_simulated_sibling",
                     return_value=self.sibling).start()
        self.addCleanup(patch.stopall)

    def _trigger(self):
        return {"Id": "a0Rmine", "SBQQ__Primary__c": True,
                "SBQQ__Opportunity2__c": "006OPP"}

    def test_attach_globals_is_called_with_the_sibling_record(self):
        with patch.object(cascades, "attach_globals") as ag:
            cascades.evaluate_cascades(self._trigger(), OBJ, self.org)
        ag.assert_called_once_with(self.sibling, self.org, OBJ, sf_user_id=None)

    def test_sibling_hydrates_under_the_requesting_rep(self):
        # The sibling is evaluated by the same $-gated rules as the main record,
        # so it must resolve the SAME rep's $User/$Profile. Threading a different
        # identity here would let a bypass apply on one path and not the other.
        with patch.object(cascades, "attach_globals") as ag:
            cascades.evaluate_cascades(self._trigger(), OBJ, self.org,
                                       sf_user_id="005REP")
        ag.assert_called_once_with(self.sibling, self.org, OBJ, sf_user_id="005REP")

    def test_sibling_record_receives_globals(self):
        def _fake(record, org_id, object_type, sf_user_id=None):
            record["_globals"] = {"Setup": {"Bypass__c": {"Bypass_Validation__c": False}}}
            return {"unsupported": [], "failed_families": []}

        with patch.object(cascades, "attach_globals", side_effect=_fake):
            cascades.evaluate_cascades(self._trigger(), OBJ, self.org)
        self.assertIn("_globals", self.sibling)

    def test_unevaluatable_rules_are_excluded_from_the_cascade_too(self):
        # A bogus fire here would be reported against a sibling record the rep
        # isn't even editing — the worst place for a false positive.
        with patch.object(cascades, "attach_globals",
                          return_value={"unsupported": [], "failed_families": []}):
            errors = cascades.evaluate_cascades(self._trigger(), OBJ, self.org)
        self.assertNotIn("Permission_Gated", _rule_names(errors))

    def test_a_reported_globals_failure_does_not_degrade_the_cascade_path(self):
        # Cascades stay best-effort by this module's contract: attach_globals'
        # status is deliberately NOT propagated here, so a hydration problem on
        # the sibling can't flip the main response's markers. The main record's
        # own hydration decides those.
        with patch.object(cascades, "attach_globals",
                          return_value={"unsupported": [], "failed_families": ["Setup"]}):
            errors = cascades.evaluate_cascades(self._trigger(), OBJ, self.org)
        self.assertEqual(_rule_names(errors), ["Max_Discount"])


class HydratorStatusShapeTests(unittest.TestCase):
    """attach_globals returns a status instead of None, and still never raises."""

    def test_empty_index_returns_an_empty_status(self):
        org = "00Dstatus_empty"
        _warm(org, [_RULE_PLAIN])
        rec = {}
        self.assertEqual(globals_hydrator.attach_globals(rec, org, OBJ),
                         {"unsupported": [], "failed_families": []})
        self.assertNotIn("_globals", rec)

    def test_unsupported_paths_are_reported_without_touching_salesforce(self):
        org = "00Dstatus_unsupported"
        _warm(org, [_RULE_PERM])
        with _no_sf_calls():
            status = globals_hydrator.attach_globals({}, org, OBJ)
        self.assertEqual(status["unsupported"], ["Permission.Bypass_Validation"])
        self.assertEqual(status["failed_families"], [])

    def test_an_unsupported_field_of_a_supported_family_needs_no_fetch(self):
        # $Profile IS hydrated, but only {Id, Name}. An org referencing only
        # $Profile.UserLicenseId must not pay for a UserInfo + Profile round-trip
        # to populate a value nothing will read — and a failure on that pointless
        # fetch would mislabel the org `globals_unavailable` (retry) when its real
        # problem is `unsupported_global_ref` (we never built this).
        org = "00Dstatus_profile_field"
        _warm(org, [_RULE_PROFILE_FIELD])
        with _no_sf_calls():
            status = globals_hydrator.attach_globals({}, org, OBJ)
        self.assertEqual(status["unsupported"], ["Profile.UserLicenseId"])
        self.assertEqual(status["failed_families"], [])

    def test_an_unexpected_exception_is_reported_not_raised(self):
        org = "00Dstatus_boom"
        with patch.object(cache, "load_global_ref_index", side_effect=RuntimeError("boom")):
            status = globals_hydrator.attach_globals({}, org, OBJ)
        self.assertEqual(status["failed_families"], ["unknown"])


if __name__ == "__main__":
    unittest.main()
