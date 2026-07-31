"""Request-time hydration of record['_globals'] from $-references.

Scope: $Setup (3-tier user → profile → org-default), $User (the four UserInfo
claims directly, any other field via one SOQL) and $Profile ({Id, Name}).
$Permission / $CustomMetadata are deliberately not implemented — they fail loud
instead; see tests/test_unsupported_globals.py.

Failure mode: null value + WARN log, and — this is the part that changed — a
REPORTED failure. attach_globals returns {'unsupported', 'failed_families'} and
validation.py turns a non-empty failed_families into
`degraded_reason: "globals_unavailable"`. The 3VL evaluator still propagates the
None, but a transient SOQL failure no longer looks like an admin having
intentionally flipped the bypass to true.

These tests mock get_org_auth + requests.get so they don't need a live SF org.
"""

import unittest
from unittest.mock import MagicMock, patch

from quopilot.rules.formula import evaluate, parse_formula
from quopilot.storage import cache

ORG = "_phase3_test_org"
OBJ = "SBQQ__Quote__c"
ACCESS = "test-token"
INSTANCE = "https://test.my.salesforce.com"

USER_ID = "005000000000001"
PROFILE_ID = "00e000000000001"
ORG_DEFAULT_ID = "00D000000000001"


def _mock_resp(status=200, body=None):
    m = MagicMock()
    m.status_code = status
    m.json.return_value = body or {}
    m.text = str(body or "")
    return m


def _userinfo():
    return _mock_resp(200, {
        "user_id": USER_ID,
        "profile_id": PROFILE_ID,
        "organization_id": ORG_DEFAULT_ID,
        "user_type": "STANDARD",
    })


def _soql_records(*rows):
    return _mock_resp(200, {"records": list(rows)})


def _describe(*name_type_pairs):
    """Mock a custom-setting Describe response: fields carry a `type` ("boolean"
    for a Checkbox, "string" for text, etc.), the shape _load_setting_field_types
    reads to decide boolean-vs-null defaulting of unset $Setup fields."""
    return _mock_resp(200, {"fields": [
        {"name": name, "type": t} for name, t in name_type_pairs
    ]})


def _seed_index(*dotted_paths):
    """Seed the cache so attach_globals reads the same paths every test.
    Backend-agnostic: overwrites whatever was there (memory or Redis) by
    storing a single fake rule whose global_refs are the desired set —
    aggregation in store_validation_rules then becomes that set."""
    cache.store_validation_rules(OBJ, [{
        "name": "Seed",
        "formula": "",
        "error_message": "msg",
        "prior_fields": [],
        "formula_fields": [],
        "global_refs": list(dotted_paths),
    }], org_id=ORG)


def _reset_hydrator_caches():
    """The hydrator keeps small in-process TTL caches. Wipe between tests so
    one test doesn't leak a fetched UserInfo into the next."""
    from quopilot.rules import globals_hydrator
    globals_hydrator._user_globals_cache.clear()
    globals_hydrator._profile_cache.clear()
    globals_hydrator._setup_values_cache.clear()
    globals_hydrator._setup_field_types_cache.clear()


class FastPathTests(unittest.TestCase):
    """No $-refs in the index → zero network, zero record mutation. This is
    the path that matters most: most orgs won't use $-refs at all."""

    def setUp(self):
        _seed_index()   # empty index — overwrites any prior fixture
        _reset_hydrator_caches()

    def test_empty_index_no_op(self):
        from quopilot.rules.globals_hydrator import attach_globals
        # No store_validation_rules call → index is empty
        rec = {"SBQQ__Status__c": "Draft"}
        with patch("quopilot.rules.globals_hydrator.get_org_auth") as ga:
            attach_globals(rec, ORG, OBJ)
        ga.assert_not_called()
        self.assertNotIn("_globals", rec)

    def test_no_op_does_not_touch_existing_globals(self):
        # An upstream caller might pre-attach _globals (tests, replay tooling).
        # The hydrator's empty-index fast-path must not stomp it.
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {"_globals": {"sentinel": True}}
        attach_globals(rec, ORG, OBJ)
        self.assertEqual(rec["_globals"], {"sentinel": True})


