"""Refresh-token encryption at rest (quopilot/salesforce/token_crypto.py).

Pins the guarantees that keep the crown-jewel refresh token out of Mongo as
plaintext:

  1. Round-trip: decrypt(encrypt(t)) == t with a key configured.
  2. Ciphertext at rest never contains the plaintext and carries the "v1:" tag.
  3. Decryption is STRICT: a non-"v1:" value raises (no plaintext passthrough).
  4. The write hook (_store_org_credentials) stores a "v1:" token, never raw.
  5. The read hook (load_org_credentials) returns the decrypted token.
  6. A wrong key fails loud rather than returning garbage.
  7. With no key configured, encrypt is a plaintext no-op (+warn) and decrypt of
     a "v1:" token still raises (a key was clearly in use before).

All hermetic - no live Salesforce, network, or real Mongo.
"""

import unittest
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet

from quopilot import config
from quopilot.salesforce import oauth, token_crypto

RAW_TOKEN = "5Aep8617abcDEF!raw.salesforce.refresh.token.value"


def _reset_fernet():
    token_crypto._fernet = None


class _KeyedTestCase(unittest.TestCase):
    """Base that installs a fresh key in setUp and restores config in tearDown."""

    def setUp(self):
        self._orig_key = config.SF_TOKEN_ENC_KEY
        config.SF_TOKEN_ENC_KEY = Fernet.generate_key().decode()
        _reset_fernet()

    def tearDown(self):
        config.SF_TOKEN_ENC_KEY = self._orig_key
        _reset_fernet()


class RoundTripTests(_KeyedTestCase):
    def test_round_trip(self):
        enc = token_crypto.encrypt_token(RAW_TOKEN)
        self.assertEqual(token_crypto.decrypt_token(enc), RAW_TOKEN)

    def test_ciphertext_is_not_plaintext_at_rest(self):
        enc = token_crypto.encrypt_token(RAW_TOKEN)
        self.assertTrue(enc.startswith("v1:"))
        self.assertNotEqual(enc, RAW_TOKEN)
        self.assertNotIn(RAW_TOKEN, enc)

    def test_is_encrypted_detects_prefix(self):
        self.assertTrue(token_crypto.is_encrypted(token_crypto.encrypt_token(RAW_TOKEN)))
        self.assertFalse(token_crypto.is_encrypted(RAW_TOKEN))


class StrictDecryptTests(_KeyedTestCase):
    def test_decrypt_of_non_v1_value_raises(self):
        # No legacy plaintext passthrough: an unprefixed value is corruption.
        with self.assertRaises(RuntimeError):
            token_crypto.decrypt_token(RAW_TOKEN)

    def test_wrong_key_fails_loud(self):
        enc = token_crypto.encrypt_token(RAW_TOKEN)
        # Rotate to a different, unrelated key.
        config.SF_TOKEN_ENC_KEY = Fernet.generate_key().decode()
        _reset_fernet()
        with self.assertRaises(RuntimeError):
            token_crypto.decrypt_token(enc)


class NoKeyTests(unittest.TestCase):
    def setUp(self):
        self._orig_key = config.SF_TOKEN_ENC_KEY
        config.SF_TOKEN_ENC_KEY = ""
        _reset_fernet()

    def tearDown(self):
        config.SF_TOKEN_ENC_KEY = self._orig_key
        _reset_fernet()

    def test_encrypt_without_key_is_plaintext_noop(self):
        self.assertEqual(token_crypto.encrypt_token(RAW_TOKEN), RAW_TOKEN)

    def test_decrypt_v1_without_key_raises(self):
        # A "v1:" row with no key means the key was dropped - never trust it.
        with self.assertRaises(RuntimeError):
            token_crypto.decrypt_token("v1:gAAAAABsomeciphertext")


class WriteHookTests(_KeyedTestCase):
    """_store_org_credentials encrypts before the value reaches Mongo."""

    def test_stored_refresh_token_is_encrypted(self):
        coll = MagicMock()
        with patch("quopilot.salesforce.oauth.get_org_credentials", return_value=coll):
            oauth._store_org_credentials(
                org_id="00Dx",
                refresh_token=RAW_TOKEN,
                instance_url="https://x.my.salesforce.com",
                login_url="https://login.salesforce.com",
            )
        set_doc = coll.update_one.call_args[0][1]["$set"]
        stored = set_doc["refresh_token"]
        self.assertTrue(stored.startswith("v1:"))
        self.assertNotEqual(stored, RAW_TOKEN)
        # And it decrypts back to the original.
        self.assertEqual(token_crypto.decrypt_token(stored), RAW_TOKEN)


class ReadHookTests(_KeyedTestCase):
    """load_org_credentials decrypts the token it returns to callers."""

    def test_loaded_refresh_token_is_decrypted(self):
        stored = token_crypto.encrypt_token(RAW_TOKEN)
        coll = MagicMock()
        coll.find_one.return_value = {
            "org_id": "00Dx",
            "refresh_token": stored,
            "instance_url": "https://x.my.salesforce.com",
            "login_url": "https://login.salesforce.com",
        }
        with patch("quopilot.salesforce.oauth.get_org_credentials", return_value=coll):
            creds = oauth.load_org_credentials("00Dx")
        self.assertEqual(creds["refresh_token"], RAW_TOKEN)

    def test_none_creds_pass_through(self):
        coll = MagicMock()
        coll.find_one.return_value = None
        with patch("quopilot.salesforce.oauth.get_org_credentials", return_value=coll):
            self.assertIsNone(oauth.load_org_credentials("00Dx"))


if __name__ == "__main__":
    unittest.main()
