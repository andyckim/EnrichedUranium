"""OAuth PKCE state is carried in an encrypted, single-use cookie.

The app runs under gunicorn with multiple workers and no shared memory, so the
worker handling /api/auth/callback is usually NOT the one that handled
/api/auth/login. PKCE state therefore can't live in a per-process dict — it
travels in a short-lived encrypted cookie keyed off FLASK_SECRET_KEY, which any
worker can decrypt.

These tests pin:

  1. encode/decode round-trips state + verifier + login_url.
  2. decode rejects tampered, garbage, and expired tokens (confidentiality +
     integrity + TTL).
  3. The verifier is NOT readable in plaintext (encrypted, not just signed).
  4. /api/auth/login sets the cookie with the right attributes (HttpOnly,
     SameSite=Lax, scoped path) and a payload matching the redirect's state.
  5. /api/auth/callback with a matching state succeeds, drives exchange_code
     with the cookie's verifier + login_url, and clears the cookie.
  6. /api/auth/callback with a mismatched / missing / tampered state cookie is
     rejected as CSRF (400) and never calls exchange_code.
"""

import time
import unittest
import urllib.parse
from unittest.mock import patch

from quopilot.salesforce import oauth
from quopilot.server import create_app


def _state_from_redirect(location):
    """Pull the ?state value out of the Salesforce authorize redirect URL."""
    query = urllib.parse.urlparse(location).query
    return urllib.parse.parse_qs(query)["state"][0]


class EncodeDecodeRoundTripTests(unittest.TestCase):
    def test_round_trip_recovers_payload(self):
        token = oauth.encode_oauth_state("st-123", "verifier-xyz", "https://test.salesforce.com")
        data = oauth.decode_oauth_state(token)
        self.assertEqual(data["state"], "st-123")
        self.assertEqual(data["code_verifier"], "verifier-xyz")
        self.assertEqual(data["login_url"], "https://test.salesforce.com")

    def test_verifier_is_not_plaintext_in_token(self):
        # Confidentiality: a Flask signed cookie would leak the verifier. Fernet
        # encryption must not — the raw verifier never appears in the token.
        token = oauth.encode_oauth_state("st", "super-secret-verifier", "https://login.salesforce.com")
        self.assertNotIn("super-secret-verifier", token)

    def test_none_and_empty_decode_to_none(self):
        self.assertIsNone(oauth.decode_oauth_state(None))
        self.assertIsNone(oauth.decode_oauth_state(""))

    def test_garbage_token_decodes_to_none(self):
        self.assertIsNone(oauth.decode_oauth_state("not-a-real-fernet-token"))

    def test_tampered_token_decodes_to_none(self):
        token = oauth.encode_oauth_state("st", "verifier", "https://login.salesforce.com")
        tampered = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")
        self.assertIsNone(oauth.decode_oauth_state(tampered))

    def test_expired_token_decodes_to_none(self):
        token = oauth.encode_oauth_state("st", "verifier", "https://login.salesforce.com")
        # Fernet stamps the encryption time; a ttl shorter than the token's age
        # makes it expired. Sleep 1s and ask for ttl=0 to force expiry without
        # waiting the real 10 minutes.
        time.sleep(1)
        self.assertIsNone(oauth.decode_oauth_state(token, ttl=0))

    def test_secret_mismatch_decodes_to_none(self):
        # A token encrypted under a different secret can't be decrypted — this
        # is what protects against a forged cookie.
        token = oauth.encode_oauth_state("st", "verifier", "https://login.salesforce.com")
        with patch.object(oauth.config, "FLASK_SECRET_KEY", "a-totally-different-secret"):
            self.assertIsNone(oauth.decode_oauth_state(token))


class LoginSetsStateCookieTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = create_app().test_client()

    def test_login_sets_decodable_cookie_matching_redirect_state(self):
        r = self.client.get("/api/auth/login?env=sandbox", follow_redirects=False)
        self.assertEqual(r.status_code, 302)

        set_cookie = r.headers.get("Set-Cookie")
        self.assertIsNotNone(set_cookie)
        self.assertIn(oauth.OAUTH_STATE_COOKIE, set_cookie)
        # Attributes: HttpOnly + SameSite=Lax + scoped to /api/auth.
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=Lax", set_cookie)
        self.assertIn("Path=/api/auth", set_cookie)

        # The cookie payload must carry the same state the redirect uses, plus
        # the sandbox login_url chosen via ?env=sandbox.
        cookie_val = self.client.get_cookie(oauth.OAUTH_STATE_COOKIE, path="/api/auth").value
        data = oauth.decode_oauth_state(cookie_val)
        self.assertEqual(data["state"], _state_from_redirect(r.headers["Location"]))
        self.assertEqual(data["login_url"], "https://test.salesforce.com")
        self.assertTrue(data["code_verifier"])


