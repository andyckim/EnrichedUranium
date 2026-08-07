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
    one test doesn't leak a fetched UserInfo (or a 60s failure backoff) into
    the next."""
    from quopilot.rules import globals_hydrator
    globals_hydrator._user_globals_cache.clear()
    globals_hydrator._org_default_cache.clear()
    globals_hydrator._profile_cache.clear()
    globals_hydrator._setup_values_cache.clear()
    globals_hydrator._setup_field_types_cache.clear()
    globals_hydrator._negative_cache.clear()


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

        cached = globals_hydrator._user_globals_cache[(ORG, None)]["data"]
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
            globals_hydrator._user_globals_cache[(ORG, None)]["data"]["ProfileId"],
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
            status = globals_hydrator.attach_globals({}, ORG, OBJ)

        # The failure is reported, and — the part that matters — it is NOT
        # cached: pinning ProfileId=None for the ~2h token cycle would make every
        # later request cache-hit and report ok, silently dropping $Setup's
        # profile tier. See CredentialHolderFailureIsNotCachedTests.
        self.assertIn("User", status["failed_families"])
        self.assertNotIn((ORG, None), globals_hydrator._user_globals_cache)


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
        self.assertEqual(globals_hydrator._user_globals_cache[(ORG, None)]["data"]["Email"],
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


class ProfileIdCostsNoQueryTests(unittest.TestCase):
    """$Profile.Id IS the ProfileId $User already resolved, so an org whose rules
    reference only $Profile.Id must make ZERO Profile round-trips.

    The sharp case is the failure one: querying Profile for a value already in
    hand lets an org that can't read the Profile object degrade with
    `globals_unavailable` AND serve None for the Id — a pointless fetch turning
    into a wrong answer plus a wrong reason code."""

    REP = "005000000000RRR"
    REP_PROFILE = "00e00000000RRRR"

    def setUp(self):
        _seed_index("Profile.Id")
        _reset_hydrator_caches()

    def _hydrate(self, responses):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=responses) as rg:
            status = attach_globals(rec, ORG, OBJ, sf_user_id=self.REP)
        return rec["_globals"], status, rg

    @staticmethod
    def _user_row(profile_id):
        return _soql_records({"Id": ProfileIdCostsNoQueryTests.REP,
                              "ProfileId": profile_id, "UserType": "STANDARD"})

    def test_id_resolves_without_querying_profile(self):
        # Only the $User SELECT runs; a second response would mean a Profile query.
        globals_, status, rg = self._hydrate([self._user_row(self.REP_PROFILE)])

        self.assertEqual(globals_["Profile"], {"Id": self.REP_PROFILE})
        self.assertEqual(status, {"unsupported": [], "failed_families": []})
        self.assertEqual(rg.call_count, 1)
        self.assertIn("FROM User", rg.call_args_list[0].kwargs["params"]["q"])

    def test_an_unreadable_profile_object_does_not_degrade_an_id_only_org(self):
        # side_effect exhausts after the User row: any Profile query raises
        # StopIteration, which attach_globals would report as a failed family.
        globals_, status, _ = self._hydrate([self._user_row(self.REP_PROFILE)])

        self.assertEqual(status["failed_families"], [])
        self.assertEqual(globals_["Profile"]["Id"], self.REP_PROFILE)

    def test_name_still_costs_its_query_and_id_survives_that_failure(self):
        _seed_index("Profile.Id", "Profile.Name")
        globals_, status, rg = self._hydrate([
            self._user_row(self.REP_PROFILE),
            _mock_resp(500, {"error": "boom"}),
        ])

        self.assertEqual(rg.call_count, 2)
        self.assertEqual(status["failed_families"], ["Profile"])
        self.assertIsNone(globals_["Profile"]["Name"])
        # The Id we already had is still answered correctly.
        self.assertEqual(globals_["Profile"]["Id"], self.REP_PROFILE)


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


class RequestingRepIdentityTests(unittest.TestCase):
    """$User / $Profile resolve the REQUESTING REP, not the org's credential
    holder.

    `org_credentials` stores ONE refresh token per organization_id (last OAuth
    wins), so /services/oauth2/userinfo describes whoever most recently logged
    in. Reading its user_id / profile_id claims as "the running user" hands every
    rep in the org someone else's identity — and if that someone is an admin,
    `$Profile.Name != "System Administrator"` resolves False for EVERYONE and the
    rule fires for no one. That is a silent false negative, the exact direction
    this module exists to kill."""

    REP_A = "005000000000AAA"
    REP_B = "005000000000BBB"
    PROFILE_A = "00e00000000AAAA"
    PROFILE_B = "00e00000000BBBB"

    # The credential holder — deliberately none of the above.
    HOLDER_ID = "005000000000HHH"
    HOLDER_PROFILE = "00e00000000HHHH"

    def setUp(self):
        _reset_hydrator_caches()

    @staticmethod
    def _holder_userinfo():
        return _mock_resp(200, {
            "user_id": RequestingRepIdentityTests.HOLDER_ID,
            "profile_id": RequestingRepIdentityTests.HOLDER_PROFILE,
            "organization_id": ORG_DEFAULT_ID,
            "user_type": "STANDARD",
        })

    def _hydrate_rep(self, rep, profile_id, email, profile_name):
        """One rep's $User + $Profile hydration: one SOQL against User, one
        against Profile. No UserInfo call — nothing here is org-scoped."""
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[
                       _soql_records({"Id": rep, "ProfileId": profile_id,
                                      "UserType": "STANDARD", "Email": email}),
                       _soql_records({"Name": profile_name}),
                   ]) as rg:
            status = attach_globals(rec, ORG, OBJ, sf_user_id=rep)
        return rec["_globals"], status, rg

    def test_two_reps_in_one_org_resolve_different_identities(self):
        _seed_index("Profile.Name", "User.Email")
        a, status_a, _ = self._hydrate_rep(
            self.REP_A, self.PROFILE_A, "a@example.com", "System Administrator")
        b, status_b, _ = self._hydrate_rep(
            self.REP_B, self.PROFILE_B, "b@example.com", "Sales User")

        self.assertEqual(a["Profile"]["Name"], "System Administrator")
        self.assertEqual(b["Profile"]["Name"], "Sales User")
        self.assertEqual(a["User"]["Email"], "a@example.com")
        self.assertEqual(b["User"]["Email"], "b@example.com")
        self.assertEqual(status_a["failed_families"], [])
        self.assertEqual(status_b["failed_families"], [])

    def test_reps_do_not_share_a_user_cache_entry(self):
        # The cache key MUST carry sf_user_id. Keyed by org alone, rep B would
        # read rep A's identity straight out of the cache with no round-trip.
        _seed_index("Profile.Name", "User.Email")
        from quopilot.rules import globals_hydrator
        self._hydrate_rep(self.REP_A, self.PROFILE_A, "a@example.com", "Admin")
        self._hydrate_rep(self.REP_B, self.PROFILE_B, "b@example.com", "Sales")

        keys = set(globals_hydrator._user_globals_cache)
        self.assertEqual(keys, {(ORG, self.REP_A), (ORG, self.REP_B)})
        self.assertEqual(
            globals_hydrator._user_globals_cache[(ORG, self.REP_A)]["data"]["ProfileId"],
            self.PROFILE_A)
        self.assertEqual(
            globals_hydrator._user_globals_cache[(ORG, self.REP_B)]["data"]["ProfileId"],
            self.PROFILE_B)

    def test_user_soql_is_scoped_to_the_requesting_rep(self):
        _seed_index("Profile.Name", "User.Email")
        _, _, rg = self._hydrate_rep(
            self.REP_A, self.PROFILE_A, "a@example.com", "Admin")
        soql = rg.call_args_list[0].kwargs["params"]["q"]
        self.assertEqual(
            soql,
            f"SELECT Email, Id, ProfileId, UserType FROM User WHERE Id = '{self.REP_A}'")
        # One SELECT, not one for the identity fields and another for Email.
        self.assertEqual(rg.call_count, 2)   # + the $Profile query

    def test_admin_bypass_answers_for_the_rep_not_the_credential_holder(self):
        # The motivating case, end to end. The credential holder is irrelevant
        # here precisely because we never ask UserInfo who the user is.
        _seed_index("Profile.Name")
        from quopilot.rules.globals_hydrator import attach_globals
        ast = parse_formula(
            'AND($Profile.Name != "System Administrator", SBQQ__Discount__c > 50)')

        def _eval_for(rep, profile_id, profile_name):
            rec = {"SBQQ__Discount__c": 60}
            with patch("quopilot.rules.globals_hydrator.get_org_auth",
                       return_value=(ACCESS, INSTANCE)), \
                 patch("quopilot.rules.globals_hydrator.requests.get",
                       side_effect=[
                           _soql_records({"Id": rep, "ProfileId": profile_id,
                                          "UserType": "STANDARD"}),
                           _soql_records({"Name": profile_name}),
                       ]):
                attach_globals(rec, ORG, OBJ, sf_user_id=rep)
            return evaluate(ast, rec)

        self.assertIs(_eval_for(self.REP_A, self.PROFILE_A, "System Administrator"),
                      False)   # the admin rep is exempt
        self.assertIs(_eval_for(self.REP_B, self.PROFILE_B, "Sales User"),
                      True)    # the sales rep is not

    def test_setup_tiers_use_the_reps_ids_not_the_credential_holders(self):
        # $Setup's three-tier lookup keys on SetupOwnerId. Resolving it against
        # the credential holder's user/profile would read another person's
        # bypass row — the same divergence one level down.
        _seed_index("Setup.Bypass__c.Bypass_Validation__c", "User.ProfileId")
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[
                       _soql_records({"Id": self.REP_A, "ProfileId": self.PROFILE_A,
                                      "UserType": "STANDARD"}),
                       self._holder_userinfo(),   # org-scoped claim only
                       _soql_records({"SetupOwnerId": self.PROFILE_A,
                                      "Bypass_Validation__c": True}),
                       _describe(("Bypass_Validation__c", "boolean")),
                   ]) as rg:
            attach_globals(rec, ORG, OBJ, sf_user_id=self.REP_A)

        setup_soql = rg.call_args_list[2].kwargs["params"]["q"]
        self.assertIn(f"'{self.REP_A}'", setup_soql)
        self.assertIn(f"'{self.PROFILE_A}'", setup_soql)
        self.assertIn(f"'{ORG_DEFAULT_ID}'", setup_soql)
        self.assertNotIn(self.HOLDER_ID, setup_soql)
        self.assertNotIn(self.HOLDER_PROFILE, setup_soql)
        # The profile-tier row resolved, and $User.ProfileId is the rep's.
        self.assertIs(
            rec["_globals"]["Setup"]["Bypass__c"]["Bypass_Validation__c"], True)
        self.assertEqual(rec["_globals"]["User"]["ProfileId"], self.PROFILE_A)

    def test_org_default_id_is_fetched_once_per_org_across_reps(self):
        # OrganizationId is the ONE thing UserInfo is still trusted for. It is
        # org-scoped, so it is cached per org and amortized across every rep
        # rather than re-fetched per identity.
        _seed_index("Setup.Bypass__c.Bypass_Validation__c")
        from quopilot.rules import globals_hydrator

        def _run(rep, profile_id):
            with patch("quopilot.rules.globals_hydrator.get_org_auth",
                       return_value=(ACCESS, INSTANCE)), \
                 patch("quopilot.rules.globals_hydrator.requests.get",
                       side_effect=[
                           _soql_records({"Id": rep, "ProfileId": profile_id,
                                          "UserType": "STANDARD"}),
                           self._holder_userinfo(),
                           _soql_records(),
                           _describe(("Bypass_Validation__c", "boolean")),
                       ]) as rg:
                globals_hydrator.attach_globals({}, ORG, OBJ, sf_user_id=rep)
            return rg.call_count

        self.assertEqual(_run(self.REP_A, self.PROFILE_A), 4)
        # Rep B: its own User SOQL plus its own $Setup rows (those are keyed by
        # SetupOwnerId, so they cannot be shared — see SetupOwnerScopedCacheTests).
        # The org Id and the Describe ARE shared, so neither re-fetches.
        self.assertEqual(_run(self.REP_B, self.PROFILE_B), 2)
        self.assertEqual(globals_hydrator._org_default_cache[ORG]["id"], ORG_DEFAULT_ID)

    def test_missing_rep_id_falls_back_to_the_credential_holder_loudly(self):
        # tools/replay/verify_bypass.py calls attach_globals with no rep. That
        # must keep working (it is the only correct use of the credential
        # holder) and must announce itself.
        _seed_index("User.ProfileId")
        from quopilot.rules import globals_hydrator
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   return_value=self._holder_userinfo()), \
             self.assertLogs("quopilot.rules.globals_hydrator", level="WARNING") as logs:
            globals_hydrator.attach_globals(rec, ORG, OBJ)

        self.assertEqual(rec["_globals"]["User"]["ProfileId"], self.HOLDER_PROFILE)
        self.assertIn((ORG, None), globals_hydrator._user_globals_cache)
        self.assertTrue(any("CREDENTIAL HOLDER" in line for line in logs.output))

    def test_userinfo_200_without_a_user_id_is_reported_not_silently_null(self):
        # HTTP 200 with an empty body: every $User field is None, which the
        # evaluator cannot tell from a real null. Must not report ok.
        _seed_index("User.ProfileId")
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   return_value=_mock_resp(200, {"organization_id": ORG_DEFAULT_ID})):
            status = attach_globals(rec, ORG, OBJ)

        self.assertIsNone(rec["_globals"]["User"]["ProfileId"])
        self.assertEqual(status["failed_families"], ["User"])


class NegativeCacheTests(unittest.TestCase):
    """A permanently-broken $-ref (a field with no FLS, a field that doesn't
    exist on User in this org, a relationship-style path) fails identically
    forever. Re-issuing its timeout=15 SOQL on every request — twice, since
    cascades.py hydrates the sibling too — is tens of seconds of hot-path
    latency for an answer we already have. The 60s backoff suppresses the
    ROUND-TRIP only: ok stays False, so the response still degrades with
    `globals_unavailable`."""

    REP = "005000000000AAA"

    def setUp(self):
        _reset_hydrator_caches()

    def test_failed_user_field_fetch_is_not_reissued_within_the_window(self):
        _seed_index("User.Email")
        from quopilot.rules.globals_hydrator import attach_globals
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   return_value=_mock_resp(500, {"error": "no FLS"})) as rg:
            first = attach_globals({}, ORG, OBJ, sf_user_id=self.REP)
            second = attach_globals({}, ORG, OBJ, sf_user_id=self.REP)

        self.assertEqual(rg.call_count, 1)
        # The suppressed round-trip must NOT suppress the fail-loud signal.
        self.assertEqual(first["failed_families"], ["User"])
        self.assertEqual(second["failed_families"], ["User"])

    def test_backoff_expires_so_a_transient_failure_self_heals(self):
        _seed_index("User.Email")
        from quopilot.rules import globals_hydrator
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   return_value=_mock_resp(500, {"error": "blip"})):
            globals_hydrator.attach_globals({}, ORG, OBJ, sf_user_id=self.REP)

        # Age every negative entry past the window rather than sleeping.
        for k in list(globals_hydrator._negative_cache):
            globals_hydrator._negative_cache[k] -= globals_hydrator._NEGATIVE_TTL + 1

        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   return_value=_soql_records({
                       "Id": self.REP, "ProfileId": PROFILE_ID,
                       "UserType": "STANDARD", "Email": "rep@example.com"})):
            status = globals_hydrator.attach_globals(rec, ORG, OBJ, sf_user_id=self.REP)

        self.assertEqual(rec["_globals"]["User"]["Email"], "rep@example.com")
        self.assertEqual(status["failed_families"], [])

    def test_failed_profile_query_is_not_reissued_within_the_window(self):
        _seed_index("Profile.Name")
        from quopilot.rules.globals_hydrator import attach_globals
        user_row = {"Id": self.REP, "ProfileId": PROFILE_ID, "UserType": "STANDARD"}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[
                       _soql_records(user_row), _mock_resp(500, {"error": "boom"}),
                       _soql_records(user_row),   # 2nd request: User is cached,
                                                  # so this must go unused
                   ]) as rg:
            first = attach_globals({}, ORG, OBJ, sf_user_id=self.REP)
            second = attach_globals({}, ORG, OBJ, sf_user_id=self.REP)

        self.assertEqual(rg.call_count, 2)   # User SOQL + ONE failed Profile query
        self.assertEqual(first["failed_families"], ["Profile"])
        self.assertEqual(second["failed_families"], ["Profile"])


class SetupFieldSetCacheTests(unittest.TestCase):
    """FIELD dimension of the $Setup row cache. Its rows only carry the fields
    the fetch asked for. Hydration is driven by the per-OBJECT-TYPE
    global_ref_index, so SBQQ__Quote__c and SBQQ__QuoteLine__c can reference
    different fields of the same Bypass__c setting inside the 300s TTL. Serving
    the cached rows anyway reads as "no row at any tier": a silent None, or a
    wrong False for a boolean whose row actually exists — under
    evaluation_status "ok", because the fetch itself succeeded.

    The OWNER dimension is the other half; see SetupOwnerScopedCacheTests."""

    OTHER_OBJ = "SBQQ__QuoteLine__c"
    REP = "005000000000AAA"

    def setUp(self):
        _reset_hydrator_caches()

    @staticmethod
    def _seed_for(object_type, *dotted_paths):
        cache.store_validation_rules(object_type, [{
            "name": "Seed", "formula": "", "error_message": "msg",
            "prior_fields": [], "formula_fields": [],
            "global_refs": list(dotted_paths),
        }], org_id=ORG)

    def _hydrate(self, object_type, responses):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=responses) as rg:
            status = attach_globals(rec, ORG, object_type, sf_user_id=self.REP)
        return rec.get("_globals", {}).get("Setup", {}).get("Bypass__c", {}), status, rg

    def test_a_second_object_types_field_misses_the_cache(self):
        self._seed_for(OBJ, "Setup.Bypass__c.Bypass_Validation__c")
        self._seed_for(self.OTHER_OBJ, "Setup.Bypass__c.Bypass_Pricing__c")
        user_row = {"Id": self.REP, "ProfileId": PROFILE_ID, "UserType": "STANDARD"}
        userinfo = _mock_resp(200, {"organization_id": ORG_DEFAULT_ID})

        first, _, _ = self._hydrate(OBJ, [
            _soql_records(user_row), userinfo,
            _soql_records({"SetupOwnerId": self.REP, "Bypass_Validation__c": True}),
            _describe(("Bypass_Validation__c", "boolean"),
                      ("Bypass_Pricing__c", "boolean")),
        ])
        self.assertIs(first["Bypass_Validation__c"], True)

        # Everything but the $Setup rows is warm; the rows entry is a MISS
        # because it never carried Bypass_Pricing__c.
        second, status, rg = self._hydrate(self.OTHER_OBJ, [
            _soql_records({"SetupOwnerId": self.REP,
                           "Bypass_Validation__c": True,
                           "Bypass_Pricing__c": True}),
        ])
        self.assertEqual(rg.call_count, 1)
        self.assertIs(second["Bypass_Pricing__c"], True)
        self.assertEqual(status["failed_families"], [])

    def test_the_refetch_asks_for_the_union_so_the_entry_converges(self):
        self._seed_for(OBJ, "Setup.Bypass__c.Bypass_Validation__c")
        self._seed_for(self.OTHER_OBJ, "Setup.Bypass__c.Bypass_Pricing__c")
        user_row = {"Id": self.REP, "ProfileId": PROFILE_ID, "UserType": "STANDARD"}

        self._hydrate(OBJ, [
            _soql_records(user_row),
            _mock_resp(200, {"organization_id": ORG_DEFAULT_ID}),
            _soql_records(), _describe(("Bypass_Validation__c", "boolean")),
        ])
        _, _, rg = self._hydrate(self.OTHER_OBJ, [_soql_records()])

        soql = rg.call_args_list[0].kwargs["params"]["q"]
        self.assertIn("Bypass_Pricing__c", soql)
        self.assertIn("Bypass_Validation__c", soql)

        # Converged: the first object type is now served entirely from cache.
        from quopilot.rules import globals_hydrator
        entry = globals_hydrator._setup_values_cache[
            (ORG, "Bypass__c", (self.REP, PROFILE_ID, ORG_DEFAULT_ID))]
        self.assertEqual(entry["fields"],
                         {"Bypass_Validation__c", "Bypass_Pricing__c"})
        _, _, rg2 = self._hydrate(OBJ, [])
        self.assertEqual(rg2.call_count, 0)

    def test_a_cached_row_missing_the_field_is_never_served_as_false(self):
        # The dangerous shape: a boolean whose row EXISTS but wasn't projected.
        # Reading the stale entry would resolve it to None, then default it to
        # False, and a NOT()-wrapped bypass gate would fire for an admin who
        # really is bypassed.
        self._seed_for(OBJ, "Setup.Bypass__c.Bypass_Validation__c")
        self._seed_for(self.OTHER_OBJ, "Setup.Bypass__c.Bypass_Pricing__c")
        user_row = {"Id": self.REP, "ProfileId": PROFILE_ID, "UserType": "STANDARD"}

        self._hydrate(OBJ, [
            _soql_records(user_row),
            _mock_resp(200, {"organization_id": ORG_DEFAULT_ID}),
            _soql_records({"SetupOwnerId": self.REP, "Bypass_Validation__c": False}),
            _describe(("Bypass_Validation__c", "boolean"),
                      ("Bypass_Pricing__c", "boolean")),
        ])
        second, _, _ = self._hydrate(self.OTHER_OBJ, [
            _soql_records({"SetupOwnerId": self.REP,
                           "Bypass_Validation__c": False,
                           "Bypass_Pricing__c": True}),
        ])
        self.assertIs(second["Bypass_Pricing__c"], True)


class SetupOwnerScopedCacheTests(unittest.TestCase):
    """OWNER dimension of the $Setup row cache — a regression the identity fix
    itself introduced.

    $Setup resolves three tiers by SetupOwnerId, and once $User resolves the
    REQUESTING REP those ids differ per rep. An org-scoped key serves rep A's
    rows to rep B: `_resolve_tier` looks up B's own ids, finds nothing, and falls
    through to the org default. Both directions are silent under
    evaluation_status "ok", because the fetch succeeded — hence both are pinned
    here. (Before the identity fix the ids were the credential holder's and thus
    constant per org, which is exactly what made the org-scoped key sound.)"""

    REP_A = "005000000000AAA"
    REP_B = "005000000000BBB"
    PROFILE_A = "00e00000000AAAA"
    PROFILE_B = "00e00000000BBBB"

    RULE = "AND(NOT($Setup.Bypass__c.Bypass_Validation__c), SBQQ__Discount__c > 50)"

    def setUp(self):
        _seed_index("Setup.Bypass__c.Bypass_Validation__c")
        _reset_hydrator_caches()

    def _hydrate(self, rep, profile_id, responses):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {"SBQQ__Discount__c": 60}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[
                       _soql_records({"Id": rep, "ProfileId": profile_id,
                                      "UserType": "STANDARD"}),
                   ] + responses) as rg:
            status = attach_globals(rec, ORG, OBJ, sf_user_id=rep)
        return rec, status, rg

    def _warm_rep_a(self, *setup_rows):
        """Rep A goes first and populates every shared cache (org Id, Describe)
        plus its OWN $Setup rows."""
        return self._hydrate(self.REP_A, self.PROFILE_A, [
            _mock_resp(200, {"organization_id": ORG_DEFAULT_ID}),
            _soql_records(*setup_rows),
            _describe(("Bypass_Validation__c", "boolean")),
        ])

    def test_rep_b_is_not_served_rep_as_rows(self):
        # False-positive direction: A has no bypass row, B has a user-level one.
        # Reading A's cached rows would drop B's bypass and fire the rule on a
        # rep Salesforce exempts.
        self._warm_rep_a({"SetupOwnerId": ORG_DEFAULT_ID, "Bypass_Validation__c": False})

        rec, status, rg = self._hydrate(self.REP_B, self.PROFILE_B, [
            _soql_records({"SetupOwnerId": self.REP_B, "Bypass_Validation__c": True},
                          {"SetupOwnerId": ORG_DEFAULT_ID, "Bypass_Validation__c": False}),
        ])

        # B's own SOQL ran (org Id + Describe were cache hits, the rows were not).
        self.assertEqual(rg.call_count, 2)
        self.assertIn(f"'{self.REP_B}'", rg.call_args_list[1].kwargs["params"]["q"])
        self.assertIs(
            rec["_globals"]["Setup"]["Bypass__c"]["Bypass_Validation__c"], True)
        self.assertEqual(status["failed_families"], [])
        # The point of the bypass: the rule must NOT fire for B.
        self.assertIs(evaluate(parse_formula(self.RULE), rec, is_new=False), False)

    def test_rep_b_own_row_overrides_a_cached_org_default(self):
        # False-negative mirror: org default true (cached from A), B's own row
        # false. Reading A's rows would bypass a rep Salesforce does NOT exempt.
        self._warm_rep_a({"SetupOwnerId": ORG_DEFAULT_ID, "Bypass_Validation__c": True})

        rec, _, _ = self._hydrate(self.REP_B, self.PROFILE_B, [
            _soql_records({"SetupOwnerId": self.REP_B, "Bypass_Validation__c": False},
                          {"SetupOwnerId": ORG_DEFAULT_ID, "Bypass_Validation__c": True}),
        ])

        self.assertIs(
            rec["_globals"]["Setup"]["Bypass__c"]["Bypass_Validation__c"], False)
        self.assertIs(evaluate(parse_formula(self.RULE), rec, is_new=False), True)

    def test_the_same_rep_still_hits_the_cache(self):
        # The scoping must not defeat caching: a second request from the SAME rep
        # re-uses the rows and issues no $Setup query at all.
        self._warm_rep_a({"SetupOwnerId": ORG_DEFAULT_ID, "Bypass_Validation__c": False})
        _, _, rg = self._hydrate(self.REP_A, self.PROFILE_A, [])
        self.assertEqual(rg.call_count, 0)   # $User is cached too

    def test_the_cache_key_carries_the_owner_ids(self):
        self._warm_rep_a({"SetupOwnerId": ORG_DEFAULT_ID, "Bypass_Validation__c": False})
        from quopilot.rules import globals_hydrator
        self.assertIn(
            (ORG, "Bypass__c", (self.REP_A, self.PROFILE_A, ORG_DEFAULT_ID)),
            globals_hydrator._setup_values_cache)

    def test_one_reps_failure_does_not_suppress_another_reps_fetch(self):
        # The negative-cache key is owner-scoped for the same reason. A's $Setup
        # query 500s; B must still get its own round-trip rather than inherit
        # A's 60s backoff.
        self._hydrate(self.REP_A, self.PROFILE_A, [
            _mock_resp(200, {"organization_id": ORG_DEFAULT_ID}),
            _mock_resp(500, {"error": "boom"}),
        ])

        rec, status, rg = self._hydrate(self.REP_B, self.PROFILE_B, [
            _soql_records({"SetupOwnerId": self.REP_B, "Bypass_Validation__c": True}),
            _describe(("Bypass_Validation__c", "boolean")),
        ])

        self.assertEqual(rg.call_count, 3)   # $User + $Setup rows + Describe
        self.assertIs(
            rec["_globals"]["Setup"]["Bypass__c"]["Bypass_Validation__c"], True)
        self.assertEqual(status["failed_families"], [])


class OrganizationIdIsNotAUserFieldTests(unittest.TestCase):
    """$User.OrganizationId resolves from the per-org UserInfo cache, never from
    a SOQL against User — OrganizationId is not a column there, so asking for it
    400s the whole SELECT. `_hydrate_user` strips it from its own query; the
    _extend_user_fields call has to strip it too, or the request pays a doomed
    round-trip and degrades with a spurious `globals_unavailable` (self-correcting
    only after the value lands in the cached dict — easy to miss by hand)."""

    REP = "005000000000AAA"

    def setUp(self):
        _seed_index("User.OrganizationId")
        _reset_hydrator_caches()

    def test_resolves_without_querying_user_for_it(self):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[
                       _soql_records({"Id": self.REP, "ProfileId": PROFILE_ID,
                                      "UserType": "STANDARD"}),
                       _mock_resp(200, {"organization_id": ORG_DEFAULT_ID}),
                   ]) as rg:
            status = attach_globals(rec, ORG, OBJ, sf_user_id=self.REP)

        self.assertEqual(rec["_globals"]["User"]["OrganizationId"], ORG_DEFAULT_ID)
        self.assertEqual(status["failed_families"], [])
        # Exactly two calls: the rep's User SOQL and the org-Id UserInfo. No
        # third, doomed `SELECT OrganizationId FROM User`.
        self.assertEqual(rg.call_count, 2)
        queries = [c.kwargs.get("params", {}).get("q", "") for c in rg.call_args_list]
        self.assertFalse(any("OrganizationId" in q for q in queries))


class CredentialHolderFailureIsNotCachedTests(unittest.TestCase):
    """The credential-holder fallback must follow the same rule as the rep path:
    never cache a failed fetch for the full token cycle. Caching a failed
    ProfileId fallback pins ProfileId=None for ~1h55m, and every later call
    cache-hits and reports ok=True — so $Setup's profile tier silently drops out
    under an otherwise-clean status."""

    def setUp(self):
        _seed_index("Setup.Bypass__c.Bypass_Validation__c")
        _reset_hydrator_caches()

    @staticmethod
    def _userinfo_without_profile():
        return _mock_resp(200, {
            "user_id": USER_ID,
            "organization_id": ORG_DEFAULT_ID,
            "user_type": "STANDARD",
        })

    def test_failed_profileid_fallback_is_not_cached(self):
        from quopilot.rules import globals_hydrator
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[self._userinfo_without_profile(),
                                _mock_resp(500, {"error": "boom"}),
                                _soql_records(),
                                _describe(("Bypass_Validation__c", "boolean"))]):
            first = globals_hydrator.attach_globals({}, ORG, OBJ)

        self.assertEqual(first["failed_families"], ["User"])
        self.assertNotIn((ORG, None), globals_hydrator._user_globals_cache)

        # The next request must still report the failure rather than serve the
        # pinned ProfileId=None as a clean answer.
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[self._userinfo_without_profile(),
                                _soql_records(),
                                _describe(("Bypass_Validation__c", "boolean"))]):
            second = globals_hydrator.attach_globals({}, ORG, OBJ)

        self.assertEqual(second["failed_families"], ["User"])

    def test_a_successful_fallback_is_still_cached(self):
        from quopilot.rules import globals_hydrator
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[self._userinfo_without_profile(),
                                _soql_records({"ProfileId": PROFILE_ID}),
                                _soql_records(),
                                _describe(("Bypass_Validation__c", "boolean"))]):
            status = globals_hydrator.attach_globals({}, ORG, OBJ)

        self.assertEqual(status["failed_families"], [])
        self.assertEqual(
            globals_hydrator._user_globals_cache[(ORG, None)]["data"]["ProfileId"],
            PROFILE_ID)


class MalformedSetupPathIsReportedTests(unittest.TestCase):
    """A $Setup path that isn't 3 segments resolves to nothing, and
    unsupported_global_paths can't catch it ($Setup maps to None, so every arity
    reads as supported). Skipping it while reporting ok=True would answer with a
    silent null under evaluation_status "ok" — the failure mode this module
    exists to close — so the hydrator reports the family as failed."""

    REP = "005000000000MMM"

    def setUp(self):
        _seed_index("Setup.Bypass__c")   # missing the field segment
        _reset_hydrator_caches()

    def test_malformed_path_is_reported_not_silently_null(self):
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[
                       _soql_records({"Id": self.REP, "ProfileId": PROFILE_ID,
                                      "UserType": "STANDARD"}),
                       _userinfo(),
                   ]) as rg:
            status = attach_globals(rec, ORG, OBJ, sf_user_id=self.REP)

        self.assertEqual(status["failed_families"], ["Setup"])
        self.assertNotIn("Setup", rec.get("_globals", {}))
        # No custom-setting query is issued for a path we can't even parse.
        self.assertEqual(rg.call_count, 2)   # $User SELECT + UserInfo (org tier)

    def test_a_well_formed_path_alongside_it_still_resolves(self):
        # One malformed path must not cost the paths we CAN resolve.
        _seed_index("Setup.Bypass__c", "Setup.Bypass__c.Bypass_Validation__c")
        from quopilot.rules.globals_hydrator import attach_globals
        rec = {}
        with patch("quopilot.rules.globals_hydrator.get_org_auth",
                   return_value=(ACCESS, INSTANCE)), \
             patch("quopilot.rules.globals_hydrator.requests.get",
                   side_effect=[
                       _soql_records({"Id": self.REP, "ProfileId": PROFILE_ID,
                                      "UserType": "STANDARD"}),
                       _userinfo(),
                       _soql_records({"SetupOwnerId": ORG_DEFAULT_ID,
                                      "Bypass_Validation__c": True}),
                       _describe(("Bypass_Validation__c", "boolean")),
                   ]):
            status = attach_globals(rec, ORG, OBJ, sf_user_id=self.REP)

        self.assertEqual(
            rec["_globals"]["Setup"]["Bypass__c"]["Bypass_Validation__c"], True)
        self.assertEqual(status["failed_families"], ["Setup"])


if __name__ == "__main__":
    unittest.main()
