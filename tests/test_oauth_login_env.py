"""Per-org SF login URL: end-to-end coverage of the sandbox/production toggle.

Pins the four behaviors that make multi-environment OAuth correct:

  1. create_authorize_url validates env and uses the right login endpoint.
  2. /api/auth/login surfaces env validation as a 400.
  3. Token exchange in exchange_code() uses the URL chosen at authorize-time
     (not config.SF_LOGIN_URL) — refresh tokens are endpoint-scoped, getting
     this wrong silently breaks sandbox customers.
  4. _exchange_refresh_token reads the stored URL when present and falls back
     to config.SF_LOGIN_URL for legacy org_credentials docs (rows written
     before this field was tracked).
"""

import unittest
from unittest.mock import MagicMock, patch

from quopilot import config
from quopilot.salesforce import auth as auth_module
from quopilot.salesforce import oauth
from quopilot.server import create_app


def _mock_resp(status=200, body=None):
    m = MagicMock()
    m.status_code = status
    m.json.return_value = body or {}
    m.text = str(body or "")
    return m


class CreateAuthorizeUrlEnvTests(unittest.TestCase):
    """create_authorize_url(env=) accepts 'production'/'sandbox' and routes
    the URL + stored login URL accordingly. Invalid env raises ValueError."""

    def setUp(self):
        oauth._pending_verifiers.clear()

    def test_default_env_is_production(self):
        url, state = oauth.create_authorize_url()
        self.assertIn("login.salesforce.com", url)
        self.assertNotIn("test.salesforce.com", url)
        verifier, login_url = oauth._pending_verifiers[state]
        self.assertEqual(login_url, "https://login.salesforce.com")

    def test_explicit_production_env(self):
        url, state = oauth.create_authorize_url(env="production")
        self.assertIn("login.salesforce.com", url)
        _, login_url = oauth._pending_verifiers[state]
        self.assertEqual(login_url, "https://login.salesforce.com")

    def test_sandbox_env_uses_test_salesforce_com(self):
        url, state = oauth.create_authorize_url(env="sandbox")
        self.assertIn("test.salesforce.com", url)
        self.assertNotIn("login.salesforce.com", url)
        _, login_url = oauth._pending_verifiers[state]
        self.assertEqual(login_url, "https://test.salesforce.com")

    def test_invalid_env_raises_value_error(self):
        with self.assertRaises(ValueError) as ctx:
            oauth.create_authorize_url(env="staging")
        # Error message should mention the allowed values so the caller can
        # surface them to the end user.
        self.assertIn("production", str(ctx.exception))
        self.assertIn("sandbox", str(ctx.exception))