class FamilyGroupingTests(unittest.TestCase):
    """Pure helper: split dotted paths by their first segment. The hydrator
    uses this to dispatch per family. Tested in isolation because it's the
    one piece guaranteed to need a unit test if family scope ever changes."""

    def test_groups_paths_by_first_segment(self):
        from quopilot.rules.globals_hydrator import _group_by_family
        out = _group_by_family([
            "Setup.Bypass__c.Bypass_Validation__c",
            "Setup.OtherType__c.X",
            "User.ProfileId",
            "User.UserType",
        ])
        self.assertEqual(out, {
            "Setup": [
                "Setup.Bypass__c.Bypass_Validation__c",
                "Setup.OtherType__c.X",
            ],
            "User": ["User.ProfileId", "User.UserType"],
        })


class UserHydrationTests(unittest.TestCase):
    """$User.{Id,ProfileId,UserType,OrganizationId} come straight off
    /services/oauth2/userinfo. Any OTHER $User field goes through the SOQL
    fallback — see ArbitraryUserFieldTests."""

    def setUp(self):
        _seed_index("User.ProfileId", "User.UserType")
        _reset_hydrator_caches()

    def test_userinfo_populates_referenced_fields(self):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   return_value=_userinfo()):
            attach_globals(rec, ORG, OBJ)
        self.assertEqual(rec["_globals"]["User"]["ProfileId"], PROFILE_ID)
        self.assertEqual(rec["_globals"]["User"]["UserType"], "STANDARD")

    def test_userinfo_http_failure_resolves_to_null_no_raise(self):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   return_value=_mock_resp(500, {"error": "boom"})):
            attach_globals(rec, ORG, OBJ)
        # Hydrator MUST NOT raise; downstream rule eval gets None for the path,
        # 3VL makes the surrounding AND/NOT propagate null.
        self.assertIsNone(rec.get("_globals", {}).get("User", {}).get("ProfileId"))

    def test_userinfo_network_exception_resolves_to_null_no_raise(self):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=ConnectionError("dns")):
            attach_globals(rec, ORG, OBJ)
        self.assertIsNone(rec.get("_globals", {}).get("User", {}).get("ProfileId"))

    def test_userinfo_cached_across_calls(self):
        # Second attach_globals call against the same org reuses the UserInfo
        # — the ~1h55m TTL design intent.
        from quopilot.rules.globals_hydrator import attach_globals
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   return_value=_userinfo()) as rg:
            attach_globals({}, ORG, OBJ)
            attach_globals({}, ORG, OBJ)
        self.assertEqual(rg.call_count, 1)


class ProfileIdSoqlFallbackTests(unittest.TestCase):
    """UserInfo (/services/oauth2/userinfo) doesn't return profile_id — that
    field doesn't exist on the OIDC profile claim. Without ProfileId we can't
    look up the profile tier of any $Setup hierarchical custom setting, which
    means bypass-wrapped rules with profile-scoped Bypass__c rows silently
    fail to bypass. The hydrator falls back to a one-shot SOQL when UserInfo
    returns a user_id but no profile_id."""

    def setUp(self):
        _seed_index("Setup.Bypass__c.Bypass_Validation__c")
        _reset_hydrator_caches()

    @staticmethod
    def _userinfo_without_profile():
        return _mock_resp(200, {
            "user_id": USER_ID,
            "organization_id": ORG_DEFAULT_ID,
            "user_type": "STANDARD",
            # profile_id intentionally absent — production case.
        })

    def test_soql_fallback_fills_profileid_when_userinfo_omits_it(self):
        from quopilot.rules import globals_hydrator
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[
                       self._userinfo_without_profile(),
                       _soql_records({"ProfileId": PROFILE_ID}),
                       _soql_records(),   # empty setup-rows query
                   ]):
            globals_hydrator.attach_globals({}, ORG, OBJ)

        cached = globals_hydrator._user_globals_cache[ORG]["data"]
        self.assertEqual(cached["ProfileId"], PROFILE_ID)
        self.assertEqual(cached["Id"], USER_ID)

    def test_soql_fallback_skipped_when_userinfo_includes_profile_id(self):
        # Forward-compat path: if SF ever starts returning profile_id in the
        # OIDC claim, we use it directly and skip the SOQL fetch.
        from quopilot.rules import globals_hydrator
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(), _soql_records(),
                                _describe(("Bypass_Validation__c", "boolean"))]) as rg:
            globals_hydrator.attach_globals({}, ORG, OBJ)

        # Three HTTP calls: UserInfo + setup-rows SOQL + the setting Describe.
        # Crucially NOT the ProfileId SOQL fallback (userinfo already had it).
        self.assertEqual(rg.call_count, 3)
        self.assertEqual(
            globals_hydrator._user_globals_cache[ORG]["data"]["ProfileId"],
            PROFILE_ID,
        )

    def test_soql_fallback_failure_leaves_profileid_none_no_raise(self):
        from quopilot.rules import globals_hydrator
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[
                       self._userinfo_without_profile(),
                       _mock_resp(500, {"error": "boom"}),
                       _soql_records(),
                   ]):
            globals_hydrator.attach_globals({}, ORG, OBJ)

        cached = globals_hydrator._user_globals_cache[ORG]["data"]
        self.assertIsNone(cached["ProfileId"])
        # User id is still set — partial hydration is the design intent.
        self.assertEqual(cached["Id"], USER_ID)


