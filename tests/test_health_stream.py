"""Opt-in NDJSON streaming for POST /api/quote-health.

Pins the frozen wire contract the DepletedUranium extension implements against:

  - Opt-in is per-request via `Accept: application/x-ndjson`. Every other request
    gets today's single-JSON body byte-for-byte unchanged (backward-compat pin).
  - The stream is newline-delimited JSON: a `syncing` phase ONLY when a real
    Salesforce sync will run (cold/stale cache), then an `evaluating` phase, then
    EXACTLY ONE final `result` event carrying today's health payload.
  - Fail-loud invariant: every request ends with exactly one `result`; a
    could-not-evaluate outcome is a `result` with evaluation_status="degraded",
    never a silent all-clear, never a mid-stream 500.

Streaming and non-streaming share the SAME eval helpers, so the `result` event
(minus its `event` key) must equal `process_health_payload(...)` for the same
input — the renderer-compat pin below.
"""

import json
import unittest
from unittest.mock import patch

from quopilot.rules import validation
from quopilot.rules.validation import (
    _health_will_sync,
    process_health_payload,
    stream_health_payload,
)
from quopilot.salesforce.session_token import mint_session_token
from quopilot.server import create_app
from quopilot.storage import cache

# Rule that fires when Discount > 50 (mirrored from the page label "Discount"
# onto its API name via the cached label map).
_RULE = {
    "name": "Max_Discount",
    "formula": "SBQQ__Discount__c > 50",
    "error_message": "Discount cannot exceed 50%.",
}
_LABEL_MAP = {"Discount": "SBQQ__Discount__c"}
_FIELD_TYPES = {"SBQQ__Discount__c": "double"}


def _payload(discount="60"):
    return {
        "objectType": "SBQQ__Quote__c",
        "recordId": "a0R000000000001AAA",
        "allFields": [{"label": "Discount", "value": discount}],
    }


def _warm(org):
    """Populate an org namespace so no lazy sync is needed (a warm request)."""
    cache.store_validation_rules("SBQQ__Quote__c", [_RULE], org_id=org)
    cache.store_field_metadata("SBQQ__Quote__c", _LABEL_MAP, org_id=org)
    cache.store_field_types("SBQQ__Quote__c", _FIELD_TYPES, org_id=org)


def _events(gen):
    return list(gen)


def _phases(events):
    return [e.get("phase") for e in events if e.get("event") == "phase"]


def _seq(events):
    """Compact ('phase-name' | 'result') sequence for ordering assertions."""
    out = []
    for e in events:
        out.append(e["phase"] if e["event"] == "phase" else "result")
    return out


class WillSyncPredicateTests(unittest.TestCase):
    """`_health_will_sync` is a pure cache read: True on a cold/empty namespace,
    False once both facets (rules + field metadata) are stored."""

    def test_true_on_empty_namespace(self):
        self.assertTrue(_health_will_sync("SBQQ__Quote__c", "00Dwill_empty"))

    def test_false_when_both_facets_stored(self):
        org = "00Dwill_warm"
        _warm(org)
        self.assertFalse(_health_will_sync("SBQQ__Quote__c", org))

    def test_false_when_object_type_or_org_falsy(self):
        # Falsy object_type/org means nothing to sync — never claim a sync.
        self.assertFalse(_health_will_sync(None, "00Dwill_warm"))
        self.assertFalse(_health_will_sync("SBQQ__Quote__c", None))


class WarmStreamTests(unittest.TestCase):
    """Warm request: no real sync, so NO `syncing` phase — [evaluating, result]."""

    def test_warm_sequence_is_evaluating_then_result_ok(self):
        org = "00Dstream_warm"
        _warm(org)
        events = _events(stream_health_payload(_payload(discount="60"),
                                               org_id=org, salesforce_user_id="005X"))

        self.assertEqual(_seq(events), ["evaluating", "result"])
        result = events[-1]
        self.assertEqual(result["event"], "result")
        self.assertEqual(result["evaluation_status"], "ok")
        # The Discount>50 rule is firing.
        self.assertIn("Max_Discount", [f.get("rule") for f in result["failing"]])
        self.assertEqual(result["status"], "red")

    def test_result_event_equals_process_health_payload(self):
        # Renderer-compat pin: the `result` event minus its `event` key is exactly
        # what the non-streaming endpoint returns for the same warm input.
        org = "00Dstream_equals"
        _warm(org)
        non_stream = process_health_payload(_payload(discount="60"),
                                            org_id=org, salesforce_user_id="005X")
        events = _events(stream_health_payload(_payload(discount="60"),
                                               org_id=org, salesforce_user_id="005X"))
        streamed = dict(events[-1])
        self.assertEqual(streamed.pop("event"), "result")
        self.assertEqual(streamed, non_stream)


