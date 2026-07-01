"""The before_request auth gate (Suite B).

The gate is the security-bearing change: it replaces per-endpoint trust in the
client-set X-Salesforce-Id header with a verified session token, feeding
g.sf_user_id / g.org_id. These tests pin:

  1. A protected /api route with no Authorization -> 401, handler NOT reached.
  2. A valid bearer -> 200, and the handler sees the token's identity.
  3. SPOOF REGRESSION: X-Salesforce-Id: VICTIM + a valid bearer for ATTACKER ->
     the resolved identity is ATTACKER (the token wins; the header is ignored).
  4. expired / tampered bearer -> 401.
  5. OPTIONS preflight passes through without auth.
  6. allowlisted bootstrap routes are reachable without a token.
  7. DUAL_ACCEPT: a legacy header-only request -> 200; with DUAL_ACCEPT off the
     same request -> 401 (pins the migration switch).

We patch process_payload (the /api/explain handler body) so the gate is tested
in isolation - a MagicMock records whether it ran and with what identity.
"""

import unittest
from unittest.mock import MagicMock, patch

from quopilot import config
from quopilot.salesforce.session_token import mint_session_token
from quopilot.server import create_app

VALID_ID = "005000000000001AAA"
VICTIM_ID = "005000000000999AAA"


def _bearer(sf_user_id, org_id="00DORG"):
    return {"Authorization": "Bearer " + mint_session_token(sf_user_id, org_id)}


class _GateBase(unittest.TestCase):
    def setUp(self):
        self.client = create_app().test_client()
        # process_payload is the /api/explain handler's core; patch it so we can
        # assert whether the gate let the request through and with what identity.
        self.patcher = patch("quopilot.server.explain.process_payload")
        self.process_payload = self.patcher.start()
        self.process_payload.return_value = {"errors": []}
        self.addCleanup(self.patcher.stop)
        # Neutralize the subscription gate so a 200 reflects auth success, not
        # subscription state (org_id in these tokens is arbitrary).
        self.sub_patcher = patch("quopilot.server.explain._check_subscription", return_value=None)
        self.sub_patcher.start()
        self.addCleanup(self.sub_patcher.stop)

    def _explain(self, **kwargs):
        return self.client.post("/api/explain", json={"objectType": "SBQQ__Quote__c"}, **kwargs)


class NoAuthTests(_GateBase):
    def test_no_authorization_is_401_and_handler_not_called(self):
        with patch.object(config, "DUAL_ACCEPT", False):
            r = self._explain()
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.get_json(), {"error": "unauthenticated"})
        self.process_payload.assert_not_called()


class ValidTokenTests(_GateBase):
    def test_valid_bearer_reaches_handler_with_token_identity(self):
        r = self._explain(headers=_bearer(VALID_ID, "00DORG"))
        self.assertEqual(r.status_code, 200)
        self.process_payload.assert_called_once()
        # The handler resolves identity from g (set by the gate), not the header.
        _, kwargs = self.process_payload.call_args
        self.assertEqual(kwargs["org_id"], "00DORG")
        self.assertEqual(kwargs["salesforce_user_id"], VALID_ID)


class SpoofRegressionTests(_GateBase):
    def test_bearer_wins_over_spoofed_header(self):
        # Attacker holds a valid token for themselves but tries to name a victim
        # via the legacy header. Identity must resolve to the ATTACKER (token),
        # never the header value.
        headers = _bearer(VALID_ID, "00DORG")
        headers["X-Salesforce-Id"] = VICTIM_ID
        r = self._explain(headers=headers)
        self.assertEqual(r.status_code, 200)
        _, kwargs = self.process_payload.call_args
        self.assertEqual(kwargs["salesforce_user_id"], VALID_ID)
        self.assertNotEqual(kwargs["salesforce_user_id"], VICTIM_ID)


class BadTokenTests(_GateBase):
    def test_expired_bearer_is_401(self):
        with patch.object(config, "DUAL_ACCEPT", False):
            with patch.object(config, "SESSION_TTL_SECONDS", -1):
                headers = _bearer(VALID_ID)
            r = self._explain(headers=headers)
        self.assertEqual(r.status_code, 401)
        self.process_payload.assert_not_called()

    def test_tampered_bearer_is_401(self):
        headers = _bearer(VALID_ID)
        headers["Authorization"] = headers["Authorization"][:-3] + "xxx"
        with patch.object(config, "DUAL_ACCEPT", False):
            r = self._explain(headers=headers)
        self.assertEqual(r.status_code, 401)
        self.process_payload.assert_not_called()


class PreflightAndAllowlistTests(_GateBase):
    def test_options_passes_without_auth(self):
        r = self.client.options("/api/explain")
        self.assertEqual(r.status_code, 204)
        self.process_payload.assert_not_called()

    def test_allowlisted_login_reachable_without_token(self):
        r = self.client.get("/api/auth/login", follow_redirects=False)
        self.assertEqual(r.status_code, 302)

    def test_allowlisted_refresh_reachable_without_token(self):
        # Reachable (not gate-401ed); it self-validates and returns its own 401.
        r = self.client.post("/api/auth/refresh")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.get_json(), {"error": "unauthenticated"})


class DualAcceptTests(_GateBase):
    def test_legacy_header_only_allowed_in_dual_accept(self):
        fake_users = MagicMock()
        fake_users.find_one.return_value = {"organization_id": "00DLEGACY"}
        with patch.object(config, "DUAL_ACCEPT", True), \
             patch("quopilot.storage.db.get_users", return_value=fake_users):
            r = self._explain(headers={"X-Salesforce-Id": VALID_ID})
        self.assertEqual(r.status_code, 200)
        _, kwargs = self.process_payload.call_args
        self.assertEqual(kwargs["salesforce_user_id"], VALID_ID)
        self.assertEqual(kwargs["org_id"], "00DLEGACY")

    def test_legacy_header_rejected_when_dual_accept_off(self):
        with patch.object(config, "DUAL_ACCEPT", False):
            r = self._explain(headers={"X-Salesforce-Id": VALID_ID})
        self.assertEqual(r.status_code, 401)
        self.process_payload.assert_not_called()


if __name__ == "__main__":
    unittest.main()