class ArbitraryUserFieldTests(unittest.TestCase):
    """UserInfo carries only the four _USERINFO_TO_SF claims, so $User.Email and
    friends used to resolve to a PRESENT key holding None — indistinguishable
    from a real null to the evaluator, and invisible to a family-level allowlist
    (sub-gap 1a). They now come from one SOQL against User, merged into the same
    per-org cache entry."""

    def setUp(self):
        _seed_index("User.Email", "User.UserType")
        _reset_hydrator_caches()

    def test_non_projected_field_resolves_via_soql(self):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(),
                                _soql_records({"Email": "rep@example.com"})]):
            status = attach_globals(rec, ORG, OBJ)

        self.assertEqual(rec["_globals"]["User"]["Email"], "rep@example.com")
        # UserType came free with UserInfo — the SOQL only asks for what's missing.
        self.assertEqual(rec["_globals"]["User"]["UserType"], "STANDARD")
        self.assertEqual(status, {"unsupported": [], "failed_families": []})

    def test_soql_asks_only_for_the_missing_fields(self):
        from quopilot.rules.globals_hydrator import attach_globals
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(),
                                _soql_records({"Email": "rep@example.com"})]) as rg:
            attach_globals({}, ORG, OBJ)

        soql = rg.call_args_list[1].kwargs["params"]["q"]
        self.assertEqual(soql, f"SELECT Email FROM User WHERE Id = '{USER_ID}'")

    def test_fetched_field_is_cached_across_calls(self):
        from quopilot.rules import globals_hydrator
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(),
                                _soql_records({"Email": "rep@example.com"})]) as rg:
            globals_hydrator.attach_globals({}, ORG, OBJ)
            globals_hydrator.attach_globals({}, ORG, OBJ)

        # Second request adds no round-trip: the SOQL result was merged into the
        # cached UserInfo entry, so at most one extra call per token cycle.
        self.assertEqual(rg.call_count, 2)
        self.assertEqual(globals_hydrator._user_globals_cache[ORG]["data"]["Email"],
                         "rep@example.com")

    def test_soql_failure_is_reported_not_silently_null(self):
        # The whole point: a fetch that FAILED must not look like a field that is
        # genuinely null, or a transient SOQL error silently rewrites the rule.
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(), _mock_resp(500, {"error": "boom"})]):
            status = attach_globals(rec, ORG, OBJ)

        self.assertIsNone(rec["_globals"]["User"]["Email"])
        self.assertEqual(status["failed_families"], ["User"])

    def test_a_genuinely_null_field_is_not_a_failure(self):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(), _soql_records({"Email": None})]):
            status = attach_globals(rec, ORG, OBJ)

        self.assertIsNone(rec["_globals"]["User"]["Email"])
        self.assertEqual(status["failed_families"], [])