class ColdSyncOkStreamTests(unittest.TestCase):
    """Cold namespace whose lazy sync SUCCEEDS: [syncing, evaluating, result],
    the sync runs exactly once, and the rule fires."""

    def setUp(self):
        self.org = "00Dstream_cold_ok"
        self.record = patch.object(validation, "record_disagreement").start()
        self.addCleanup(patch.stopall)

    def _successful_syncs(self):
        def _sync_rules(object_type=None, org_id=None):
            cache.store_validation_rules(object_type, [_RULE], org_id=org_id)
            return 1

        def _sync_meta(object_type=None, org_id=None):
            cache.store_field_metadata(object_type, _LABEL_MAP, org_id=org_id)
            cache.store_field_types(object_type, _FIELD_TYPES, org_id=org_id)
            return 1

        return (patch.object(validation, "sync_validation_rules", side_effect=_sync_rules),
                patch.object(validation, "sync_field_metadata", side_effect=_sync_meta))

    def test_cold_ok_sequence_and_rule_fires(self):
        sr, sm = self._successful_syncs()
        with sr as m_rules, sm:
            events = _events(stream_health_payload(_payload(discount="60"),
                                                   org_id=self.org, salesforce_user_id="005X"))
            # The sync ran exactly once (only inside _load_health_context; the
            # will-sync predicate is a pure cache read, not a second sync).
            self.assertEqual(m_rules.call_count, 1)

        self.assertEqual(_seq(events), ["syncing", "evaluating", "result"])
        result = events[-1]
        self.assertEqual(result["evaluation_status"], "ok")
        self.assertIn("Max_Discount", [f.get("rule") for f in result["failing"]])
        self.record.assert_not_called()


class ColdSyncFailStreamTests(unittest.TestCase):
    """Cold namespace whose lazy sync FAILS: [syncing, result] — degraded
    `sync_failed`, NO `evaluating` phase, and the FN diagnostic fires."""

    def setUp(self):
        self.org = "00Dstream_cold_fail"
        self.record = patch.object(validation, "record_disagreement").start()
        patch.object(validation, "sync_validation_rules",
                     side_effect=RuntimeError("No stored credentials for org")).start()
        patch.object(validation, "sync_field_metadata",
                     side_effect=RuntimeError("Describe failed (401)")).start()
        self.addCleanup(patch.stopall)

    def test_cold_fail_sequence_is_syncing_then_degraded_result(self):
        events = _events(stream_health_payload(_payload(),
                                               org_id=self.org, salesforce_user_id="005X"))

        self.assertEqual(_seq(events), ["syncing", "result"])
        self.assertNotIn("evaluating", _phases(events))
        result = events[-1]
        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "sync_failed")
        self.assertEqual(result["object_type"], "SBQQ__Quote__c")
        self.assertNotEqual(result.get("status"), "green")
        self.assertEqual(result["failing"], [])
        self.record.assert_called_once()
        self.assertEqual(self.record.call_args.kwargs["kind"], "false_negative")


class EmptyNamespaceStreamTests(unittest.TestCase):
    """Cold namespace whose sync completes but leaves it empty: [syncing, result]
    — degraded `no_rules_synced`, NO `evaluating` phase."""

    def setUp(self):
        self.org = "00Dstream_empty"
        patch.object(validation, "sync_validation_rules", return_value=0).start()
        patch.object(validation, "sync_field_metadata", return_value=0).start()
        self.record = patch.object(validation, "record_disagreement").start()
        self.addCleanup(patch.stopall)

    def test_empty_namespace_is_degraded_no_rules_no_evaluating(self):
        events = _events(stream_health_payload(_payload(),
                                               org_id=self.org, salesforce_user_id="005X"))

        self.assertEqual(_seq(events), ["syncing", "result"])
        self.assertNotIn("evaluating", _phases(events))
        result = events[-1]
        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "no_rules_synced")
        self.record.assert_called_once()


