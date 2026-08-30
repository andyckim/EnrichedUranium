"""Contract tests for POST /api/resync - the user-initiated "resync now" escape
hatch for the rule-freshness gap.

An admin editing a ValidationRule in the Setup UI emits no push event, so the
cache only refreshes on TTL expiry / the webhook / the (disabled) watcher poll.
This endpoint lets a logged-in rep force the refresh, rate-limited to once per
RULE_POLL_INTERVAL per org so the button can't be turned into a Tooling-API
hammer.

The contract the DepletedUranium extension implements against:
    200 {"status": "synced", "synced_objects": [...], "next_available_in": N}
    429 {"status": "rate_limited", "next_available_in": N}
    200 {"status": "sync_failed", "next_available_in": <= 30}

Hermetic: the Salesforce syncs are patched out, the cooldown store is the
in-process fallback (CACHE_BACKEND defaults to memory), and every test uses a
unique org id so the process-global cooldown/cache namespaces can't leak between
tests.
"""

import time
import unittest
from unittest.mock import patch

from quopilot import config
from quopilot.salesforce.session_token import mint_session_token
from quopilot.server import create_app
from quopilot.server.sync import _RESYNC_FAILURE_COOLDOWN, _resync_window

_LABEL_MAP = {"Discount": "SBQQ__Discount__c"}


def _headers(org_id, sf_user_id="005TEST"):
    return {"Authorization": "Bearer " + mint_session_token(sf_user_id, org_id)}


class ResyncTestBase(unittest.TestCase):
    def setUp(self):
        self.client = create_app().test_client()
        self.sync_rules = patch("quopilot.server.sync.sync_validation_rules", return_value=1).start()
        self.sync_meta = patch("quopilot.server.sync.sync_field_metadata", return_value=1).start()
        self.addCleanup(patch.stopall)

    def _org(self, suffix=""):
        """A per-test org id: the cooldown marker and the cache namespace are
        both process-global, so sharing one across tests would make ordering
        significant."""
        return "00Dresync_" + self._testMethodName + suffix

    def _warm(self, org_id, object_type="SBQQ__Quote__c"):
        """Give the org a cached object type, so get_cached_object_types
        contributes it to the object set the resync refreshes."""
        from quopilot.storage import cache
        cache.store_field_metadata(object_type, _LABEL_MAP, org_id=org_id)
        return object_type

    def _expected_objects(self, *cached):
        """What synced_objects must be: the org's cached object types UNIONed
        with the configured defaults, sorted."""
        return sorted(set(cached) | set(config.SYNC_OBJECT_TYPES))

    def _resync(self, org_id, **kwargs):
        return self.client.post("/api/resync", headers=_headers(org_id), **kwargs)

    def _window(self):
        """The window the endpoint would apply RIGHT NOW. Read through the
        endpoint's own helper (not the raw RULE_POLL_INTERVAL) so the test shares
        its non-positive/unparseable fallback - the documented RULE_POLL_INTERVAL=0
        means "watcher off", and the endpoint still rate-limits at 300s - and
        evaluated per call so patch.object(config, ...) is honoured."""
        return _resync_window()