class ProfileHydrationTests(unittest.TestCase):
    """$Profile.{Id, Name}. Id is free — it IS the ProfileId $User resolves.
    Name costs one SOQL per profile per token cycle.

    Why it matters: `$Profile.Name != "System Administrator"` against an
    unresolved path collapses to a DEFINITE True, so the rule fires for every
    user including the admins Salesforce would exempt."""

    def setUp(self):
        _seed_index("Profile.Name", "Profile.Id")
        _reset_hydrator_caches()

    @staticmethod
    def _profile_row(name="System Administrator"):
        return _soql_records({"Name": name})

    def test_name_and_id_resolve(self):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(), self._profile_row()]) as rg:
            status = attach_globals(rec, ORG, OBJ)

        self.assertEqual(rec["_globals"]["Profile"]["Name"], "System Administrator")
        self.assertEqual(rec["_globals"]["Profile"]["Id"], PROFILE_ID)
        self.assertEqual(status, {"unsupported": [], "failed_families": []})
        soql = rg.call_args_list[1].kwargs["params"]["q"]
        self.assertEqual(soql, f"SELECT Name FROM Profile WHERE Id = '{PROFILE_ID}'")

    def test_profile_is_cached_across_calls(self):
        from quopilot.rules import globals_hydrator
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(), self._profile_row()]) as rg:
            globals_hydrator.attach_globals({}, ORG, OBJ)
            globals_hydrator.attach_globals({}, ORG, OBJ)
        self.assertEqual(rg.call_count, 2)

    def test_profile_query_failure_is_reported(self):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(), _mock_resp(500, {"error": "boom"})]):
            status = attach_globals(rec, ORG, OBJ)

        self.assertIsNone(rec["_globals"]["Profile"]["Name"])
        self.assertEqual(status["failed_families"], ["Profile"])

    def test_no_profile_id_is_reported_not_silently_null(self):
        from quopilot.rules.globals_hydrator import attach_globals
        userinfo_no_profile = _mock_resp(200, {
            "user_id": USER_ID, "organization_id": ORG_DEFAULT_ID,
            "user_type": "STANDARD",
        })
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[userinfo_no_profile,
                                _mock_resp(500, {"error": "boom"})]):   # ProfileId fallback fails
            status = attach_globals({}, ORG, OBJ)

        # Both the User fallback and the Profile lookup it feeds are reported.
        self.assertEqual(status["failed_families"], ["User", "Profile"])

    def test_profile_gate_evaluates_correctly_once_hydrated(self):
        # The end-to-end point of implementing $Profile: the admin bypass works.
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {"SBQQ__Discount__c": 60}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(), self._profile_row()]):
            attach_globals(rec, ORG, OBJ)

        ast = parse_formula(
            'AND($Profile.Name != "System Administrator", SBQQ__Discount__c > 50)')
        self.assertIs(evaluate(ast, rec), False)   # admin is exempt


class SetupThreeTierTests(unittest.TestCase):
    """Hierarchical custom-setting resolution: user-scoped row wins over
    profile-scoped, which wins over org-default. Per FIELD (not per row) —
    a user-scoped row with field=null still falls through to the next tier
    for that field, matching SF semantics.

    Type-aware unset-field defaulting is deliberately DISABLED here (the
    Describe call is stubbed to fail, so field types are unavailable and an
    unset field falls back to None). This isolates pure tier precedence; the
    boolean-vs-null defaulting of unset fields is covered by
    SetupUnsetFieldTypeTests."""

    def setUp(self):
        _seed_index("Setup.Bypass__c.Bypass_Validation__c")
        _reset_hydrator_caches()

    def _call(self, setup_rows):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(), _soql_records(*setup_rows),
                                _mock_resp(500, {"error": "describe-off"})]):
            attach_globals(rec, ORG, OBJ)
        return rec.get("_globals", {}).get("Setup", {}).get("Bypass__c", {})

    def test_user_row_wins_over_profile_and_org(self):
        out = self._call([
            {"SetupOwnerId": USER_ID, "Bypass_Validation__c": True},
            {"SetupOwnerId": PROFILE_ID, "Bypass_Validation__c": False},
            {"SetupOwnerId": ORG_DEFAULT_ID, "Bypass_Validation__c": False},
        ])
        self.assertEqual(out["Bypass_Validation__c"], True)

    def test_profile_row_wins_when_no_user_row(self):
        out = self._call([
            {"SetupOwnerId": PROFILE_ID, "Bypass_Validation__c": True},
            {"SetupOwnerId": ORG_DEFAULT_ID, "Bypass_Validation__c": False},
        ])
        self.assertEqual(out["Bypass_Validation__c"], True)

    def test_org_default_used_when_neither_user_nor_profile_row(self):
        out = self._call([
            {"SetupOwnerId": ORG_DEFAULT_ID, "Bypass_Validation__c": False},
        ])
        self.assertEqual(out["Bypass_Validation__c"], False)

    def test_user_row_with_null_field_falls_through_per_field(self):
        # Match SF: tier resolution is per-field, not per-row. A user-scoped
        # row that's silent on this field should not block the profile/org
        # row's value.
        out = self._call([
            {"SetupOwnerId": USER_ID, "Bypass_Validation__c": None},
            {"SetupOwnerId": ORG_DEFAULT_ID, "Bypass_Validation__c": True},
        ])
        self.assertEqual(out["Bypass_Validation__c"], True)

    def test_no_rows_anywhere_yields_null(self):
        out = self._call([])
        self.assertIsNone(out["Bypass_Validation__c"])

    def test_soql_failure_yields_null_no_raise(self):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(), _mock_resp(500, {"error": "boom"})]):
            attach_globals(rec, ORG, OBJ)
        bypass = rec.get("_globals", {}).get("Setup", {}).get("Bypass__c", {})
        self.assertIsNone(bypass.get("Bypass_Validation__c"))