class ShortCircuitStreamTests(unittest.TestCase):
    """Short-circuit paths yield a single `result` with no phase events."""

    def test_no_object_type_is_result_only_trivial_green(self):
        events = _events(stream_health_payload({"allFields": []},
                                               org_id="00Dsc", salesforce_user_id="005X"))
        self.assertEqual(_seq(events), ["result"])
        result = events[-1]
        self.assertEqual(result["evaluation_status"], "ok")
        self.assertEqual(result["status"], "green")
        self.assertEqual(result["failing"], [])
        self.assertEqual(result["at_risk"], [])

    def test_no_org_is_result_only_degraded_no_org(self):
        events = _events(stream_health_payload(_payload(), org_id=None))
        self.assertEqual(_seq(events), ["result"])
        result = events[-1]
        self.assertEqual(result["evaluation_status"], "degraded")
        self.assertEqual(result["degraded_reason"], "no_org")
        self.assertNotEqual(result.get("status"), "green")


class QuoteHealthRouteStreamTests(unittest.TestCase):
    """The route: opt-in streams NDJSON; no opt-in is byte-for-byte unchanged;
    auth + feature-flag gates apply to the streamed path; PNA header is present."""

    def setUp(self):
        self.app = create_app()
        self.client = self.app.test_client()
        self.org = "00Droute_health"
        _warm(self.org)
        # A 200 must reflect auth success, not subscription/Mongo state.
        patch("quopilot.server.explain._check_subscription", return_value=None).start()
        self.addCleanup(patch.stopall)

    def _headers(self, org_id="00Droute_health", accept=None):
        h = {"Authorization": "Bearer " + mint_session_token("005TEST", org_id)}
        if accept:
            h["Accept"] = accept
        return h

    def test_opt_in_streams_ndjson(self):
        r = self.client.post("/api/quote-health", json=_payload(discount="60"),
                             headers=self._headers(accept="application/x-ndjson"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, "application/x-ndjson")

        lines = [ln for ln in r.get_data(as_text=True).split("\n") if ln]
        events = [json.loads(ln) for ln in lines]
        # Every line is a complete JSON object; exactly one terminal `result`.
        self.assertEqual(events[-1]["event"], "result")
        self.assertEqual([e for e in events if e["event"] == "result"].__len__(), 1)
        self.assertEqual(events[-1]["evaluation_status"], "ok")
        self.assertIn("Max_Discount", [f.get("rule") for f in events[-1]["failing"]])

    def test_no_opt_in_body_is_byte_equal_to_process_health_payload(self):
        # Backward-compat pin: the default response is today's single JSON body,
        # byte-for-byte identical to jsonify(process_health_payload(...)).
        payload = _payload(discount="60")
        with self.app.app_context():
            from flask import jsonify
            expected = jsonify(process_health_payload(
                payload, org_id=self.org, salesforce_user_id="005TEST")).get_data()

        r = self.client.post("/api/quote-health", json=payload, headers=self._headers())
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.mimetype, "application/json")
        self.assertEqual(r.get_data(), expected)

    def test_streamed_path_401s_no_bearer(self):
        r = self.client.post("/api/quote-health", json=_payload(),
                             headers={"Accept": "application/x-ndjson"})
        self.assertEqual(r.status_code, 401)

    def test_streamed_path_401s_no_org_token(self):
        r = self.client.post("/api/quote-health", json=_payload(),
                             headers=self._headers(org_id=None, accept="application/x-ndjson"))
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.get_json(), {"error": "no_org"})

    def test_streamed_path_404s_when_feature_disabled(self):
        with patch.object(validation.config, "QUOTE_HEALTH_ENABLED", False):
            r = self.client.post("/api/quote-health", json=_payload(),
                                 headers=self._headers(accept="application/x-ndjson"))
        self.assertEqual(r.status_code, 404)

    def test_streamed_response_has_pna_and_cache_headers(self):
        r = self.client.post("/api/quote-health", json=_payload(),
                             headers=self._headers(accept="application/x-ndjson"))
        self.assertEqual(r.headers.get("Access-Control-Allow-Private-Network"), "true")
        self.assertEqual(r.headers.get("X-Accel-Buffering"), "no")
        self.assertEqual(r.headers.get("Cache-Control"), "no-cache")


if __name__ == "__main__":
    unittest.main()
