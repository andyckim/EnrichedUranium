"""Fail-loud safety net for the cache-namespace-mismatch false negative.

Root cause (confirmed): the cache is namespaced by org_id. When a request's org
namespace is empty (a cold org that can't sync, seed data orphaned under the
_global namespace, or a Redis-outage worker degraded to an empty in-memory
cache), the rule set and label map both come back empty and the pipeline used to
silently return "no validation errors" — a false negative.

This PR makes that impossible:
  1. The auth gate rejects a verified token whose `org` claim is None (401
     no_org) — a real Salesforce login always carries an organization_id, so a
     null-org token is the source of the _global mismatch.
  2. Request-time evaluation requires a truthy org (defense-in-depth) and never
     falls through to a silent _global read.
  3. An empty / unevaluatable load returns evaluation_status="degraded" with a
     machine-readable reason and records the internal false-negative diagnostic,
     instead of an empty "all clear".

These tests pin the contract end-to-end (the empty namespace is modeled directly
at the cache layer, as the confirmed proof repro did).
"""

import copy
import unittest
from unittest.mock import patch

from quopilot.rules import validation
from quopilot.rules.validation import process_health_payload, process_payload
from quopilot.salesforce.session_token import mint_session_token
from quopilot.server import create_app
from quopilot.storage import cache

# Rule that fires when Discount > 50. Values arrive from the page payload by
# LABEL ("Discount") and are mirrored onto the API name via the cached label map.
_RULE = {
    "name": "Max_Discount",
    "formula": "SBQQ__Discount__c > 50",
    "error_message": "Discount cannot exceed 50%.",
}
_LABEL_MAP = {"Discount": "SBQQ__Discount__c"}
# 'double' (not 'percent'): a percent type scales "60" -> 0.6, which wouldn't
# clear the > 50 threshold. The type is irrelevant to the degraded contract.
_FIELD_TYPES = {"SBQQ__Discount__c": "double"}


def _payload(discount="60"):
    return {
        "objectType": "SBQQ__Quote__c",
        "recordId": "a0R000000000001AAA",
        "errorMessages": ["Discount cannot exceed 50%."],
        "allFields": [{"label": "Discount", "value": discount}],
    }


class NoOrgTokenRejectedTests(unittest.TestCase):
    """Change 1: a verified token with org == None is rejected 401 no_org at the
    gate, on both a product endpoint and a sync endpoint, and never reaches a
    namespaced cache read (the handler body is never called)."""

    def setUp(self):
        self.client = create_app().test_client()
        self.explain = patch("quopilot.server.explain.process_payload").start()
        self.sync = patch("quopilot.server.sync.sync_validation_rules").start()
        # Neutralize the subscription gate so a 200 reflects auth success, not
        # subscription/Mongo state.
        patch("quopilot.server.explain._check_subscription", return_value=None).start()
        self.addCleanup(patch.stopall)

    def _headers(self, org_id, sf_user_id="005TEST"):
        return {"Authorization": "Bearer " + mint_session_token(sf_user_id, org_id)}

    def test_explain_no_org_token_is_401_no_org(self):
        r = self.client.post("/api/explain", json=_payload(), headers=self._headers(None))
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.get_json(), {"error": "no_org"})
        self.explain.assert_not_called()  # never reached a cache read

    def test_sync_no_org_token_is_401_no_org(self):
        r = self.client.post("/api/sync-validation-rules", headers=self._headers(None))
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.get_json(), {"error": "no_org"})
        self.sync.assert_not_called()

    def test_real_org_token_passes_the_gate(self):
        # The gate only rejects a null org — a real org still reaches the handler.
        self.explain.return_value = {"evaluation_status": "ok", "errors": []}
        r = self.client.post("/api/explain", json=_payload(), headers=self._headers("00DREAL"))
        self.assertEqual(r.status_code, 200)
        self.explain.assert_called_once()

    def test_null_sub_claim_is_401_no_user(self):
        # Same argument one level down: $User/$Profile resolve the requesting rep
        # off `sub`, and globals_hydrator reads a falsy sf_user_id as "off the
        # request path" and falls back to the org's CREDENTIAL HOLDER — someone
        # else's identity, served under evaluation_status "ok". Driven through a
        # stubbed verifier because the JWT layer already refuses to decode a
        # null-`sub` token (see below); this pins the gate's own contract.
        with patch("quopilot.server.verify_session_token",
                   return_value={"sf_user_id": None, "org_id": "00DREAL"}):
            r = self.client.post("/api/explain", json=_payload(),
                                 headers={"Authorization": "Bearer stub"})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.get_json(), {"error": "no_user"})
        self.explain.assert_not_called()

    def test_null_sub_claim_is_401_no_user_on_sync_too(self):
        with patch("quopilot.server.verify_session_token",
                   return_value={"sf_user_id": None, "org_id": "00DREAL"}):
            r = self.client.post("/api/sync-validation-rules",
                                 headers={"Authorization": "Bearer stub"})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.get_json(), {"error": "no_user"})
        self.sync.assert_not_called()

    def test_a_minted_null_sub_token_does_not_even_verify(self):
        # The outer layer of the same defense: `sub` must be a string, so the
        # codec rejects it before the gate ever sees the claims.
        r = self.client.post("/api/explain", json=_payload(),
                             headers=self._headers("00DREAL", sf_user_id=None))
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.get_json(), {"error": "unauthenticated"})
        self.explain.assert_not_called()