class BypassRuleIntegrationTests(unittest.TestCase):
    """End-to-end: real bypass-wrapped rule evaluated against a hydrated
    record. Reached via the hydrator instead of a hand-built _globals dict.

    Type-aware unset-field defaulting is deliberately DISABLED here (Describe
    stubbed to fail → field types unavailable → an unset field stays None), so
    the 'no setup records → rule doesn't fire' fail-safe still holds. The
    boolean-defaulting case (unset bypass Checkbox → False → rule fires) is
    covered by SetupUnsetFieldTypeTests."""

    BYPASS_RULE = (
        'AND('
        ' NOT($Setup.Bypass__c.Bypass_Validation__c),'
        ' OR(SBQQ__Status__c == "Approved", SBQQ__Primary__c == TRUE)'
        ')'
    )

    def setUp(self):
        _seed_index("Setup.Bypass__c.Bypass_Validation__c")
        _reset_hydrator_caches()

    def _fires(self, setup_rows, record):
        from quopilot.rules.globals_hydrator import attach_globals
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(), _soql_records(*setup_rows),
                                _mock_resp(500, {"error": "describe-off"})]):
            attach_globals(record, ORG, OBJ)
        return bool(evaluate(parse_formula(self.BYPASS_RULE), record, is_new=False))

    def test_org_default_false_branch_triggers_rule(self):
        self.assertTrue(self._fires(
            [{"SetupOwnerId": ORG_DEFAULT_ID, "Bypass_Validation__c": False}],
            {"SBQQ__Status__c": "Approved", "SBQQ__Primary__c": False},
        ))

    def test_user_bypass_true_overrides(self):
        self.assertFalse(self._fires(
            [{"SetupOwnerId": USER_ID, "Bypass_Validation__c": True},
             {"SetupOwnerId": ORG_DEFAULT_ID, "Bypass_Validation__c": False}],
            {"SBQQ__Status__c": "Approved", "SBQQ__Primary__c": True},
        ))

    def test_no_setup_records_rule_does_not_fire(self):
        # Fail-safe: no $Setup row at any tier → 3VL → AND short-circuits to
        # null/false → rule doesn't fire. Same observable behavior as bypass=true.
        self.assertFalse(self._fires(
            [],
            {"SBQQ__Status__c": "Approved", "SBQQ__Primary__c": True},
        ))