class ResyncHappyPathTests(ResyncTestBase):
    def test_first_call_syncs_and_reports_the_window(self):
        org = self._org()
        obj = self._warm(org)

        r = self._resync(org)

        expected = self._expected_objects(obj)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), {
            "status": "synced",
            "synced_objects": expected,
            "next_available_in": self._window(),
        })
        for target in expected:
            self.sync_rules.assert_any_call(target, org_id=org)
            self.sync_meta.assert_any_call(target, org_id=org)
        self.assertEqual(self.sync_rules.call_count, len(expected))

    def test_cold_org_falls_back_to_configured_object_types(self):
        # Nothing cached for this org yet, so the union is just the configured
        # default set - resync that instead of no-oping.
        org = self._org()

        r = self._resync(org)

        body = r.get_json()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(body["status"], "synced")
        self.assertEqual(body["synced_objects"], sorted(config.SYNC_OBJECT_TYPES))
        self.assertTrue(body["synced_objects"])

    def test_cached_object_types_are_unioned_with_the_configured_defaults(self):
        # An empty/partial cached set does NOT mean "cold org": the field_metadata
        # facet also reads empty once CACHE_TTL expires it, and on a worker
        # degraded to its in-process backend during a Redis outage. A "cached or
        # default" fallback would silently narrow this org down to ["Account"]
        # and STILL report "synced" - the QuoteLine rule the rep pressed the
        # button for never refreshed. The union keeps both.
        org = self._org()
        obj = self._warm(org, "SBQQ__QuoteLine__c")

        with patch.object(config, "SYNC_OBJECT_TYPES", ["Account"]):
            r = self._resync(org)

            self.assertEqual(r.get_json()["synced_objects"], ["Account", obj])
            self.sync_rules.assert_any_call(obj, org_id=org)
            self.sync_rules.assert_any_call("Account", org_id=org)
            self.sync_meta.assert_any_call(obj, org_id=org)
            self.sync_meta.assert_any_call("Account", org_id=org)

    def test_request_body_is_ignored(self):
        # The endpoint takes no client input - a body (even a hostile one naming
        # another org) must not change what gets synced.
        org = self._org()
        obj = self._warm(org)

        r = self._resync(org, json={"organizationId": "00Devil", "objectType": "Account"})

        self.assertEqual(r.get_json()["synced_objects"], self._expected_objects(obj))
        self.sync_rules.assert_any_call(obj, org_id=org)
        for call in self.sync_rules.call_args_list:
            self.assertEqual(call.kwargs["org_id"], org)


class ResyncRateLimitTests(ResyncTestBase):
    def test_second_call_within_window_is_rate_limited_and_does_not_sync(self):
        org = self._org()
        self._warm(org)

        self.assertEqual(self._resync(org).status_code, 200)
        calls_after_first = self.sync_rules.call_count

        r = self._resync(org)

        self.assertEqual(r.status_code, 429)
        body = r.get_json()
        self.assertEqual(body["status"], "rate_limited")
        self.assertGreater(body["next_available_in"], 0)
        self.assertLessEqual(body["next_available_in"], self._window())
        # The whole point: the second call must not reach Salesforce.
        self.assertEqual(self.sync_rules.call_count, calls_after_first)
        self.assertEqual(self.sync_meta.call_count, calls_after_first)

    def test_allowed_again_after_the_window_elapses(self):
        org = self._org()
        obj = self._warm(org)
        per_call = len(self._expected_objects(obj))

        # Shrink the window to 1s and wait it out - this exercises the real
        # marker expiry rather than mocking the clock.
        with patch.object(config, "RULE_POLL_INTERVAL", "1"):
            self.assertEqual(self._resync(org).status_code, 200)
            self.assertEqual(self._resync(org).status_code, 429)
            time.sleep(1.05)
            second = self._resync(org)

        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.get_json()["status"], "synced")
        self.assertEqual(self.sync_rules.call_count, 2 * per_call)

    def test_rate_limit_is_per_org(self):
        org_a, org_b = self._org("_a"), self._org("_b")
        obj_a, obj_b = self._warm(org_a), self._warm(org_b, "SBQQ__QuoteLine__c")

        self.assertEqual(self._resync(org_a).status_code, 200)
        # Org A holding the cooldown must not spend org B's allowance.
        r_b = self._resync(org_b)

        self.assertEqual(r_b.status_code, 200)
        self.assertEqual(r_b.get_json()["synced_objects"], self._expected_objects(obj_b))
        # ...and org A is still limited.
        self.assertEqual(self._resync(org_a).status_code, 429)
        self.sync_rules.assert_any_call(obj_a, org_id=org_a)
        self.sync_rules.assert_any_call(obj_b, org_id=org_b)


