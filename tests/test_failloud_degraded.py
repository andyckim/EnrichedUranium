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

    def _headers(self, org_id):
        return {"Authorization": "Bearer " + mint_session_token("005TEST", org_id)}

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


if __name__ == "__main__":
    unittest.main()