class SetupUnsetFieldTypeTests(unittest.TestCase):
    """Type-aware defaulting of UNSET $Setup fields. Salesforce stores an unset
    hierarchy-custom-setting Checkbox as false (not null), so an unset boolean
    field must resolve to False while every other unset type stays None. The
    field's Describe `type` is fetched once per (org_id, setting_type) and
    cached; a failed/unavailable Describe falls back to the pre-fix None."""

    def setUp(self):
        _reset_hydrator_caches()

    def _bypass(self, index_paths, setup_rows, describe_resp):
        _seed_index(*index_paths)
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(), _soql_records(*setup_rows),
                                describe_resp]):
            attach_globals(rec, ORG, OBJ)
        return rec.get("_globals", {}).get("Setup", {}).get("Bypass__c", {})

    def test_unset_boolean_field_defaults_to_false(self):
        out = self._bypass(
            ["Setup.Bypass__c.Bypass_Validation__c"],
            [],   # no row at any tier
            _describe(("Bypass_Validation__c", "boolean")),
        )
        self.assertIs(out["Bypass_Validation__c"], False)

    def test_unset_non_boolean_field_stays_none(self):
        out = self._bypass(
            ["Setup.Bypass__c.Some_Text__c"],
            [],
            _describe(("Some_Text__c", "string")),
        )
        self.assertIsNone(out["Some_Text__c"])

    def test_mixed_unset_boolean_false_and_text_none(self):
        out = self._bypass(
            ["Setup.Bypass__c.Bypass_Validation__c", "Setup.Bypass__c.Some_Text__c"],
            [],
            _describe(("Bypass_Validation__c", "boolean"),
                      ("Some_Text__c", "string")),
        )
        self.assertIs(out["Bypass_Validation__c"], False)
        self.assertIsNone(out["Some_Text__c"])

    def test_stored_boolean_value_unchanged_and_precedence_holds(self):
        # A field with a real stored value is never coerced, even when boolean:
        # the user-tier False wins over the org-default True (precedence), and
        # stays exactly False rather than being defaulted.
        out = self._bypass(
            ["Setup.Bypass__c.Bypass_Validation__c"],
            [{"SetupOwnerId": USER_ID, "Bypass_Validation__c": False},
             {"SetupOwnerId": ORG_DEFAULT_ID, "Bypass_Validation__c": True}],
            _describe(("Bypass_Validation__c", "boolean")),
        )
        self.assertIs(out["Bypass_Validation__c"], False)

    def test_describe_http_failure_unset_boolean_stays_none(self):
        out = self._bypass(
            ["Setup.Bypass__c.Bypass_Validation__c"],
            [],
            _mock_resp(500, {"error": "boom"}),
        )
        self.assertIsNone(out["Bypass_Validation__c"])

    def test_describe_network_exception_unset_boolean_stays_none(self):
        _seed_index("Setup.Bypass__c.Bypass_Validation__c")
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(), _soql_records(),
                                ConnectionError("dns")]):
            attach_globals(rec, ORG, OBJ)
        out = rec.get("_globals", {}).get("Setup", {}).get("Bypass__c", {})
        self.assertIsNone(out["Bypass_Validation__c"])

    def test_field_types_cached_across_calls(self):
        # Describe happens at most once per (org_id, setting_type) per TTL — the
        # hot-path constraint: no per-request Describe round-trip.
        _seed_index("Setup.Bypass__c.Bypass_Validation__c")
        from quopilot.rules import globals_hydrator
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(), _soql_records(),
                                _describe(("Bypass_Validation__c", "boolean")),
                                # second attach_globals: only the setup-rows SOQL
                                # re-fires? No — both rows and types are cached,
                                # and UserInfo too, so no further calls.
                                ]):
            globals_hydrator.attach_globals({}, ORG, OBJ)
            globals_hydrator.attach_globals({}, ORG, OBJ)
        self.assertIn((ORG, "Bypass__c"), globals_hydrator._setup_field_types_cache)


class SetupBypassUnsetRegressionTests(unittest.TestCase):
    """Regression for the confirmed false negative: a bypass-wrapped rule whose
    $Setup Checkbox is simply UNSET (no row at any tier). Pre-fix, the unset
    field resolved to None, NOT(None)=None poisoned the AND, and the rule
    silently never fired. Post-fix, the unset boolean resolves to False, so the
    rule correctly fires."""

    RULE = "AND(NOT($Setup.Bypass__c.Bypass_Validation__c), SBQQ__Primary__c == TRUE)"

    def setUp(self):
        _seed_index("Setup.Bypass__c.Bypass_Validation__c")
        _reset_hydrator_caches()

    def _eval(self, describe_resp):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {"SBQQ__Primary__c": True}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[_userinfo(), _soql_records(), describe_resp]):
            attach_globals(rec, ORG, OBJ)
        return evaluate(parse_formula(self.RULE), rec, is_new=False)

    def test_unset_bypass_checkbox_now_fires(self):
        result = self._eval(_describe(("Bypass_Validation__c", "boolean")))
        self.assertTrue(bool(result))

    def test_without_types_the_old_null_poisoning_still_occurs(self):
        # Contrast: when the Describe is unavailable, we can't tell the field is
        # a Checkbox, so it stays None and the rule null-poisons (does not fire).
        # This is the pre-fix behavior, retained as the silent-degrade fallback.
        result = self._eval(_mock_resp(500, {"error": "boom"}))
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