class ResyncWindowConfigTests(ResyncTestBase):
    """RULE_POLL_INTERVAL=0 means "the background watcher is disabled" - which is
    the documented default posture - NOT "this endpoint is unlimited". Without the
    fallback the button becomes an unthrottled Tooling-API hammer on exactly the
    configuration the app ships with, so pin it through the endpoint itself."""

    def test_watcher_disabled_still_rate_limits_at_the_default_window(self):
        org = self._org()
        self._warm(org)

        with patch.object(config, "RULE_POLL_INTERVAL", "0"):
            first = self._resync(org)
            second = self._resync(org)

        self.assertEqual(first.get_json()["next_available_in"], 300)
        self.assertEqual(second.status_code, 429)

    def test_unparseable_interval_falls_back_rather_than_unlimited(self):
        org = self._org()
        self._warm(org)

        with patch.object(config, "RULE_POLL_INTERVAL", "five minutes"):
            first = self._resync(org)
            second = self._resync(org)

        self.assertEqual(first.get_json()["next_available_in"], 300)
        self.assertEqual(second.status_code, 429)

    def test_a_configured_interval_is_the_window(self):
        # The rate limit IS the poll interval knob - deliberate coupling, not a
        # hardcoded 300.
        org = self._org()
        self._warm(org)

        with patch.object(config, "RULE_POLL_INTERVAL", "900"):
            self.assertEqual(self._resync(org).get_json()["next_available_in"], 900)
        self.assertEqual(_resync_window(), int(config.RULE_POLL_INTERVAL))


class ResyncSyncFailureTests(ResyncTestBase):
    def test_sync_failure_reports_sync_failed_and_arms_only_a_short_cooldown(self):
        org = self._org()
        self._warm(org)
        self.sync_rules.side_effect = RuntimeError("No stored credentials for org")

        r = self._resync(org)

        # Fail loud: never "synced" when it wasn't.
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.get_json(),
            {
                "status": "sync_failed",
                "synced_objects": [],
                "failed_objects": ["Account", "SBQQ__Quote__c"],
                "next_available_in": min(_RESYNC_FAILURE_COOLDOWN, self._window()),
            },
        )
        # Short, not the full window: a transient failure must not lock the rep out.
        self.assertLess(r.get_json()["next_available_in"], self._window())

    def test_a_deterministically_failing_org_is_throttled_rather_than_unlimited(self):
        # The whole point of re-arming instead of releasing: a revoked refresh
        # token fails identically forever, so the second button press must NOT
        # reach Salesforce again.
        org = self._org()
        self._warm(org)
        self.sync_rules.side_effect = RuntimeError("expired access/refresh token")

        first = self._resync(org)
        self.assertEqual(first.get_json()["status"], "sync_failed")
        calls_after_first = self.sync_rules.call_count

        second = self._resync(org)

        self.assertEqual(second.status_code, 429)
        self.assertEqual(second.get_json()["status"], "rate_limited")
        self.assertLessEqual(second.get_json()["next_available_in"], _RESYNC_FAILURE_COOLDOWN)
        self.assertEqual(self.sync_rules.call_count, calls_after_first)

    def test_the_failure_cooldown_is_capped_by_a_shorter_window(self):
        org = self._org()
        self._warm(org)
        self.sync_rules.side_effect = RuntimeError("SF unreachable")

        with patch("quopilot.server.sync._resync_window", return_value=5):
            r = self._resync(org)

        self.assertEqual(r.get_json(), {
            "status": "sync_failed",
            "synced_objects": [],
            "failed_objects": ["Account", "SBQQ__Quote__c"],
            "next_available_in": 5,
        })

    def test_allowed_again_once_the_short_failure_cooldown_elapses(self):
        org = self._org()
        self._warm(org)
        self.sync_rules.side_effect = RuntimeError("SF unreachable")

        with patch("quopilot.server.sync._RESYNC_FAILURE_COOLDOWN", 1):
            self.assertEqual(self._resync(org).get_json()["status"], "sync_failed")
            time.sleep(1.05)
            self.sync_rules.side_effect = None
            retry = self._resync(org)

        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.get_json()["status"], "synced")

    def test_field_metadata_failure_also_fails_loud(self):
        # The second facet failing is the same contract as the first: a partial
        # refresh is not a refresh.
        org = self._org()
        self._warm(org)
        self.sync_meta.side_effect = RuntimeError("Describe failed (401)")

        self.assertEqual(self._resync(org).get_json()["status"], "sync_failed")


