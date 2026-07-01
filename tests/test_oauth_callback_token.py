"""Session-token issuance at the OAuth callback and the token endpoints (Suite D).

Pins that:
  1. A successful OAuth callback mints a session token, embeds it in the
     postMessage payload, and the embedded token verifies to the upserted user's
     (sf_user_id, org_id).
  2. The callback's postMessage target origin is the pinned extension origin,
     not "*".
  3. POST /api/auth/refresh returns a fresh token for a valid bearer, and 401s
     for an absent/expired token.
  4. POST /api/auth/token (transitional) mints for a known-user header and 401s
     for an unknown user.
"""

import json
import re
import unittest
import urllib.parse
from unittest.mock import MagicMock, patch

from quopilot.salesforce import oauth, session_token
from quopilot.server import create_app


def _state_from_redirect(location):
    query = urllib.parse.urlparse(location).query
    return urllib.parse.parse_qs(query)["state"][0]


class CallbackMintsTokenTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app().test_client()

    def _seed_login(self, env="production"):
        r = self.client.get(f"/api/auth/login?env={env}", follow_redirects=False)
        return _state_from_redirect(r.headers["Location"])

    def test_callback_embeds_verifiable_token(self):
        state = self._seed_login()
        fake_user = {
            "salesforce_id": "005ATTACKER",
            "organization_id": "00DORG",
            "display_name": "Tester",
            "email": "t@x.invalid",
        }
        with patch("quopilot.server.auth.exchange_code",
                   return_value={"user": {"user_id": "005ATTACKER"}}), \
             patch("quopilot.server.auth.upsert_user", return_value=fake_user), \
             patch("quopilot.server.auth._ensure_org_warmup"), \
             patch("quopilot.server.auth.get_org_subscription", return_value=None):
            r = self.client.get(
                f"/api/auth/callback?code=auth-code&state={state}",
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 200)
        body = r.data.decode()
        # Pull the postMessage argument object out of the page and confirm the
        # token verifies to exactly the upserted identity.
        m = re.search(r'\btoken:\s*("(?:[^"\\]|\\.)*")', body)
        self.assertIsNotNone(m, "no token field in callback postMessage payload")
        token = json.loads(m.group(1))
        claims = session_token.verify_session_token(token)
        self.assertEqual(claims, {"sf_user_id": "005ATTACKER", "org_id": "00DORG"})

    def test_callback_target_origin_is_not_wildcard(self):
        state = self._seed_login()
        fake_user = {"salesforce_id": "005AAA", "organization_id": "00DORG"}
        with patch("quopilot.server.auth.exchange_code",
                   return_value={"user": {"user_id": "005AAA"}}), \
             patch("quopilot.server.auth.upsert_user", return_value=fake_user), \
             patch("quopilot.server.auth._ensure_org_warmup"), \
             patch("quopilot.server.auth.get_org_subscription", return_value=None):
            r = self.client.get(
                f"/api/auth/callback?code=auth-code&state={state}",
                follow_redirects=False,
            )
        body = r.data.decode()
        self.assertNotIn('}, "*")', body)
        self.assertIn(json.dumps(oauth.config.CORS_EXTENSION_ORIGIN), body)


class RefreshTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app().test_client()

    def test_valid_token_gets_fresh_token(self):
        token = session_token.mint_session_token("005AAA", "00DORG")
        r = self.client.post(
            "/api/auth/refresh",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(r.status_code, 200)
        fresh = r.get_json()["token"]
        self.assertEqual(
            session_token.verify_session_token(fresh),
            {"sf_user_id": "005AAA", "org_id": "00DORG"},
        )

    def test_absent_token_401(self):
        r = self.client.post("/api/auth/refresh")
        self.assertEqual(r.status_code, 401)

    def test_expired_token_cannot_refresh(self):
        with patch.object(session_token.config, "SESSION_TTL_SECONDS", -1):
            stale = session_token.mint_session_token("005AAA", "00DORG")
        r = self.client.post(
            "/api/auth/refresh",
            headers={"Authorization": f"Bearer {stale}"},
        )
        self.assertEqual(r.status_code, 401)


class TransitionalTokenTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app().test_client()

    def test_known_user_header_gets_token(self):
        fake_users = MagicMock()
        fake_users.find_one.return_value = {
            "salesforce_id": "005AAA", "organization_id": "00DORG",
        }
        with patch("quopilot.storage.db.get_users", return_value=fake_users):
            r = self.client.post(
                "/api/auth/token",
                headers={"X-Salesforce-Id": "005000000000001AAA"},
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            session_token.verify_session_token(r.get_json()["token"]),
            {"sf_user_id": "005AAA", "org_id": "00DORG"},
        )

    def test_unknown_user_header_401(self):
        fake_users = MagicMock()
        fake_users.find_one.return_value = None
        with patch("quopilot.storage.db.get_users", return_value=fake_users):
            r = self.client.post(
                "/api/auth/token",
                headers={"X-Salesforce-Id": "005000000000001AAA"},
            )
        self.assertEqual(r.status_code, 401)

    def test_missing_header_401(self):
        r = self.client.post("/api/auth/token")
        self.assertEqual(r.status_code, 401)


if __name__ == "__main__":
    unittest.main()