class DegradedOnEmptyNamespaceTests(unittest.TestCase):
    """Change 3 (the core): an empty org namespace — no rules, no label map, and
    a lazy sync that cannot repopulate it — must return a degraded marker and
    record a false-negative diagnostic, never a silent errors: []."""

    def setUp(self):
        # A unique org id per test keeps the process-global memory cache empty
        # for this namespace regardless of test ordering.
        self.org = "00Dempty_explain"
        # The lazy sync that _get_cached_rules / _get_cached_label_map trigger on
        # a miss models the production "org B cannot repopulate" state: it runs
        # but leaves the namespace empty (no SF network).
        patch.object(validation, "sync_validation_rules", return_value=0).start()
        patch.object(validation, "sync_field_metadata", return_value=0).start()
        self.record = patch.object(validation, "record_disagreement").start()
        self.addCleanup(patch.stopall)

    def test_explain_empty_namespace_is_degraded_and_records_fn(self):
        result = process_payload(_payload(), org_id=self.org, salesforce_user_id="005X")

        # No longer a silent clean pass.
        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "no_rules_synced")
        self.assertEqual(result["object_type"], "SBQQ__Quote__c")
        self.assertEqual(result["errors"], [])

        # The internal false-negative diagnostic fired.
        self.record.assert_called_once()
        self.assertEqual(self.record.call_args.kwargs["kind"], "false_negative")
        self.assertEqual(self.record.call_args.kwargs["org_id"], self.org)

    def test_health_empty_namespace_is_degraded_not_green(self):
        result = process_health_payload(_payload(), org_id=self.org, salesforce_user_id="005X")

        # Crucially NOT 'green' (all-clear) — that is the health-check twin of
        # the false negative.
        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "no_rules_synced")
        self.assertNotEqual(result.get("status"), "green")
        self.assertEqual(result["failing"], [])
        self.record.assert_called_once()
        self.assertEqual(self.record.call_args.kwargs["kind"], "false_negative")

    def test_rules_present_but_metadata_missing_is_unresolved_fields(self):
        # Rules loaded, but field metadata did not — formula fields can't be
        # mirrored, so we can't trust the evaluation.
        cache.store_validation_rules("SBQQ__Quote__c", [_RULE], org_id=self.org)
        result = process_payload(_payload(), org_id=self.org, salesforce_user_id="005X")
        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "unresolved_fields")
        self.assertEqual(result["errors"], [])