class ResyncPartialFailureTests(ResyncTestBase):
    """One object type the org can't query must not sink the whole resync.

    Since the object set is a UNION with SYNC_OBJECT_TYPES, it can contain a
    deployment-wide default this org simply cannot query (CPQ not installed, no
    read on Opportunity). Aborting on the first raise would make that org's
    resync a permanent sync_failed - and because the set is sorted, it could
    abort before reaching the very object the rep pressed the button for.
    """

    def _fail_only(self, bad_object):
        def side_effect(obj, **kwargs):
            if obj == bad_object:
                raise RuntimeError("no read on " + obj)
            return 1
        return side_effect

    def test_a_failing_object_does_not_stop_the_others(self):
        org = self._org()
        cached = self._warm(org)  # SBQQ__Quote__c
        # "Account" sorts BEFORE "SBQQ__Quote__c", so an abort-on-first-failure
        # regression would never reach the object the rep actually cares about.
        self.assertEqual(self._expected_objects(cached), ["Account", cached])
        self.sync_rules.side_effect = self._fail_only("Account")

        r = self._resync(org)

        # Every object was attempted, not just the one before the failure.
        self.assertEqual(
            [c.args[0] for c in self.sync_rules.call_args_list],
            ["Account", cached],
        )
        # Fail loud, but only after refreshing everything that could be refreshed.
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.get_json(),
            {
                "status": "sync_failed",
                "synced_objects": [cached],
                "failed_objects": ["Account"],
                "next_available_in": self._window(),
            },
        )

    def test_a_partial_refresh_is_never_reported_as_synced(self):
        org = self._org()
        self._warm(org)
        self.sync_rules.side_effect = self._fail_only("Account")

        body = self._resync(org).get_json()

        # The whole point: "synced" must not cover a partial result.
        self.assertNotEqual(body["status"], "synced")
        self.assertEqual(body["failed_objects"], ["Account"])

    def test_a_partial_refresh_keeps_the_full_window_not_the_short_cooldown(self):
        # The short fast-retry is for a TOTAL failure, which is likely transient.
        # A partial refresh is the org-without-CPQ shape: it fails identically
        # forever, so a permanent 30s cooldown would be ~10x the intended
        # Salesforce traffic for an org whose rules DID refresh.
        org = self._org()
        self._warm(org)
        self.sync_rules.side_effect = self._fail_only("Account")

        first = self._resync(org)
        self.assertEqual(first.get_json()["status"], "sync_failed")
        self.assertEqual(first.get_json()["next_available_in"], self._window())
        self.assertGreater(self._window(), _RESYNC_FAILURE_COOLDOWN)

        # Armed for the full window, so the button can't be hammered while one
        # object keeps failing.
        second = self._resync(org)
        self.assertEqual(second.status_code, 429)
        self.assertEqual(second.get_json()["status"], "rate_limited")
        self.assertGreater(second.get_json()["next_available_in"], _RESYNC_FAILURE_COOLDOWN)

    def test_the_short_cooldown_is_reserved_for_a_total_failure(self):
        # The mirror of the test above: when NOTHING refreshed, the fast retry
        # applies, so a transient creds/network blip never costs a full window.
        org = self._org()
        self._warm(org)
        self.sync_rules.side_effect = RuntimeError("SF unreachable")

        body = self._resync(org).get_json()

        self.assertEqual(body["status"], "sync_failed")
        self.assertEqual(body["synced_objects"], [])
        self.assertEqual(body["next_available_in"], min(_RESYNC_FAILURE_COOLDOWN, self._window()))
        self.assertLess(body["next_available_in"], self._window())

    def test_an_empty_object_set_is_a_failure_not_a_synced_that_did_nothing(self):
        # A cold org plus an explicitly blank SYNC_OBJECT_TYPES leaves the union
        # empty, so the loop never runs. Reporting "synced" there would claim a
        # refresh that never happened - and burn the full window on zero work.
        org = self._org()

        with patch.object(config, "SYNC_OBJECT_TYPES", []):
            body = self._resync(org).get_json()

        self.assertEqual(body, {
            "status": "sync_failed",
            "synced_objects": [],
            "failed_objects": [],
            "next_available_in": min(_RESYNC_FAILURE_COOLDOWN, self._window()),
        })
        self.sync_rules.assert_not_called()

    def test_all_objects_succeeding_still_reports_synced_and_the_full_window(self):
        org = self._org()
        cached = self._warm(org)

        r = self._resync(org)

        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            r.get_json(),
            {
                "status": "synced",
                "synced_objects": self._expected_objects(cached),
                "next_available_in": self._window(),
            },
        )


