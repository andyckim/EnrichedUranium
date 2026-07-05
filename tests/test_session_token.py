"""Unit tests for the HS256 JWT session-token module (Suite A).

The session token is the credential that replaces trust in the client-set
X-Salesforce-Id header. These tests pin its cryptographic properties:

  1. mint -> verify round-trips (sf_user_id, org_id), including org_id=None.
  2. expired tokens verify to None (TTL enforced).
  3. tampered tokens verify to None (integrity).
  4. a token signed under a different FLASK_SECRET_KEY verifies to None (key
     isolation - a forged token can't be minted without the secret).
  5. domain separation: an OAuth-state-cookie token is NOT a valid session
     token and vice-versa (the two credentials share a root secret but derive
     independent keys, so they can never be confused).
"""

import time
import unittest
from unittest.mock import patch

from quopilot.salesforce import oauth, session_token


class MintVerifyRoundTripTests(unittest.TestCase):
    def test_round_trip_recovers_identity(self):
        token = session_token.mint_session_token("005AAA", "00DAAA")
        claims = session_token.verify_session_token(token)
        self.assertEqual(claims, {"sf_user_id": "005AAA", "org_id": "00DAAA"})

    def test_round_trip_preserves_none_org(self):
        # The codec is a pure serializer: a None org must survive the round trip
        # as None (not dropped or coerced to a string). Rejecting a null-org
        # token is the auth gate's job (401 no_org), not the codec's - a real org
        # is required everywhere downstream now that the `_global` fallback is
        # retired, but the token layer still carries None faithfully.
        token = session_token.mint_session_token("005AAA", None)
        claims = session_token.verify_session_token(token)
        self.assertEqual(claims, {"sf_user_id": "005AAA", "org_id": None})

    def test_empty_token_is_none(self):
        self.assertIsNone(session_token.verify_session_token(None))
        self.assertIsNone(session_token.verify_session_token(""))


class ExpiryTests(unittest.TestCase):
    def test_expired_token_verifies_to_none(self):
        # A 1-second TTL, then sleep past it: jwt.decode rejects the stale exp.
        with patch.object(session_token.config, "SESSION_TTL_SECONDS", 1):
            token = session_token.mint_session_token("005AAA", "00DAAA")
        time.sleep(1.2)
        self.assertIsNone(session_token.verify_session_token(token))

    def test_unexpired_token_verifies(self):
        with patch.object(session_token.config, "SESSION_TTL_SECONDS", 3600):
            token = session_token.mint_session_token("005AAA", "00DAAA")
        self.assertIsNotNone(session_token.verify_session_token(token))


class TamperTests(unittest.TestCase):
    def test_tampered_token_verifies_to_none(self):
        token = session_token.mint_session_token("005AAA", "00DAAA")
        tampered = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")
        self.assertIsNone(session_token.verify_session_token(tampered))

    def test_garbage_token_verifies_to_none(self):
        self.assertIsNone(session_token.verify_session_token("not.a.jwt"))


class KeyIsolationTests(unittest.TestCase):
    def test_wrong_secret_key_verifies_to_none(self):
        # A token minted under one secret must not verify under another - this is
        # what stops a party without FLASK_SECRET_KEY from forging identity.
        token = session_token.mint_session_token("005AAA", "00DAAA")
        with patch.object(session_token.config, "FLASK_SECRET_KEY", "a-different-secret"):
            self.assertIsNone(session_token.verify_session_token(token))

    def test_explicit_signing_key_override_is_used(self):
        with patch.object(session_token.config, "SESSION_SIGNING_KEY", "a" * 32):
            token = session_token.mint_session_token("005AAA", "00DAAA")
            self.assertIsNotNone(session_token.verify_session_token(token))
        # Without the override, the derived key differs -> the token is invalid.
        self.assertIsNone(session_token.verify_session_token(token))


class DomainSeparationTests(unittest.TestCase):
    """Both credentials root in FLASK_SECRET_KEY but derive independent keys.
    A token from one channel must never validate on the other."""

    def test_oauth_cookie_is_not_a_valid_session_token(self):
        cookie = oauth.encode_oauth_state("st", "verifier", "https://login.salesforce.com")
        self.assertIsNone(session_token.verify_session_token(cookie))

    def test_session_token_is_not_a_valid_oauth_cookie(self):
        token = session_token.mint_session_token("005AAA", "00DAAA")
        self.assertIsNone(oauth.decode_oauth_state(token))


if __name__ == "__main__":
    unittest.main()