class AuthLoginRouteTests(unittest.TestCase):
    """The /api/auth/login route surfaces env validation as 400 — otherwise
    a typo in the extension would silently fall back to production and ship
    sandbox users to the wrong endpoint."""

    @classmethod
    def setUpClass(cls):
        cls.client = create_app().test_client()

    def test_no_env_redirects_to_production(self):
        r = self.client.get("/api/auth/login", follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertIn("login.salesforce.com", r.headers["Location"])

    def test_env_sandbox_redirects_to_test_salesforce(self):
        r = self.client.get("/api/auth/login?env=sandbox", follow_redirects=False)
        self.assertEqual(r.status_code, 302)
        self.assertIn("test.salesforce.com", r.headers["Location"])

    def test_invalid_env_returns_400(self):
        r = self.client.get("/api/auth/login?env=production-eu", follow_redirects=False)
        self.assertEqual(r.status_code, 400)
        self.assertIn("error", r.get_json())


class ExchangeCodeUsesStoredLoginUrlTests(unittest.TestCase):
    """Token exchange MUST hit the same endpoint that issued the auth code.
    The endpoint is captured at create_authorize_url time and round-tripped
    via the state -> verifier mapping; this test pins that round-trip."""

    def setUp(self):
        oauth._pending_verifiers.clear()

    def test_sandbox_exchange_calls_test_salesforce(self):
        # Seed the verifier as if the user had clicked through ?env=sandbox.
        _, state = oauth.create_authorize_url(env="sandbox")

        token_resp = _mock_resp(200, {
            "access_token": "tok",
            "instance_url": "https://my-sandbox.sandbox.my.salesforce.com",
            "refresh_token": "rfr",
            "id": "https://test.salesforce.com/id/00D/005",
        })
        identity_resp = _mock_resp(200, {
            "user_id": "005x",
            "organization_id": "00Dx",
            "username": "u@x.invalid",
        })

        with patch("quopilot.salesforce.oauth.requests.post",
                   return_value=token_resp) as post, \
             patch("quopilot.salesforce.oauth.requests.get",
                   return_value=identity_resp), \
             patch("quopilot.salesforce.oauth._store_org_credentials") as store:
            oauth.exchange_code("auth-code", state)

        # POST went to test.salesforce.com, not login.salesforce.com.
        call_url = post.call_args[0][0]
        self.assertIn("test.salesforce.com", call_url)
        self.assertNotIn("login.salesforce.com", call_url)

        # Credentials were stored with the sandbox login_url so refresh
        # exchanges later in this org's lifetime go to the same endpoint.
        kwargs = store.call_args.kwargs
        self.assertEqual(kwargs["login_url"], "https://test.salesforce.com")


class RefreshTokenUsesStoredLoginUrlTests(unittest.TestCase):
    """_exchange_refresh_token uses the per-org URL when passed, falls back
    to config.SF_LOGIN_URL when omitted (legacy docs from before this field
    was tracked)."""

    def setUp(self):
        auth_module._org_tokens.clear()

    def test_passed_login_url_is_used(self):
        token_resp = _mock_resp(200, {
            "access_token": "fresh-tok",
            "instance_url": "https://x.sandbox.my.salesforce.com",
        })
        with patch("quopilot.salesforce.auth.requests.post",
                   return_value=token_resp) as post:
            auth_module._exchange_refresh_token(
                "rfr",
                "https://x.sandbox.my.salesforce.com",
                login_url="https://test.salesforce.com",
            )
        url = post.call_args[0][0]
        self.assertIn("test.salesforce.com", url)
        self.assertNotIn("login.salesforce.com", url)

    def test_missing_login_url_falls_back_to_global_config(self):
        # The legacy-doc path: pre-existing org_credentials docs don't have
        # login_url. _exchange_refresh_token must not raise; it should use
        # the global config default, preserving pre-multi-env behavior.
        token_resp = _mock_resp(200, {
            "access_token": "fresh-tok",
            "instance_url": "https://x.my.salesforce.com",
        })
        with patch("quopilot.salesforce.auth.requests.post",
                   return_value=token_resp) as post, \
             patch.object(config, "SF_LOGIN_URL", "https://login.salesforce.com"):
            auth_module._exchange_refresh_token(
                "rfr",
                "https://x.my.salesforce.com",
                login_url=None,
            )
        url = post.call_args[0][0]
        self.assertIn("login.salesforce.com", url)


class GetOrgAuthForwardsStoredLoginUrlTests(unittest.TestCase):
    """End-to-end: get_org_auth() reads creds.login_url from Mongo and
    forwards it to _exchange_refresh_token. Catches a wiring regression that
    drops the field somewhere in the middle."""

    def setUp(self):
        auth_module._org_tokens.clear()

    def test_get_org_auth_passes_creds_login_url_through(self):
        fake_creds = {
            "org_id": "00Dx",
            "refresh_token": "rfr",
            "instance_url": "https://x.sandbox.my.salesforce.com",
            "login_url": "https://test.salesforce.com",
        }
        with patch("quopilot.salesforce.oauth.load_org_credentials",
                   return_value=fake_creds), \
             patch("quopilot.salesforce.auth._exchange_refresh_token",
                   return_value=("tok", "https://x.sandbox.my.salesforce.com")) as ex:
            auth_module.get_org_auth("00Dx")
        # Third positional kwarg is login_url
        self.assertEqual(ex.call_args.kwargs["login_url"], "https://test.salesforce.com")

    def test_legacy_creds_without_login_url_pass_none(self):
        # Pre-existing docs (written before this field was tracked) won't have
        # login_url. The chain stays intact: get_org_auth passes None, and
        # _exchange_refresh_token's own fallback to config.SF_LOGIN_URL takes
        # over.
        fake_creds = {
            "org_id": "00Dx",
            "refresh_token": "rfr",
            "instance_url": "https://x.my.salesforce.com",
            # No login_url field.
        }
        with patch("quopilot.salesforce.oauth.load_org_credentials",
                   return_value=fake_creds), \
             patch("quopilot.salesforce.auth._exchange_refresh_token",
                   return_value=("tok", "https://x.my.salesforce.com")) as ex:
            auth_module.get_org_auth("00Dx")
        self.assertIsNone(ex.call_args.kwargs["login_url"])


if __name__ == "__main__":
    unittest.main()