class NoOrgDefenseInDepthTests(unittest.TestCase):
    """Change 2: a falsy org_id passed directly to the entry points must produce
    the degraded result rather than fall through to a _global cache read. This is
    unreachable after change 1 but guarantees no code path can read _global."""

    def test_process_payload_no_org_is_degraded_and_touches_no_cache(self):
        with patch.object(validation.cache, "load_validation_rules") as load_rules, \
             patch.object(validation.cache, "load_field_metadata") as load_meta:
            result = process_payload(_payload(), org_id=None)
        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "no_org")
        self.assertEqual(result["errors"], [])
        load_rules.assert_not_called()
        load_meta.assert_not_called()

    def test_process_health_no_org_is_degraded(self):
        result = process_health_payload(_payload(), org_id=None)
        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "no_org")
        self.assertNotEqual(result.get("status"), "green")


class HappyPathUnchangedTests(unittest.TestCase):
    """A real org with synced rules is unchanged (evaluation_status ok + the
    correct errors), and an object that genuinely has zero rules on a warm
    namespace is ok — NOT degraded (no false alarm)."""

    def test_real_org_with_synced_rule_fires_and_is_ok(self):
        org = "00Dhappy_fires"
        cache.store_validation_rules("SBQQ__Quote__c", [_RULE], org_id=org)
        cache.store_field_metadata("SBQQ__Quote__c", _LABEL_MAP, org_id=org)
        cache.store_field_types("SBQQ__Quote__c", _FIELD_TYPES, org_id=org)

        result = process_payload(_payload(discount="60"), org_id=org, salesforce_user_id="005X")

        self.assertEqual(result["evaluation_status"], "ok")
        rules_hit = [e["rule"] for e in result["errors"]]
        self.assertIn("Max_Discount", rules_hit)

    def test_genuine_zero_rules_on_warm_namespace_is_ok_not_degraded(self):
        # Field metadata loaded (Describe succeeded => namespace demonstrably
        # reachable) but this object genuinely has no validation rules. That is a
        # true "all clear", not a could-not-evaluate.
        org = "00Dhappy_zero"
        cache.store_field_metadata("SBQQ__Quote__c", _LABEL_MAP, org_id=org)
        cache.store_field_types("SBQQ__Quote__c", _FIELD_TYPES, org_id=org)
        # No SF error messages (no toast to explain) so the genuine-clean result
        # is an empty error list, not the raw-message unmatched fallback.
        clean_payload = {
            "objectType": "SBQQ__Quote__c",
            "recordId": "a0R000000000001AAA",
            "allFields": [{"label": "Discount", "value": "10"}],
        }
        # No rules stored. Stub the lazy sync so the miss doesn't reach SF and the
        # rule set stays genuinely empty.
        with patch.object(validation, "sync_validation_rules", return_value=0):
            result = process_payload(clean_payload, org_id=org, salesforce_user_id="005X")

        self.assertEqual(result["evaluation_status"], "ok")
        self.assertEqual(result["errors"], [])


class ColdOrgSyncSucceedsSelfHealsTests(unittest.TestCase):
    """PR2 (durable): a cold org whose sync SUCCEEDS self-heals on the FIRST
    request. The synchronous, authoritative lazy sync populates the namespace and
    the rule fires — no prior warmup needed, no degraded marker, no FN diagnostic."""

    def setUp(self):
        self.org = "00Dcold_selfheal"
        self.record = patch.object(validation, "record_disagreement").start()
        self.addCleanup(patch.stopall)

    def _successful_syncs(self):
        """Model a successful SF sync: the lazy sync populates the org namespace."""
        def _sync_rules(object_type=None, org_id=None):
            cache.store_validation_rules(object_type, [_RULE], org_id=org_id)
            return 1

        def _sync_meta(object_type=None, org_id=None):
            cache.store_field_metadata(object_type, _LABEL_MAP, org_id=org_id)
            cache.store_field_types(object_type, _FIELD_TYPES, org_id=org_id)
            return 1

        return (patch.object(validation, "sync_validation_rules", side_effect=_sync_rules),
                patch.object(validation, "sync_field_metadata", side_effect=_sync_meta))

    def test_first_request_syncs_and_rule_fires(self):
        sr, sm = self._successful_syncs()
        with sr, sm:
            result = process_payload(_payload(discount="60"), org_id=self.org, salesforce_user_id="005X")

        self.assertEqual(result["evaluation_status"], "ok")
        self.assertIn("Max_Discount", [e["rule"] for e in result["errors"]])
        # A clean self-heal is NOT a disagreement.
        self.record.assert_not_called()