class CallbackCsrfTests(unittest.TestCase):
    """The callback binds the returned ?state to the cookie's state. Anything
    else — wrong state, no cookie, tampered cookie — is a CSRF/expired reject."""

    def setUp(self):
        self.app = create_app()
        self.client = self.app.test_client()

    def _seed_login(self, env="production"):
        """Run /login so the client jar holds a valid state cookie; return its
        state and the cookie value."""
        r = self.client.get(f"/api/auth/login?env={env}", follow_redirects=False)
        state = _state_from_redirect(r.headers["Location"])
        cookie_val = self.client.get_cookie(oauth.OAUTH_STATE_COOKIE, path="/api/auth").value
        return state, cookie_val

    def test_matching_state_succeeds_and_clears_cookie(self):
        state, _ = self._seed_login(env="sandbox")

        fake_user = {
            "salesforce_id": "005x",
            "organization_id": "00Dx",
            "display_name": "Tester",
            "email": "t@x.invalid",
        }
        with patch("quopilot.server.auth.exchange_code",
                   return_value={"user": {"user_id": "005x"}}) as ex, \
             patch("quopilot.server.auth.upsert_user", return_value=fake_user), \
             patch("quopilot.server.auth._ensure_org_warmup"), \
             patch("quopilot.server.auth.get_org_subscription", return_value=None):
            r = self.client.get(
                f"/api/auth/callback?code=auth-code&state={state}",
                follow_redirects=False,
            )

        self.assertEqual(r.status_code, 200)
        self.assertIn(b"sfx-login", r.data)
        # exchange_code got the verifier + login_url that came from the cookie.
        args = ex.call_args[0]
        self.assertEqual(args[0], "auth-code")
        self.assertTrue(args[1])                       # code_verifier
        self.assertEqual(args[2], "https://test.salesforce.com")  # login_url
        # Single-use: the cookie is cleared on success.
        self.assertIn("Set-Cookie", r.headers)
        self.assertIn(oauth.OAUTH_STATE_COOKIE, r.headers["Set-Cookie"])
        self.assertIn("Expires=Thu, 01 Jan 1970", r.headers["Set-Cookie"])

    def test_mismatched_state_is_rejected_without_exchange(self):
        self._seed_login(env="production")
        with patch("quopilot.server.auth.exchange_code") as ex:
            r = self.client.get(
                "/api/auth/callback?code=auth-code&state=attacker-state",
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 400)
        self.assertIn("Invalid or expired state", r.get_json()["error"])
        ex.assert_not_called()

    def test_missing_cookie_is_rejected(self):
        # No /login first → no cookie in the jar.
        with patch("quopilot.server.auth.exchange_code") as ex:
            r = self.client.get(
                "/api/auth/callback?code=auth-code&state=whatever",
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 400)
        ex.assert_not_called()

    def test_tampered_cookie_is_rejected(self):
        state, cookie_val = self._seed_login(env="production")
        # Corrupt the cookie in the jar so decryption fails.
        self.client.set_cookie(
            oauth.OAUTH_STATE_COOKIE, cookie_val[:-4] + "ZZZZ", path="/api/auth"
        )
        with patch("quopilot.server.auth.exchange_code") as ex:
            r = self.client.get(
                f"/api/auth/callback?code=auth-code&state={state}",
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 400)
        ex.assert_not_called()

    def test_missing_state_query_param_is_rejected(self):
        self._seed_login(env="production")
        with patch("quopilot.server.auth.exchange_code") as ex:
            r = self.client.get(
                "/api/auth/callback?code=auth-code",
                follow_redirects=False,
            )
        self.assertEqual(r.status_code, 400)
        ex.assert_not_called()


if __name__ == "__main__":
    unittest.main()