class ResyncEvalCachePurgeTests(ResyncTestBase):
    """A resync the rep can't see is a resync that didn't happen: the in-process
    eval cache is keyed (org_id, object_type, record_fingerprint) with no
    rule-version component, so a stale entry would replay the pre-resync answer
    for the rep's very next save."""

    # Seed and read through validation's OWN accessors rather than building the
    # key tuple by hand: a hand-rolled key would keep matching a hand-rolled
    # purge even if the real key layout changed underneath both, letting the
    # purge silently become a no-op with the tests still green.
    _RECORD = {"SBQQ__Discount__c": 42}

    def setUp(self):
        super().setUp()
        from quopilot.rules.validation import _eval_cache
        self.addCleanup(_eval_cache.clear)

    def _seed_eval(self, org_id, object_type="SBQQ__Quote__c"):
        from quopilot.rules.validation import _set_cached_eval
        _set_cached_eval(org_id, object_type, self._RECORD, [])

    def _cached_eval(self, org_id, object_type="SBQQ__Quote__c"):
        from quopilot.rules.validation import _get_cached_eval
        return _get_cached_eval(org_id, object_type, self._RECORD)

    def test_successful_resync_purges_only_this_orgs_entries(self):
        org, other = self._org("_mine"), self._org("_other")
        self._warm(org)
        self._seed_eval(org)
        self._seed_eval(other)

        self.assertEqual(self._resync(org).get_json()["status"], "synced")

        self.assertIsNone(self._cached_eval(org))
        self.assertIsNotNone(self._cached_eval(other))

    def test_partly_failed_resync_still_purges_this_orgs_entries(self):
        # A resync that refreshed some object types before raising has already
        # replaced their cached rulesets, so the pre-resync eval-cache entries
        # are exactly the staleness the purge exists to close. Purging after a
        # failure costs nothing worse than one extra re-evaluation.
        org, other = self._org("_mine"), self._org("_other")
        self._warm(org)
        self.sync_meta.side_effect = RuntimeError("Describe failed (401)")
        self._seed_eval(org)
        self._seed_eval(other)

        self.assertEqual(self._resync(org).get_json()["status"], "sync_failed")

        self.assertIsNone(self._cached_eval(org))
        self.assertIsNotNone(self._cached_eval(other))

    def test_purge_helper_matches_the_keys_the_eval_cache_actually_writes(self):
        # The coupling guard: purge_org_eval_cache lives beside the accessors so
        # a future leading key component can't turn it into a silent no-op.
        from quopilot.rules.validation import purge_org_eval_cache
        org, other = self._org("_mine"), self._org("_other")
        self._seed_eval(org, "SBQQ__Quote__c")
        self._seed_eval(org, "SBQQ__QuoteLine__c")
        self._seed_eval(other)

        self.assertEqual(purge_org_eval_cache(org), 2)

        self.assertIsNone(self._cached_eval(org, "SBQQ__Quote__c"))
        self.assertIsNone(self._cached_eval(org, "SBQQ__QuoteLine__c"))
        self.assertIsNotNone(self._cached_eval(other))

    def test_purge_failure_on_a_failed_sync_still_reports_sync_failed(self):
        # The purge must never mask the sync failure it is unwinding from.
        org = self._org()
        self._warm(org)
        self.sync_rules.side_effect = RuntimeError("SF unreachable")

        with patch("quopilot.server.sync._purge_org_eval_cache",
                   side_effect=RuntimeError("cache exploded")):
            r = self._resync(org)

        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["status"], "sync_failed")

    def test_purge_failure_still_reports_synced(self):
        # Invalidation is best-effort - it must never downgrade a real refresh.
        org = self._org()
        obj = self._warm(org)

        with patch("quopilot.server.sync._purge_org_eval_cache",
                   side_effect=RuntimeError("cache exploded")):
            r = self._resync(org)

        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["status"], "synced")
        self.sync_rules.assert_any_call(obj, org_id=org)