class ColdOrgSyncFailsIsDegradedTests(unittest.TestCase):
    """PR2 core: a cold org whose sync FAILS (missing creds / Describe error)
    returns evaluation_status='degraded' with reason 'sync_failed' and records
    the false-negative diagnostic — NOT a 500, NOT a silent errors: []."""

    def setUp(self):
        self.org = "00Dcold_syncfail"
        self.record = patch.object(validation, "record_disagreement").start()
        # Both facet syncs raise (the request-time lazy sync catches these and
        # reports could-not-sync instead of letting a 500 escape).
        patch.object(validation, "sync_validation_rules",
                     side_effect=RuntimeError("No stored credentials for org")).start()
        patch.object(validation, "sync_field_metadata",
                     side_effect=RuntimeError("Describe failed (401): session expired")).start()
        self.addCleanup(patch.stopall)

    def test_explain_sync_failure_is_degraded_sync_failed_and_records_fn(self):
        result = process_payload(_payload(), org_id=self.org, salesforce_user_id="005X")

        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "sync_failed")
        self.assertEqual(result["object_type"], "SBQQ__Quote__c")
        self.assertEqual(result["errors"], [])  # never a silent clean pass

        self.record.assert_called_once()
        self.assertEqual(self.record.call_args.kwargs["kind"], "false_negative")
        self.assertEqual(self.record.call_args.kwargs["org_id"], self.org)

    def test_health_sync_failure_is_degraded_not_green(self):
        result = process_health_payload(_payload(), org_id=self.org, salesforce_user_id="005X")

        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "sync_failed")
        self.assertNotEqual(result.get("status"), "green")
        self.assertEqual(result["failing"], [])
        self.record.assert_called_once()


class GenuineZeroRulesSuccessfulSyncTests(unittest.TestCase):
    """PR2 makes "synced, genuinely 0 rules" crisp: when the rule sync SUCCEEDS
    (SYNC_OK) but finds no rules and the metadata sync succeeds, the result is
    'ok' — NOT degraded. No false alarm on a real object that simply has 0 rules."""

    def test_zero_rules_with_successful_sync_is_ok(self):
        org = "00Dzero_synced"

        def _sync_meta(object_type=None, org_id=None):
            cache.store_field_metadata(object_type, _LABEL_MAP, org_id=org_id)
            cache.store_field_types(object_type, _FIELD_TYPES, org_id=org_id)
            return 1

        clean_payload = {
            "objectType": "SBQQ__Quote__c",
            "recordId": "a0R000000000001AAA",
            "allFields": [{"label": "Discount", "value": "10"}],
        }
        # Rule sync completes but finds 0 rules (stores nothing); metadata sync
        # succeeds. rules_sync == SYNC_OK + label map present => trustworthy empty.
        with patch.object(validation, "sync_validation_rules", return_value=0), \
             patch.object(validation, "sync_field_metadata", side_effect=_sync_meta):
            result = process_payload(clean_payload, org_id=org, salesforce_user_id="005X")

        self.assertEqual(result["evaluation_status"], "ok")
        self.assertEqual(result["errors"], [])


def _enrich(rule):
    """Attach the per-rule field indexes exactly as sync_validation_rules does,
    so store_validation_rules populates prior_field_index / formula_field_index /
    global_ref_index — the indexes _attach_persisted_state and attach_globals read."""
    ast = validation.parse_formula(rule["formula"])
    enriched = dict(rule)
    enriched["prior_fields"] = sorted(validation.extract_prior_value_fields(ast))
    enriched["formula_fields"] = sorted(validation.extract_fields(ast))
    enriched["global_refs"] = sorted(
        ".".join(p) for p in validation.extract_global_refs(ast)
    )
    return enriched


