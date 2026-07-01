"""Redis is a degrade-to-memory cache, not a single point of failure.

These tests pin the availability fix in storage/cache.py: when the Redis
backend is selected but Redis raises (connection refused, timeout, etc.),
every public cache op must transparently fall through to the in-memory
backend instead of propagating the exception out to the request (a 500).

The contract being protected:
  - load_* degrades to the memory backend and returns correct data.
  - store_* degrades to the memory backend, so the post-sync reload reads
    back what was just synced from Salesforce (a read-only fallback would
    force every request to re-sync and the writes would still raise).
  - A mid-sequence store failure (validation rules do 5 SETs) is best-effort:
    fall through to the memory store so the worker ends with a consistent copy.
  - The outage is logged ONCE, not once per call, and a dead Redis is not
    hammered on every request (health flag + periodic re-probe).

The 5-minute in-process L1 cache sits in front of Redis for validation rules
and field metadata, so it can MASK an outage on a warm worker; every test
clears L1 in setUp and the product/pricing/LLM facets (which have no L1) are
exercised directly.
"""

import time
import unittest
from unittest.mock import patch

import redis

from quopilot.storage import cache


class _WorkingRedis:
    """Minimal in-memory stand-in for a healthy Redis client."""

    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ex=None):
        self.store[key] = value

    def keys(self, pattern):
        prefix = pattern.rstrip("*")
        return [k for k in self.store if k.startswith(prefix)]


class _DeadRedis:
    """Every op raises a redis ConnectionError, like an unreachable server."""

    def get(self, key):
        raise redis.ConnectionError("connection refused")

    def set(self, key, value, ex=None):
        raise redis.ConnectionError("connection refused")

    def keys(self, pattern):
        raise redis.ConnectionError("connection refused")


class _FlakyRedis(_WorkingRedis):
    """Healthy except it raises on the Nth set() call, to exercise a
    mid-sequence store_validation_rules failure (it issues 5 SETs)."""

    def __init__(self, fail_on_set_call):
        super().__init__()
        self._set_calls = 0
        self._fail_on = fail_on_set_call

    def set(self, key, value, ex=None):
        self._set_calls += 1
        if self._set_calls == self._fail_on:
            raise redis.TimeoutError("timed out mid-sequence")
        super().set(key, value, ex=ex)


class RedisFallbackTestBase(unittest.TestCase):
    def setUp(self):
        # Pretend the redis backend is configured for the duration of the test.
        self._backend_patch = patch.object(cache, "_BACKEND", "redis")
        self._backend_patch.start()
        # Reset all module-global state so tests don't leak into each other.
        cache._mem.clear()
        cache._mem_ts.clear()
        cache._l1.clear()
        cache._l1_ts.clear()
        cache._redis_client = None
        cache._redis_healthy = True
        cache._redis_down_since = 0.0

    def tearDown(self):
        self._backend_patch.stop()
        cache._redis_client = None
        cache._redis_healthy = True

    def _use(self, client):
        cache._redis_client = client


class LoadDegradesToMemory(RedisFallbackTestBase):
    def test_store_then_load_roundtrips_through_memory_when_redis_dead(self):
        """The canonical outage: sync writes (store_*) and the immediate
        reload (load_*) both happen while Redis is down. Both must degrade to
        memory and the data must survive the round-trip."""
        self._use(_DeadRedis())
        rules = [{"rule_id": "1", "name": "R1"}, {"rule_id": "2", "name": "R2"}]

        # store_* must not raise even though every SET fails.
        cache.store_product_rules(rules, org_id="org1")
        # load_* must not raise and must return what was just stored.
        loaded = cache.load_product_rules(org_id="org1")

        self.assertEqual(loaded, rules)

    def test_pricing_rules_degrade(self):
        self._use(_DeadRedis())
        rules = [{"rule_id": "p1", "name": "P1"}]
        cache.store_pricing_rules(rules, org_id="org1")
        self.assertEqual(cache.load_pricing_rules(org_id="org1"), rules)

    def test_field_metadata_and_types_degrade(self):
        self._use(_DeadRedis())
        cache.store_field_metadata("SBQQ__Quote__c", {"List Price": "ListPrice__c"}, org_id="o")
        cache.store_field_types("SBQQ__Quote__c", {"ListPrice__c": "currency"}, org_id="o")
        self.assertEqual(
            cache.load_field_metadata("SBQQ__Quote__c", org_id="o"),
            {"List Price": "ListPrice__c"},
        )
        self.assertEqual(
            cache.load_field_types("SBQQ__Quote__c", org_id="o"),
            {"ListPrice__c": "currency"},
        )

    def test_llm_explanation_load_returns_none_not_raise(self):
        """Memory backend has no LLM cache; degraded load returns None (the
        in-process L1 in formula.py covers the warm path) and never raises."""
        self._use(_DeadRedis())
        # store is a no-op on memory; must not raise.
        cache.store_llm_explanation("k", {"description": "d"}, org_id="o")
        self.assertIsNone(cache.load_llm_explanation("k", org_id="o"))


