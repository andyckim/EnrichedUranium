"""Retention TTL indexes + org_credentials last_used_at (P1 item 3, step 1).

Hermetic: no Salesforce, no network, no live Mongo. Collections are faked with
a small stub that captures create_index / update_one calls, mirroring the
fake-collection pattern in test_disagreement_logging.py.
"""

import unittest
from unittest.mock import MagicMock, patch

from quopilot import config
from quopilot.jira import ensure_escalation_indexes
from quopilot.salesforce.auth import _exchange_refresh_token
from quopilot.salesforce.oauth import ensure_users_indexes


class _FakeCollection:
    """Captures create_index calls as (keys, kwargs) tuples."""

    def __init__(self):
        self.index_calls = []

    def create_index(self, keys, **kwargs):
        self.index_calls.append((keys, kwargs))


class RetentionWindowConfigTests(unittest.TestCase):
    """The retention windows are config-driven with the captain-approved
    defaults, so index specs derive from config (not hard-coded seconds)."""

    def test_escalation_default_180_days(self):
        self.assertEqual(config.ESCALATION_RETENTION_SECONDS, 180 * 24 * 60 * 60)

    def test_user_default_24_months(self):
        self.assertEqual(config.USER_RETENTION_SECONDS, 730 * 24 * 60 * 60)

    def test_org_credentials_default_180_days(self):
        # The window exists even though its TTL index is deferred to step 2.
        self.assertEqual(config.ORG_CREDENTIALS_RETENTION_SECONDS, 180 * 24 * 60 * 60)


class EscalationIndexTests(unittest.TestCase):
    def test_ttl_and_read_path_indexes_requested(self):
        fake = _FakeCollection()
        with patch("quopilot.jira.get_escalations", return_value=fake):
            ensure_escalation_indexes()

        # TTL index on created_at with the configured window.
        ttl = [(k, kw) for k, kw in fake.index_calls if k == "created_at"]
        self.assertEqual(len(ttl), 1)
        self.assertEqual(
            ttl[0][1].get("expireAfterSeconds"),
            config.ESCALATION_RETENTION_SECONDS,
        )
        # Supporting index for the salesforce_id + created_at read path.
        self.assertIn(([("salesforce_id", 1), ("created_at", -1)], {}), fake.index_calls)


class UsersIndexTests(unittest.TestCase):
    def test_unique_and_ttl_indexes_requested(self):
        fake = _FakeCollection()
        with patch("quopilot.salesforce.oauth.get_users", return_value=fake):
            ensure_users_indexes()

        self.assertIn(("salesforce_id", {"unique": True}), fake.index_calls)

        ttl = [(k, kw) for k, kw in fake.index_calls if k == "last_login"]
        self.assertEqual(len(ttl), 1)
        self.assertEqual(
            ttl[0][1].get("expireAfterSeconds"),
            config.USER_RETENTION_SECONDS,
        )


class LastUsedAtStampTests(unittest.TestCase):
    def _fake_response(self):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "access_token": "at",
            "instance_url": "https://example.my.salesforce.com",
        }
        return resp

    def test_success_stamps_last_used_at(self):
        coll = MagicMock()
        with patch("quopilot.salesforce.auth.requests.post", return_value=self._fake_response()), \
             patch("quopilot.salesforce.auth.get_org_credentials", return_value=coll):
            token, _ = _exchange_refresh_token("rt", "https://iu", org_id="00DORG")

        self.assertEqual(token, "at")
        coll.update_one.assert_called_once()
        args, _kwargs = coll.update_one.call_args
        self.assertEqual(args[0], {"org_id": "00DORG"})
        self.assertIn("last_used_at", args[1]["$set"])

    def test_mongo_failure_does_not_fail_exchange(self):
        coll = MagicMock()
        coll.update_one.side_effect = RuntimeError("mongo down")
        with patch("quopilot.salesforce.auth.requests.post", return_value=self._fake_response()), \
             patch("quopilot.salesforce.auth.get_org_credentials", return_value=coll):
            token, instance_url = _exchange_refresh_token("rt", "https://iu", org_id="00DORG")

        # The live exchange still succeeds even though the stamp raised.
        self.assertEqual(token, "at")
        self.assertEqual(instance_url, "https://example.my.salesforce.com")

    def test_no_org_id_skips_stamp(self):
        coll = MagicMock()
        with patch("quopilot.salesforce.auth.requests.post", return_value=self._fake_response()), \
             patch("quopilot.salesforce.auth.get_org_credentials", return_value=coll):
            _exchange_refresh_token("rt", "https://iu")

        coll.update_one.assert_not_called()


if __name__ == "__main__":
    unittest.main()