class ColdCacheOrderingHydratesTests(unittest.TestCase):
    """Gap 2: process_payload must load rules BEFORE building the evaluation
    context, so the cold-org lazy sync populates prior_field_index /
    formula_field_index / global_ref_index before _attach_persisted_state and
    attach_globals run. Reversing them (the pre-fix order) made every
    PRIORVALUE/ISCHANGED rule silently evaluate False on the FIRST cold request —
    a silent partial miss reporting evaluation_status: "ok". These tests fail on
    the reversed order and pass after the hoist; they pin the ordering directly.
    """

    # A value-based rule (fires without _prior) and a change-detection rule
    # (needs _prior, i.e. needs the field indexes populated before hydration).
    _VALUE_RULE = _enrich({
        "name": "Max_Discount",
        "formula": "SBQQ__Discount__c > 50",
        "error_message": "Discount cannot exceed 50%.",
    })
    _CHANGE_RULE = _enrich({
        "name": "Status_Locked",
        "formula": 'ISCHANGED(SBQQ__Status__c) && PRIORVALUE(SBQQ__Status__c) == "Approved"',
        "error_message": "Status cannot be changed once approved.",
    })
    _LABELS = {"Discount": "SBQQ__Discount__c", "Status": "SBQQ__Status__c"}
    _TYPES = {"SBQQ__Discount__c": "double", "SBQQ__Status__c": "picklist"}

    def setUp(self):
        # Unique per test so the process-global memory cache namespace starts
        # genuinely cold (a warm namespace would skip the lazy sync).
        self.org = "00Dcold_ordering_" + self._testMethodName
        # Prior state: Status was "Approved"; the page now shows "Draft", so
        # ISCHANGED is true and PRIORVALUE == "Approved".
        self.fetch = patch.object(
            validation, "_fetch_persisted_values",
            side_effect=lambda record_id, object_type, fields, org_id: {
                f: "Approved" for f in fields if f == "SBQQ__Status__c"
            },
        ).start()
        patch.object(validation, "record_disagreement").start()
        patch.object(validation, "evaluate_cascades", return_value=[]).start()
        self.addCleanup(patch.stopall)

    def _payload(self, **extra):
        p = {
            "objectType": "SBQQ__Quote__c",
            "recordId": "a0R000000000001AAA",
            "allFields": [
                {"label": "Discount", "value": "60"},
                {"label": "Status", "value": "Draft"},
            ],
        }
        p.update(extra)
        return p

    def _cold_sync(self, rules):
        """Model a cold org whose lazy sync SUCCEEDS: the first _get_cached_rules
        miss triggers sync_validation_rules, which populates the namespace."""
        def _sync_rules(object_type=None, org_id=None):
            cache.store_validation_rules(object_type, rules, org_id=org_id)
            return len(rules)

        def _sync_meta(object_type=None, org_id=None):
            cache.store_field_metadata(object_type, self._LABELS, org_id=org_id)
            cache.store_field_types(object_type, self._TYPES, org_id=org_id)
            return 1

        return (patch.object(validation, "sync_validation_rules", side_effect=_sync_rules),
                patch.object(validation, "sync_field_metadata", side_effect=_sync_meta))

    def test_first_cold_request_returns_both_value_and_change_rules(self):
        # THE regression pin: a value rule + a change rule on a cold namespace,
        # no SF error text (full-scan path). Pre-fix, the FIRST request drops the
        # change rule (no _prior) and returns only Max_Discount — a silent partial
        # miss under evaluation_status: "ok".
        sr, sm = self._cold_sync([self._VALUE_RULE, self._CHANGE_RULE])
        with sr, sm:
            result = process_payload(self._payload(), org_id=self.org, salesforce_user_id="005X")

        self.assertEqual(result["evaluation_status"], "ok")
        fired = {e["rule"] for e in result["errors"]}
        self.assertEqual(fired, {"Max_Discount", "Status_Locked"})

    def test_single_change_rule_cold_explain_identifies_the_rule(self):
        # A lone change rule with the SF error text supplied. Pre-fix the cold
        # request evaluates ISCHANGED to False and falls through to the unmatched
        # fallback (rule None, unmatched True); post-fix it identifies the rule.
        sr, sm = self._cold_sync([self._CHANGE_RULE])
        payload = self._payload(errorMessages=["Status cannot be changed once approved."])
        with sr, sm:
            result = process_payload(payload, org_id=self.org, salesforce_user_id="005X")

        self.assertEqual(result["evaluation_status"], "ok")
        self.assertEqual([e["rule"] for e in result["errors"]], ["Status_Locked"])
        self.assertFalse(any(e.get("unmatched") for e in result["errors"]))

    def test_prior_is_fetched_with_change_field_on_first_cold_request(self):
        # Pins the ordering directly: _fetch_persisted_values must be called with
        # the change rule's field on request #1, which only happens if the rule
        # (and thus prior_field_index) was loaded before hydration ran.
        sr, sm = self._cold_sync([self._VALUE_RULE, self._CHANGE_RULE])
        with sr, sm:
            process_payload(self._payload(), org_id=self.org, salesforce_user_id="005X")

        self.fetch.assert_called()
        fetched_fields = set()
        for call in self.fetch.call_args_list:
            # _fetch_persisted_values(record_id, object_type, fields, org_id)
            fetched_fields |= set(call.args[2])
        self.assertIn("SBQQ__Status__c", fetched_fields)

    def test_globals_hydration_sees_populated_index_on_cold_request(self):
        # The Gap 1 / Gap 2 seam: attach_globals must see a non-empty
        # global_ref_index on a cold request, which requires rules loaded first.
        # Spy on attach_globals and capture the index it would read; pre-fix the
        # index is still empty when attach_globals runs.
        global_rule = _enrich({
            "name": "Bypass_Gate",
            "formula": "NOT($Setup.Bypass__c.Bypass_Validation__c) && SBQQ__Discount__c > 50",
            "error_message": "Discount cannot exceed 50%.",
        })
        seen = {}

        def _spy_attach(record, org_id, object_type, sf_user_id=None):
            seen["index"] = cache.load_global_ref_index(object_type, org_id=org_id)
            # attach_globals returns a hydration status the pipeline reads (a
            # bare mock would look like a failed family and degrade the result).
            return {"unsupported": [], "failed_families": []}

        sr, sm = self._cold_sync([global_rule])
        with sr, sm, patch.object(validation, "attach_globals", side_effect=_spy_attach):
            result = process_payload(self._payload(), org_id=self.org, salesforce_user_id="005X")

        self.assertTrue(seen.get("index"))
        self.assertIn("Setup.Bypass__c.Bypass_Validation__c", seen["index"])
        # $Setup is a supported family that hydrated cleanly — a rule using it is
        # evaluated normally, not skipped as an unresolvable $-global.
        self.assertEqual(result["evaluation_status"], "ok")

    def test_warm_path_unchanged_single_sync_identical_bodies(self):
        # No behavior change on a warm cache: two consecutive requests produce
        # identical bodies and sync_validation_rules runs exactly once total.
        sr, sm = self._cold_sync([self._VALUE_RULE, self._CHANGE_RULE])
        with sr as sync_mock, sm:
            first = process_payload(self._payload(), org_id=self.org, salesforce_user_id="005X")
            baseline = copy.deepcopy(first)
            second = process_payload(self._payload(), org_id=self.org, salesforce_user_id="005X")
            sync_calls = sync_mock.call_count

        self.assertEqual(second, baseline)
        self.assertEqual(sync_calls, 1)


if __name__ == "__main__":
    unittest.main()