class ResyncAuthTests(ResyncTestBase):
    def test_no_bearer_is_401_and_never_syncs(self):
        r = self.client.post("/api/resync")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.get_json(), {"error": "unauthenticated"})
        self.sync_rules.assert_not_called()

    def test_null_org_token_is_401_no_org(self):
        r = self.client.post("/api/resync", headers=_headers(None))
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.get_json(), {"error": "no_org"})
        self.sync_rules.assert_not_called()

    def test_options_preflight_is_204(self):
        r = self.client.open("/api/resync", method="OPTIONS")
        self.assertEqual(r.status_code, 204)
        self.sync_rules.assert_not_called()

    def test_no_admin_required(self):
        # A plain rep - a user id with no Mongo record and no is_admin flag -
        # succeeds. (An admin guard would have to reach Mongo, which is not
        # available in this hermetic suite, so a 200 here also proves none runs.)
        org = self._org()
        obj = self._warm(org)

        r = self.client.post("/api/resync", headers=_headers(org, sf_user_id="005NOTANADMIN"))

        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["synced_objects"], self._expected_objects(obj))


class ResyncRateLimitStoreOutageTests(ResyncTestBase):
    """The rate limiter is not the feature. A shared-store (Redis) failure must
    degrade - never 500 the button that exists to unblock a rep."""

    def test_acquire_failure_fails_open_and_still_syncs(self):
        org = self._org()
        obj = self._warm(org)

        with patch("quopilot.server.sync.cache.acquire_cooldown",
                   side_effect=RuntimeError("redis is gone")):
            r = self._resync(org)

        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["status"], "synced")
        self.sync_rules.assert_any_call(obj, org_id=org)

    def test_rearm_failure_on_a_failed_sync_still_returns_sync_failed(self):
        # Fail open: the cooldown store blowing up must not 500 the button, and
        # the honest answer when we couldn't re-arm is "retry now".
        org = self._org()
        self._warm(org)
        self.sync_rules.side_effect = RuntimeError("SF unreachable")

        with patch("quopilot.server.sync.cache.release_cooldown",
                   side_effect=RuntimeError("redis is gone")):
            r = self._resync(org)

        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json(), {
            "status": "sync_failed",
            "synced_objects": [],
            "failed_objects": ["Account", "SBQQ__Quote__c"],
            "next_available_in": 0,
        })

    def test_redis_backend_outage_degrades_to_per_worker_limiting(self):
        # Under the redis backend with Redis unreachable, acquire_cooldown must
        # fall through to the in-process marker: the request still succeeds and
        # the limit still holds (per worker) rather than disappearing.
        from quopilot.storage import cache

        org = self._org()
        self._warm(org)

        # The outage flips cache's process-global health flag; restore it so this
        # test can't leave a 30s "Redis is down" window across the rest of the
        # suite (tests/test_cache_redis_fallback.py asserts on that flag).
        def _restore_redis_health():
            cache._redis_healthy = True
            cache._redis_down_since = 0.0
        self.addCleanup(_restore_redis_health)

        with patch.object(cache, "_BACKEND", "redis"), \
             patch.object(cache, "_get_redis", side_effect=OSError("connection refused")):
            first = self._resync(org)
            second = self._resync(org)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.get_json()["status"], "synced")
        self.assertEqual(second.status_code, 429)


class CooldownPrimitiveTests(unittest.TestCase):
    """Direct cover for the storage primitive, independent of the endpoint."""

    def test_acquire_then_release_re_allows_immediately(self):
        from quopilot.storage import cache

        org = "00Dcooldown_primitive"
        acquired, remaining = cache.acquire_cooldown("resync", org, 300)
        self.assertTrue(acquired)
        self.assertEqual(remaining, 300)

        blocked, retry_after = cache.acquire_cooldown("resync", org, 300)
        self.assertFalse(blocked)
        self.assertGreaterEqual(retry_after, 1)

        cache.release_cooldown("resync", org)
        self.assertTrue(cache.acquire_cooldown("resync", org, 300)[0])

    def test_a_falsy_org_raises_like_every_other_cache_access(self):
        from quopilot.storage import cache

        with self.assertRaises(ValueError):
            cache.acquire_cooldown("resync", None, 300)


if __name__ == "__main__":
    unittest.main()