class StorePartialFailure(RedisFallbackTestBase):
    def test_validation_rules_midsequence_failure_falls_to_memory(self):
        """store_validation_rules issues 5 sequential SETs. A failure on the
        3rd must be treated as best-effort: fall through to the memory store
        so a subsequent load reads back a consistent copy."""
        self._use(_FlakyRedis(fail_on_set_call=3))
        rules = [
            {"name": "R1", "error_message": "msg1", "formula": "x", "prior_fields": [], "formula_fields": ["A__c"], "global_refs": []},
            {"name": "R2", "error_message": "msg2", "formula": "y", "prior_fields": ["B__c"], "formula_fields": ["B__c"], "global_refs": []},
        ]
        cache.store_validation_rules("SBQQ__Quote__c", rules, org_id="o")

        # Redis is now marked down; load skips it and serves from memory.
        loaded = cache.load_validation_rules("SBQQ__Quote__c", org_id="o")
        self.assertEqual({r["name"] for r in loaded}, {"R1", "R2"})
        # The derived indexes built by the memory store must also be present.
        self.assertEqual(cache.load_formula_field_index("SBQQ__Quote__c", org_id="o"), ["A__c", "B__c"])
        self.assertEqual(cache.load_prior_field_index("SBQQ__Quote__c", org_id="o"), ["B__c"])


class HealthyPathUnchanged(RedisFallbackTestBase):
    def test_redis_used_and_memory_untouched_when_healthy(self):
        client = _WorkingRedis()
        self._use(client)
        rules = [{"rule_id": "1", "name": "R1"}]
        cache.store_product_rules(rules, org_id="org1")
        # It went to Redis, not the in-memory dict.
        self.assertTrue(client.store)
        self.assertNotIn("org1", cache._mem)
        self.assertEqual(cache.load_product_rules(org_id="org1"), rules)
        self.assertTrue(cache._redis_healthy)


class OutageLoggingAndReprobe(RedisFallbackTestBase):
    def test_outage_logged_once_across_many_calls(self):
        self._use(_DeadRedis())
        with self.assertLogs("quopilot.storage.cache", level="WARNING") as cm:
            for _ in range(10):
                cache.load_product_rules(org_id="o")
                cache.store_product_rules([], org_id="o")
        degrade_lines = [m for m in cm.output if "degrading to in-memory" in m]
        self.assertEqual(len(degrade_lines), 1, cm.output)

    def test_dead_redis_not_hammered_within_retry_window(self):
        """Once down, Redis ops are skipped (served from memory) until the
        re-probe interval elapses, so a dead server isn't hit every request."""
        dead = _DeadRedis()
        call_count = {"n": 0}
        orig_get = dead.get

        def counting_get(key):
            call_count["n"] += 1
            return orig_get(key)

        dead.get = counting_get
        self._use(dead)

        cache.load_product_rules(org_id="o")   # first probe -> fails -> marks down
        self.assertEqual(call_count["n"], 1)
        for _ in range(5):
            cache.load_product_rules(org_id="o")
        # Still 1: subsequent calls short-circuit to memory without touching redis.
        self.assertEqual(call_count["n"], 1)

    def test_reprobe_recovers_after_interval(self):
        # Mark redis down, with the down-timestamp pushed past the retry window.
        cache._redis_healthy = False
        cache._redis_down_since = time.time() - (cache._REDIS_RETRY_INTERVAL + 1)
        client = _WorkingRedis()
        client.set("o:product_rules", '[{"rule_id": "1", "name": "R1"}]')
        self._use(client)

        with self.assertLogs("quopilot.storage.cache", level="WARNING") as cm:
            loaded = cache.load_product_rules(org_id="o")

        self.assertEqual(loaded, [{"rule_id": "1", "name": "R1"}])
        self.assertTrue(cache._redis_healthy)
        self.assertTrue(any("recovered" in m for m in cm.output), cm.output)

    def test_l1_hit_during_outage_does_not_falsely_recover(self):
        """During an outage the in-process L1 can serve validation_rules without
        touching Redis. A load served entirely from L1 must NOT mark Redis
        healthy or log a (false) recovery, even after the re-probe window."""
        cache._redis_healthy = False
        cache._redis_down_since = time.time() - (cache._REDIS_RETRY_INTERVAL + 1)
        cache._l1[("validation_rules_by_name", "o", "SBQQ__Quote__c")] = {
            "R1": {"name": "R1"},
        }
        cache._l1_ts[("validation_rules_by_name", "o", "SBQQ__Quote__c")] = time.time()
        # No client set: any actual Redis contact would raise AttributeError.
        self._use(_DeadRedis())

        with self.assertLogs("quopilot.storage.cache", level="WARNING") as cm:
            loaded = cache.load_validation_rules("SBQQ__Quote__c", org_id="o")
            cache.log.warning("sentinel")  # ensure assertLogs has at least one record

        self.assertEqual(loaded, [{"name": "R1"}])
        self.assertFalse(cache._redis_healthy)
        self.assertFalse(any("recovered" in m for m in cm.output), cm.output)


if __name__ == "__main__":
    unittest.main()
