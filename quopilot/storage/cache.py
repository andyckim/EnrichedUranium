"""
Caching layer for Salesforce rules and field metadata.

Three backends, selected by CACHE_BACKEND in .env:
  - "memory" (default): In-process Python dicts with configurable TTL.
    Rules never touch disk — ideal for clients with data residency concerns.
  - "mongodb": Persisted in MongoDB collections. Survives restarts but
    stores rule data in the database.
  - "redis": Shared across workers, supports tenant-namespaced keys.

Redis is an optimization, not a source of truth. If Redis is unavailable,
every Redis op transparently degrades to the in-memory backend (see
_try_redis): the service stays up - slower, per-worker, lazy-syncing from
Salesforce, and TTL-bounded - instead of returning 500s. Losing Redis is a
performance event, never an outage.

All backends expose the same interface. Every public function requires an
org_id for multi-tenant isolation. A real org is mandatory: the retired
single-org/_global fallback silently read the wrong (or an empty) namespace,
which was the confirmed false-negative root cause, so a falsy org_id now raises
at the cache boundary (_ns) rather than resolving to a shared drawer.
"""

import json
import logging
import math
import threading
import time
from datetime import datetime, timezone

from quopilot import config

log = logging.getLogger("quopilot.storage.cache")

_BACKEND = getattr(config, "CACHE_BACKEND", "memory")
_TTL = int(getattr(config, "CACHE_TTL", "3600"))

# LLM explanations get their own TTL because the inputs (rule formula + record
# field values) are stable for much longer than rule metadata. Re-paying the
# Haiku call every hour would defeat the cache.
_LLM_EXPLAIN_TTL = 30 * 24 * 60 * 60  # 30 days


def _ns(org_id):
    """Resolve an org_id to its cache namespace.

    A real org is strictly required. The single-org/_global fallback has been
    retired: silently mapping a falsy org_id to a shared `_global` drawer let an
    authenticated request read the wrong (or an empty) namespace - the confirmed
    false-negative root cause. A falsy org_id at this boundary is a programming
    error and fails loud rather than degrading into cross-tenant/empty reads.
    """
    if not org_id:
        raise ValueError(
            "cache access requires a real org_id; the _global fallback was "
            "retired with the single-org service-JWT mode"
        )
    return org_id


# ── In-memory backend ──

_lock = threading.Lock()
_mem: dict[str, dict] = {}   # namespace -> {"product_rules": [], "validation_rules_by_name": {}, "rule_message_index": {}, "prior_field_index": {}, "field_metadata": {}}
_mem_ts: dict[str, object] = {}  # cache key -> datetime


def _ensure_ns(ns):
    if ns not in _mem:
        _mem[ns] = {
            "product_rules": [],
            "pricing_rules": [],
            "validation_rules_by_name": {},
            "rule_message_index": {},
            "prior_field_index": {},
            "formula_field_index": {},
            "global_ref_index": {},
            "field_metadata": {},
            "field_types": {},
        }


def _touch(key):
    _mem_ts[key] = datetime.now(timezone.utc)


def _is_fresh(key):
    ts = _mem_ts.get(key)
    if not ts:
        return False
    return (datetime.now(timezone.utc) - ts).total_seconds() < _TTL


# ── Redis helpers ──

_redis_client = None
_redis_contact = threading.local()

# Bound how long a Redis op may block before degrading to memory. Without these,
# a black-holed/partitioned host hangs the request thread for the OS TCP timeout
# (tens of seconds) before _try_redis can catch the failure, which the re-probe
# bursts then amplify. Defaults are generous for a healthy same-host/LAN Redis
# (sub-ms) but small enough to fail fast into the memory fallback.
_REDIS_SOCKET_CONNECT_TIMEOUT = float(
    getattr(config, "REDIS_SOCKET_CONNECT_TIMEOUT", 1.0)
)
_REDIS_SOCKET_TIMEOUT = float(getattr(config, "REDIS_SOCKET_TIMEOUT", 2.0))


def _get_redis():
    global _redis_client
    _redis_contact.reached = True
    if _redis_client is None:
        import redis
        log.info("Connecting to Redis at %s", config.REDIS_URL)
        _redis_client = redis.from_url(
            config.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=_REDIS_SOCKET_CONNECT_TIMEOUT,
            socket_timeout=_REDIS_SOCKET_TIMEOUT,
        )
    return _redis_client


def _redis_key(org_id, *parts):
    return ":".join([_ns(org_id)] + list(parts))


# ── Redis availability / degrade-to-memory ──
# Redis is a shared-cache optimization, not a source of truth: the in-memory
# backend below can serve every request (lazy-syncing from Salesforce, TTL-
# bounded). So a Redis outage must never 500 the request path. Every Redis op
# is routed through _try_redis: on ANY redis failure (connection/timeout/etc.)
# the public function falls through to its in-memory code path. We track a
# single health flag so a dead Redis is logged ONCE per outage and re-probed
# at most once per _REDIS_RETRY_INTERVAL, instead of hammered on every request.

_REDIS_RETRY_INTERVAL = 30  # seconds between re-probes while Redis is down
_redis_healthy = True
_redis_down_since = 0.0
_redis_health_lock = threading.Lock()
_redis_exc_types = None


def _redis_errors():
    """Exception types that mean 'Redis is unavailable, degrade to memory'.
    Imported lazily because redis is only a dependency under the redis backend."""
    global _redis_exc_types
    if _redis_exc_types is None:
        try:
            import redis
            _redis_exc_types = (redis.RedisError, OSError)
        except ImportError:
            _redis_exc_types = (OSError,)
    return _redis_exc_types


def _redis_should_try():
    """True if we should attempt a Redis op now. While Redis is marked down we
    skip it entirely (serving from memory) until _REDIS_RETRY_INTERVAL has
    elapsed, after which every op may attempt Redis again until one fails and
    re-marks it down. The simple health flag has no single-flight, so a sustained
    outage lets a burst of ops through (each paying a connection/timeout) at the
    start of each retry window."""
    if _redis_healthy:
        return True
    return (time.time() - _redis_down_since) >= _REDIS_RETRY_INTERVAL


def _mark_redis_down(exc):
    global _redis_healthy, _redis_down_since
    with _redis_health_lock:
        was_healthy = _redis_healthy
        _redis_healthy = False
        _redis_down_since = time.time()
    if was_healthy:
        log.warning(
            "Redis unavailable (%s); degrading to in-memory cache backend. "
            "Service stays up but each worker lazy-syncs from Salesforce and is "
            "TTL-bounded. Re-probing at most every %ds.",
            exc, _REDIS_RETRY_INTERVAL,
        )


def _mark_redis_up():
    global _redis_healthy
    if _redis_healthy:
        return
    with _redis_health_lock:
        recovered = not _redis_healthy
        _redis_healthy = True
    if recovered:
        log.warning("Redis recovered; resuming Redis cache backend.")


def _try_redis(fn, *args):
    """Run a Redis backend op, degrading to memory on failure.

    Returns (ok, result). ok=True means the Redis op succeeded and `result` is
    its return value; ok=False means Redis was skipped/failed and the caller
    must fall through to its in-memory code path. Never raises a Redis error."""
    if not _redis_should_try():
        return (False, None)
    _redis_contact.reached = False
    try:
        result = fn(*args)
        if _redis_contact.reached:
            _mark_redis_up()
        return (True, result)
    except _redis_errors() as exc:
        _mark_redis_down(exc)
        return (False, None)


# ── L1 in-process cache (Redis backend only) ──
# Eliminates Redis round-trips for stable metadata (field maps, validation rules).
# Sits in front of Redis: hit → return immediately, miss → fetch Redis + populate.
# Evicted explicitly on store so syncs propagate without waiting for TTL.

_L1_TTL = 300  # 5 minutes
_l1_lock = threading.Lock()
_l1: dict = {}
_l1_ts: dict = {}


def _l1_get(key):
    with _l1_lock:
        ts = _l1_ts.get(key)
        if ts and (time.time() - ts) < _L1_TTL:
            return _l1.get(key)
    return None


def _l1_set(key, value):
    with _l1_lock:
        _l1[key] = value
        _l1_ts[key] = time.time()


def _l1_evict(*keys):
    with _l1_lock:
        for key in keys:
            _l1.pop(key, None)
            _l1_ts.pop(key, None)


# ── Per-org cooldown markers ──
# A TTL-bounded "this org already did X recently" flag, used to rate-limit
# user-initiated actions (today: POST /api/resync). It lives here rather than in
# its own module because this is where the shared store already is: the Redis
# client, the org namespacing (_ns), and the degrade-to-memory machinery
# (_try_redis) are all reused verbatim, so a Redis outage downgrades a
# cross-worker limit to a per-worker one instead of failing the request.
#
# Redis is the shared path (SET NX EX = atomically claim, so two gunicorn
# workers can't both pass the gate); the in-process dict is the fallback and the
# only path under the memory/mongodb backends.

_cooldowns: dict[str, float] = {}  # cooldown key -> monotonic deadline
_cooldown_lock = threading.Lock()


def _cooldown_key(name, org_id):
    return _redis_key(org_id, "cooldown", name)


def acquire_cooldown(name, org_id, ttl_seconds):
    """Atomically claim the `name` cooldown slot for an org.

    Returns (acquired, next_available_in). acquired=True means the caller now
    holds the slot for ttl_seconds and may do the work; False means someone
    already holds it and next_available_in is the whole seconds remaining
    (always >= 1, so a caller never renders a "retry in 0s").

    Never raises a Redis error - on a Redis failure the claim degrades to this
    worker's in-process marker (see _try_redis).
    """
    key = _cooldown_key(name, org_id)
    if _BACKEND == "redis":
        ok, result = _try_redis(_redis_acquire_cooldown, key, ttl_seconds)
        if ok:
            return result
        # Redis down: fall through to the per-worker in-memory marker.
    now = time.monotonic()
    with _cooldown_lock:
        deadline = _cooldowns.get(key, 0.0)
        if deadline > now:
            return (False, max(1, math.ceil(deadline - now)))
        _cooldowns[key] = now + ttl_seconds
        return (True, ttl_seconds)


def release_cooldown(name, org_id):
    """Drop a cooldown slot claimed by acquire_cooldown, re-allowing the action
    immediately. Used when the work the slot was claimed for FAILED, so a failure
    doesn't cost the caller a full window.

    Attempts BOTH stores: if Redis was down at acquire time the marker lives in
    memory, and Redis may have recovered by now - popping only the store the
    current backend prefers would leave the other one armed.

    BEST-EFFORT on the Redis side: the delete goes through _try_redis, which
    skips Redis entirely while it is marked down (30s re-probe window) and
    swallows a failed delete. So a marker written to a healthy Redis and released
    during an outage survives for its full TTL, and the caller's "retry now" is
    an estimate - the next attempt may still be rate limited. The in-process
    marker is always cleared.
    """
    key = _cooldown_key(name, org_id)
    if _BACKEND == "redis":
        _try_redis(_redis_release_cooldown, key)
    with _cooldown_lock:
        _cooldowns.pop(key, None)


# ── Product rules ──

def store_product_rules(rules, org_id):
    """Replace all cached product rules."""
    ns = _ns(org_id)
    log.debug("Storing %d product rule(s) [backend=%s, ns=%s]", len(rules), _BACKEND, ns)
    if _BACKEND == "mongodb":
        return _mongo_store_product_rules(rules)
    if _BACKEND == "redis":
        if _try_redis(_redis_store_product_rules, rules, org_id)[0]:
            return
        # Redis down: fall through to in-memory store so the worker keeps a
        # consistent copy and the post-sync reload reads it back.
    with _lock:
        _ensure_ns(ns)
        _mem[ns]["product_rules"] = list(rules)
        _touch(f"{ns}:product_rules")


def load_product_rules(org_id):
    """Return all cached product rules, or empty list if cache is cold/expired."""
    ns = _ns(org_id)
    if _BACKEND == "mongodb":
        rules = _mongo_load_product_rules()
        log.debug("Loaded %d product rule(s) from MongoDB", len(rules))
        return rules
    if _BACKEND == "redis":
        ok, rules = _try_redis(_redis_load_product_rules, org_id)
        if ok:
            log.debug("Loaded %d product rule(s) from Redis [ns=%s]", len(rules), ns)
            return rules
        # Redis down: fall through to in-memory backend.
    with _lock:
        _ensure_ns(ns)
        if not _is_fresh(f"{ns}:product_rules"):
            log.debug("Product rule cache expired or empty [ns=%s]", ns)
            return []
        rules = list(_mem[ns]["product_rules"])
        log.debug("Loaded %d product rule(s) from memory [ns=%s]", len(rules), ns)
        return rules


# ── Pricing rules ──

def store_pricing_rules(rules, org_id):
    """Replace all cached pricing rules. Mirrors store_product_rules — full
    replace on every sync, since we re-fetch the complete set."""
    ns = _ns(org_id)
    log.debug("Storing %d pricing rule(s) [backend=%s, ns=%s]", len(rules), _BACKEND, ns)
    if _BACKEND == "mongodb":
        return _mongo_store_pricing_rules(rules)
    if _BACKEND == "redis":
        if _try_redis(_redis_store_pricing_rules, rules, org_id)[0]:
            return
        # Redis down: fall through to in-memory store.
    with _lock:
        _ensure_ns(ns)
        _mem[ns]["pricing_rules"] = list(rules)
        _touch(f"{ns}:pricing_rules")


def load_pricing_rules(org_id):
    """Return all cached pricing rules, or empty list if cache is cold/expired."""
    ns = _ns(org_id)
    if _BACKEND == "mongodb":
        rules = _mongo_load_pricing_rules()
        log.debug("Loaded %d pricing rule(s) from MongoDB", len(rules))
        return rules
    if _BACKEND == "redis":
        ok, rules = _try_redis(_redis_load_pricing_rules, org_id)
        if ok:
            log.debug("Loaded %d pricing rule(s) from Redis [ns=%s]", len(rules), ns)
            return rules
        # Redis down: fall through to in-memory backend.
    with _lock:
        _ensure_ns(ns)
        if not _is_fresh(f"{ns}:pricing_rules"):
            log.debug("Pricing rule cache expired or empty [ns=%s]", ns)
            return []
        rules = list(_mem[ns]["pricing_rules"])
        log.debug("Loaded %d pricing rule(s) from memory [ns=%s]", len(rules), ns)
        return rules


# ── Validation rules ──

def store_validation_rules(object_type, rules, org_id):
    """Replace cached validation rules for an object type."""
    ns = _ns(org_id)
    log.debug("Storing %d validation rule(s) for %s [backend=%s, ns=%s]", len(rules), object_type, _BACKEND, ns)
    if _BACKEND == "mongodb":
        return _mongo_store_validation_rules(object_type, rules)
    if _BACKEND == "redis":
        # _redis_store_validation_rules does 5 sequential SETs; a mid-sequence
        # failure is treated as best-effort and falls through to the in-memory
        # store so the worker ends with a consistent copy.
        if _try_redis(_redis_store_validation_rules, object_type, rules, org_id)[0]:
            return
    with _lock:
        _ensure_ns(ns)
        _mem[ns]["validation_rules_by_name"][object_type] = {r["name"]: r for r in rules if r.get("name")}
        index = {}
        prior_fields_union = set()
        formula_fields_union = set()
        global_refs_union = set()
        for r in rules:
            msg = r.get("error_message", "")
            if msg and r.get("name"):
                index.setdefault(msg, []).append(r["name"])
            prior_fields_union |= set(r.get("prior_fields") or [])
            formula_fields_union |= set(r.get("formula_fields") or [])
            global_refs_union |= set(r.get("global_refs") or [])
        _mem[ns]["rule_message_index"][object_type] = index
        _mem[ns]["prior_field_index"][object_type] = sorted(prior_fields_union)
        _mem[ns]["formula_field_index"][object_type] = sorted(formula_fields_union)
        _mem[ns]["global_ref_index"][object_type] = sorted(global_refs_union)
        _touch(f"{ns}:validation_rules_by_name:{object_type}")


def load_validation_rules(object_type, org_id):
    """Return cached validation rules for an object type, or empty list."""
    ns = _ns(org_id)
    if _BACKEND == "mongodb":
        rules = _mongo_load_validation_rules(object_type)
        log.debug("Loaded %d validation rule(s) for %s from MongoDB", len(rules), object_type)
        return rules
    if _BACKEND == "redis":
        ok, rules = _try_redis(_redis_load_validation_rules, object_type, org_id)
        if ok:
            log.debug("Loaded %d validation rule(s) for %s from Redis [ns=%s]", len(rules), object_type, ns)
            return rules
        # Redis down: fall through to in-memory backend.
    with _lock:
        _ensure_ns(ns)
        if not _is_fresh(f"{ns}:validation_rules_by_name:{object_type}"):
            log.debug("Validation rule cache expired or empty for %s [ns=%s]", object_type, ns)
            return []
        rules = list(_mem[ns]["validation_rules_by_name"].get(object_type, {}).values())
        log.debug("Loaded %d validation rule(s) for %s from memory [ns=%s]", len(rules), object_type, ns)
        return rules


def load_rules_by_messages(object_type, messages, org_id):
    """Return cached validation rules whose error_message matches any of the given messages.

    Uses a pre-built message→name index at lookup time so no rule scanning is needed.
    Returns empty list if no rules match (caller should fall back to all rules).
    """
    if not messages:
        return []
    ns = _ns(org_id)
    if _BACKEND == "mongodb":
        rules = _mongo_load_rules_by_messages(object_type, messages)
        log.debug("Message-matched %d rule(s) for %s from MongoDB", len(rules), object_type)
        return rules
    if _BACKEND == "redis":
        ok, rules = _try_redis(_redis_load_rules_by_messages, object_type, messages, org_id)
        if ok:
            log.debug("Message-matched %d rule(s) for %s from Redis [ns=%s]", len(rules), object_type, ns)
            return rules
        # Redis down: fall through to in-memory backend.
    with _lock:
        _ensure_ns(ns)
        if not _is_fresh(f"{ns}:validation_rules_by_name:{object_type}"):
            return []
        index = _mem[ns]["rule_message_index"].get(object_type, {})
        by_name = _mem[ns]["validation_rules_by_name"].get(object_type, {})
        matched = []
        seen = set()
        for msg in messages:
            for name in index.get(msg, []):
                if name not in seen and name in by_name:
                    matched.append(by_name[name])
                    seen.add(name)
        log.debug("Message-matched %d rule(s) for %s from memory [ns=%s]", len(matched), object_type, ns)
        return matched


def load_prior_field_index(object_type, org_id):
    """Return the union of fields referenced by PRIORVALUE/ISCHANGED across all rules
    for this object type. Empty list if no rules need prior values.

    Built at sync time so request-time prior-value fetches don't require iterating rules.
    """
    ns = _ns(org_id)
    if _BACKEND == "mongodb":
        fields = _mongo_load_prior_field_index(object_type)
        log.debug("Prior field index for %s from MongoDB: %s", object_type, fields)
        return fields
    if _BACKEND == "redis":
        ok, fields = _try_redis(_redis_load_prior_field_index, object_type, org_id)
        if ok:
            log.debug("Prior field index for %s from Redis [ns=%s]: %s", object_type, ns, fields)
            return fields
        # Redis down: fall through to in-memory backend.
    with _lock:
        _ensure_ns(ns)
        if not _is_fresh(f"{ns}:validation_rules_by_name:{object_type}"):
            return []
        return list(_mem[ns]["prior_field_index"].get(object_type, []))


def load_formula_field_index(object_type, org_id):
    """Return the union of EVERY field API name referenced by any rule's formula
    for this object type. Used to hydrate fields the page-scraped payload may be
    missing (off-layout fields, hidden sections) before evaluation.

    Built at sync time so request-time hydration doesn't require iterating rules.
    """
    ns = _ns(org_id)
    if _BACKEND == "mongodb":
        fields = _mongo_load_formula_field_index(object_type)
        log.debug("Formula field index for %s from MongoDB: %d field(s)", object_type, len(fields))
        return fields
    if _BACKEND == "redis":
        ok, fields = _try_redis(_redis_load_formula_field_index, object_type, org_id)
        if ok:
            log.debug("Formula field index for %s from Redis [ns=%s]: %d field(s)", object_type, ns, len(fields))
            return fields
        # Redis down: fall through to in-memory backend.
    with _lock:
        _ensure_ns(ns)
        if not _is_fresh(f"{ns}:validation_rules_by_name:{object_type}"):
            return []
        return list(_mem[ns]["formula_field_index"].get(object_type, []))


def load_global_ref_index(object_type, org_id):
    """Return the union of every $-reference path referenced by any rule's
    formula for this object type, as dotted SF notation
    (e.g. "Setup.Bypass__c.Bypass_Validation__c", "User.ProfileId").

    Built at sync time so request-time hydration (Phase 3) doesn't need to
    re-parse rules to learn what $Setup / $User / $Permission / etc. values
    must be fetched. Family-aware slicing (SOQL vs auth-session) is the
    hydrator's responsibility, not the cache's — this index is intentionally
    flat. Empty list when nothing needs hydration."""
    ns = _ns(org_id)
    if _BACKEND == "mongodb":
        refs = _mongo_load_global_ref_index(object_type)
        log.debug("Global-ref index for %s from MongoDB: %d ref(s)", object_type, len(refs))
        return refs
    if _BACKEND == "redis":
        ok, refs = _try_redis(_redis_load_global_ref_index, object_type, org_id)
        if ok:
            log.debug("Global-ref index for %s from Redis [ns=%s]: %d ref(s)", object_type, ns, len(refs))
            return refs
        # Redis down: fall through to in-memory backend.
    with _lock:
        _ensure_ns(ns)
        if not _is_fresh(f"{ns}:validation_rules_by_name:{object_type}"):
            return []
        return list(_mem[ns]["global_ref_index"].get(object_type, []))


# ── Field metadata ──

def store_field_metadata(object_type, label_to_api, org_id):
    """Replace cached field metadata (label -> API name map) for an object type."""
    ns = _ns(org_id)
    log.debug("Storing %d field metadata entries for %s [backend=%s, ns=%s]", len(label_to_api), object_type, _BACKEND, ns)
    if _BACKEND == "mongodb":
        return _mongo_store_field_metadata(object_type, label_to_api)
    if _BACKEND == "redis":
        if _try_redis(_redis_store_field_metadata, object_type, label_to_api, org_id)[0]:
            return
        # Redis down: fall through to in-memory store.
    with _lock:
        _ensure_ns(ns)
        _mem[ns]["field_metadata"][object_type] = dict(label_to_api)
        _touch(f"{ns}:field_metadata:{object_type}")


def load_field_metadata(object_type, org_id):
    """Return cached label -> API name map for an object type, or empty dict."""
    ns = _ns(org_id)
    if _BACKEND == "mongodb":
        meta = _mongo_load_field_metadata(object_type)
        log.debug("Loaded %d field metadata entries for %s from MongoDB", len(meta), object_type)
        return meta
    if _BACKEND == "redis":
        ok, meta = _try_redis(_redis_load_field_metadata, object_type, org_id)
        if ok:
            log.debug("Loaded %d field metadata entries for %s from Redis [ns=%s]", len(meta), object_type, ns)
            return meta
        # Redis down: fall through to in-memory backend.
    with _lock:
        _ensure_ns(ns)
        if not _is_fresh(f"{ns}:field_metadata:{object_type}"):
            log.debug("Field metadata cache expired or empty for %s [ns=%s]", object_type, ns)
            return {}
        meta = dict(_mem[ns]["field_metadata"].get(object_type, {}))
        log.debug("Loaded %d field metadata entries for %s from memory [ns=%s]", len(meta), object_type, ns)
        return meta


def store_field_types(object_type, api_to_type, org_id):
    """Replace cached field-type map (api_name -> Describe `type`) for an object type.

    Used by the evaluator's ingress coercion to decide which empty fields
    should be treated as "" (text-family) vs null (numeric, date, etc.) so
    formula evaluation matches Salesforce's type-driven semantics.
    """
    ns = _ns(org_id)
    log.debug("Storing %d field type entries for %s [backend=%s, ns=%s]", len(api_to_type), object_type, _BACKEND, ns)
    if _BACKEND == "mongodb":
        return _mongo_store_field_types(object_type, api_to_type)
    if _BACKEND == "redis":
        if _try_redis(_redis_store_field_types, object_type, api_to_type, org_id)[0]:
            return
        # Redis down: fall through to in-memory store.
    with _lock:
        _ensure_ns(ns)
        _mem[ns]["field_types"][object_type] = dict(api_to_type)
        _touch(f"{ns}:field_types:{object_type}")


def load_field_types(object_type, org_id):
    """Return cached api_name -> Describe `type` map for an object type, or empty dict."""
    ns = _ns(org_id)
    if _BACKEND == "mongodb":
        return _mongo_load_field_types(object_type)
    if _BACKEND == "redis":
        ok, types = _try_redis(_redis_load_field_types, object_type, org_id)
        if ok:
            return types
        # Redis down: fall through to in-memory backend.
    with _lock:
        _ensure_ns(ns)
        if not _is_fresh(f"{ns}:field_types:{object_type}"):
            return {}
        return dict(_mem[ns]["field_types"].get(object_type, {}))


def get_cached_object_types(org_id):
    """Return list of object types that have cached field metadata."""
    ns = _ns(org_id)
    if _BACKEND == "mongodb":
        types = _mongo_get_cached_object_types()
        log.debug("Cached object types (MongoDB): %s", types)
        return types
    if _BACKEND == "redis":
        ok, types = _try_redis(_redis_get_cached_object_types, org_id)
        if ok:
            log.debug("Cached object types (Redis, ns=%s): %s", ns, types)
            return types
        # Redis down: fall through to in-memory backend.
    with _lock:
        _ensure_ns(ns)
        types = [
            obj for obj in _mem[ns]["field_metadata"]
            if _is_fresh(f"{ns}:field_metadata:{obj}")
        ]
        log.debug("Cached object types (memory, ns=%s): %s", ns, types)
        return types


# ── LLM explanation cache (L2) ──
# Sits behind formula._llm_cache (the L1 in-process dict). The cache_key is
# already a content hash of (description + record field values) computed by the
# caller, so identical inputs across orgs would yield identical outputs — but
# we still namespace by org to keep Redis keys cleanly partitioned and to make
# per-org eviction possible later. Memory backend is a no-op: the in-process
# L1 dict in formula.py already covers that case.

def load_llm_explanation(cache_key, org_id):
    """Return cached LLM explanation dict {description, fix, target_field}, or None."""
    if _BACKEND == "redis":
        # On Redis failure, degrade to the memory backend's behavior (None);
        # formula.py's in-process L1 dict already covers the warm path.
        ok, explanation = _try_redis(_redis_load_llm_explanation, cache_key, org_id)
        return explanation if ok else None
    if _BACKEND == "mongodb":
        return _mongo_load_llm_explanation(cache_key, org_id)
    return None


def store_llm_explanation(cache_key, explanation, org_id):
    """Persist an LLM explanation by content-hash key. No-op on memory backend."""
    if _BACKEND == "redis":
        # On Redis failure, degrade to the memory backend's behavior (no-op).
        _try_redis(_redis_store_llm_explanation, cache_key, explanation, org_id)
        return
    if _BACKEND == "mongodb":
        return _mongo_store_llm_explanation(cache_key, explanation, org_id)


# ── Index setup ──

def ensure_product_indexes():
    """Create indexes for product rule storage. No-op for memory/redis backend."""
    if _BACKEND != "mongodb":
        return
    from quopilot.storage.db import get_product_rules
    coll = get_product_rules()
    coll.create_index("rule_id", unique=True)
    coll.create_index("error_message")
    log.debug("Ensured product_rules indexes")


def ensure_pricing_indexes():
    """Create indexes for pricing rule storage. No-op for memory/redis backend.
    Pricing rules are read in evaluation_order on every request, so indexing
    that ordering avoids a per-request sort over the whole collection."""
    if _BACKEND != "mongodb":
        return
    from quopilot.storage.db import get_pricing_rules
    coll = get_pricing_rules()
    coll.create_index("rule_id", unique=True)
    coll.create_index([("evaluation_order", 1), ("name", 1)])
    log.debug("Ensured pricing_rules indexes")


def ensure_validation_indexes():
    """Create indexes for validation rule and field metadata storage. No-op for memory/redis backend."""
    if _BACKEND != "mongodb":
        return
    from quopilot.storage.db import get_field_metadata, get_validation_rules
    get_validation_rules().create_index(
        [("object_type", 1), ("name", 1)], unique=True
    )
    get_field_metadata().create_index("object_type", unique=True)
    log.debug("Ensured validation_rules and field_metadata indexes")


def ensure_llm_explanation_indexes():
    """Create indexes for the llm_explanations collection. Mongo only — Redis
    handles TTL via the per-key `ex=` flag on SET."""
    if _BACKEND != "mongodb":
        return
    from quopilot.storage.db import get_llm_explanations
    coll = get_llm_explanations()
    coll.create_index("synced_at", expireAfterSeconds=_LLM_EXPLAIN_TTL)
    log.debug("Ensured llm_explanations indexes (TTL %ds)", _LLM_EXPLAIN_TTL)


# ── Redis backend implementations ──

def _redis_store_product_rules(rules, org_id):
    r = _get_redis()
    key = _redis_key(org_id, "product_rules")
    r.set(key, json.dumps(rules), ex=_TTL)


def _redis_load_product_rules(org_id):
    r = _get_redis()
    key = _redis_key(org_id, "product_rules")
    data = r.get(key)
    return json.loads(data) if data else []


def _redis_store_pricing_rules(rules, org_id):
    r = _get_redis()
    key = _redis_key(org_id, "pricing_rules")
    r.set(key, json.dumps(rules), ex=_TTL)


def _redis_load_pricing_rules(org_id):
    r = _get_redis()
    key = _redis_key(org_id, "pricing_rules")
    data = r.get(key)
    return json.loads(data) if data else []


def _redis_store_validation_rules(object_type, rules, org_id):
    _l1_evict(
        ("validation_rules_by_name", org_id, object_type),
        ("rule_message_index", org_id, object_type),
        ("prior_field_index", org_id, object_type),
        ("formula_field_index", org_id, object_type),
        ("global_ref_index", org_id, object_type),
    )
    r = _get_redis()
    by_name = {rule["name"]: rule for rule in rules if rule.get("name")}
    r.set(_redis_key(org_id, "validation_rules_by_name", object_type), json.dumps(by_name), ex=_TTL)
    index = {}
    prior_fields_union = set()
    formula_fields_union = set()
    global_refs_union = set()
    for rule in rules:
        msg = rule.get("error_message", "")
        if msg and rule.get("name"):
            index.setdefault(msg, []).append(rule["name"])
        prior_fields_union |= set(rule.get("prior_fields") or [])
        formula_fields_union |= set(rule.get("formula_fields") or [])
        global_refs_union |= set(rule.get("global_refs") or [])
    r.set(_redis_key(org_id, "rule_message_index", object_type), json.dumps(index), ex=_TTL)
    r.set(_redis_key(org_id, "prior_field_index", object_type), json.dumps(sorted(prior_fields_union)), ex=_TTL)
    r.set(_redis_key(org_id, "formula_field_index", object_type), json.dumps(sorted(formula_fields_union)), ex=_TTL)
    r.set(_redis_key(org_id, "global_ref_index", object_type), json.dumps(sorted(global_refs_union)), ex=_TTL)


def _redis_load_validation_rules(object_type, org_id):
    l1_key = ("validation_rules_by_name", org_id, object_type)
    cached = _l1_get(l1_key)
    if cached is not None:
        log.debug("L1 hit: validation_rules_by_name for %s (org=%s)", object_type, org_id or "global")
        return list(cached.values())
    r = _get_redis()
    data = r.get(_redis_key(org_id, "validation_rules_by_name", object_type))
    if not data:
        return []
    by_name = json.loads(data)
    _l1_set(l1_key, by_name)
    return list(by_name.values())


def _redis_load_rules_by_messages(object_type, messages, org_id):
    by_name_key = ("validation_rules_by_name", org_id, object_type)
    index_key = ("rule_message_index", org_id, object_type)
    cached_by_name = _l1_get(by_name_key)
    cached_index = _l1_get(index_key)
    if cached_by_name is not None and cached_index is not None:
        log.debug("L1 hit: rule_message_index for %s (org=%s)", object_type, org_id or "global")
    else:
        r = _get_redis()
        index_data = r.get(_redis_key(org_id, "rule_message_index", object_type))
        by_name_data = r.get(_redis_key(org_id, "validation_rules_by_name", object_type))
        if not index_data or not by_name_data:
            return []
        cached_index = json.loads(index_data)
        cached_by_name = json.loads(by_name_data)
        _l1_set(by_name_key, cached_by_name)
        _l1_set(index_key, cached_index)
    matched = []
    seen = set()
    for msg in messages:
        for name in cached_index.get(msg, []):
            if name not in seen and name in cached_by_name:
                matched.append(cached_by_name[name])
                seen.add(name)
    return matched


def _redis_load_prior_field_index(object_type, org_id):
    l1_key = ("prior_field_index", org_id, object_type)
    cached = _l1_get(l1_key)
    if cached is not None:
        log.debug("L1 hit: prior_field_index for %s (org=%s)", object_type, org_id or "global")
        return cached
    r = _get_redis()
    data = r.get(_redis_key(org_id, "prior_field_index", object_type))
    fields = json.loads(data) if data else []
    _l1_set(l1_key, fields)
    return fields


def _redis_load_formula_field_index(object_type, org_id):
    l1_key = ("formula_field_index", org_id, object_type)
    cached = _l1_get(l1_key)
    if cached is not None:
        log.debug("L1 hit: formula_field_index for %s (org=%s)", object_type, org_id or "global")
        return cached
    r = _get_redis()
    data = r.get(_redis_key(org_id, "formula_field_index", object_type))
    fields = json.loads(data) if data else []
    _l1_set(l1_key, fields)
    return fields


def _redis_load_global_ref_index(object_type, org_id):
    l1_key = ("global_ref_index", org_id, object_type)
    cached = _l1_get(l1_key)
    if cached is not None:
        log.debug("L1 hit: global_ref_index for %s (org=%s)", object_type, org_id or "global")
        return cached
    r = _get_redis()
    data = r.get(_redis_key(org_id, "global_ref_index", object_type))
    refs = json.loads(data) if data else []
    _l1_set(l1_key, refs)
    return refs


def _redis_store_field_metadata(object_type, label_to_api, org_id):
    _l1_evict(("field_metadata", org_id, object_type))
    r = _get_redis()
    r.set(_redis_key(org_id, "field_metadata", object_type), json.dumps(label_to_api), ex=_TTL)


def _redis_load_field_metadata(object_type, org_id):
    l1_key = ("field_metadata", org_id, object_type)
    cached = _l1_get(l1_key)
    if cached is not None:
        log.debug("L1 hit: field_metadata for %s (org=%s)", object_type, org_id or "global")
        return cached
    r = _get_redis()
    data = r.get(_redis_key(org_id, "field_metadata", object_type))
    result = json.loads(data) if data else {}
    if result:
        _l1_set(l1_key, result)
    return result


def _redis_get_cached_object_types(org_id):
    r = _get_redis()
    prefix = _redis_key(org_id, "field_metadata") + ":"
    keys = r.keys(prefix + "*")
    return [k[len(prefix):] for k in keys]


def _redis_store_field_types(object_type, api_to_type, org_id):
    _l1_evict(("field_types", org_id, object_type))
    r = _get_redis()
    r.set(_redis_key(org_id, "field_types", object_type), json.dumps(api_to_type), ex=_TTL)


def _redis_load_field_types(object_type, org_id):
    l1_key = ("field_types", org_id, object_type)
    cached = _l1_get(l1_key)
    if cached is not None:
        return cached
    r = _get_redis()
    data = r.get(_redis_key(org_id, "field_types", object_type))
    result = json.loads(data) if data else {}
    if result:
        _l1_set(l1_key, result)
    return result


def _redis_load_llm_explanation(cache_key, org_id):
    r = _get_redis()
    data = r.get(_redis_key(org_id, "llm_explanation", cache_key))
    return json.loads(data) if data else None


def _redis_acquire_cooldown(key, ttl_seconds):
    r = _get_redis()
    if r.set(key, str(int(time.time())), nx=True, ex=ttl_seconds):
        return (True, ttl_seconds)
    # Someone else holds it. TTL is -2 (key vanished between the SET and here)
    # or -1 (no expiry, impossible for a key we only ever set with ex=) - treat
    # either as "retry in a second" rather than reporting a negative countdown.
    ttl = r.ttl(key)
    return (False, ttl if ttl and ttl > 0 else 1)


def _redis_release_cooldown(key):
    _get_redis().delete(key)


def _redis_store_llm_explanation(cache_key, explanation, org_id):
    r = _get_redis()
    r.set(
        _redis_key(org_id, "llm_explanation", cache_key),
        json.dumps(explanation),
        ex=_LLM_EXPLAIN_TTL,
    )


# ── MongoDB backend implementations ──

def _mongo_store_product_rules(rules):
    from quopilot.storage.db import get_product_rules
    coll = get_product_rules()
    now = datetime.now(timezone.utc)
    rule_ids = set()
    for rule in rules:
        rule["synced_at"] = now
        coll.update_one(
            {"rule_id": rule["rule_id"]},
            {"$set": rule},
            upsert=True,
        )
        rule_ids.add(rule["rule_id"])
    coll.delete_many({"rule_id": {"$nin": list(rule_ids)}})


def _mongo_load_product_rules():
    from quopilot.storage.db import get_product_rules
    return list(get_product_rules().find({}, {"_id": 0}))


def _mongo_store_pricing_rules(rules):
    from quopilot.storage.db import get_pricing_rules
    coll = get_pricing_rules()
    now = datetime.now(timezone.utc)
    rule_ids = set()
    for rule in rules:
        rule["synced_at"] = now
        coll.update_one(
            {"rule_id": rule["rule_id"]},
            {"$set": rule},
            upsert=True,
        )
        rule_ids.add(rule["rule_id"])
    # Drop rules that no longer exist in Salesforce so the cache reflects
    # deletions as well as edits.
    coll.delete_many({"rule_id": {"$nin": list(rule_ids)}})


def _mongo_load_pricing_rules():
    from quopilot.storage.db import get_pricing_rules
    return list(get_pricing_rules().find(
        {}, {"_id": 0}
    ).sort([("evaluation_order", 1), ("name", 1)]))


def _mongo_store_validation_rules(object_type, rules):
    from quopilot.storage.db import get_validation_rules
    coll = get_validation_rules()
    now = datetime.now(timezone.utc)
    names = set()
    for rule in rules:
        doc = {
            "object_type": object_type,
            "name": rule.get("name", ""),
            "formula": rule.get("formula", ""),
            "error_message": rule.get("error_message", ""),
            "prior_fields": rule.get("prior_fields") or [],
            "formula_fields": rule.get("formula_fields") or [],
            "global_refs": rule.get("global_refs") or [],
            "synced_at": now,
        }
        coll.update_one(
            {"object_type": object_type, "name": doc["name"]},
            {"$set": doc},
            upsert=True,
        )
        names.add(doc["name"])
    coll.delete_many({
        "object_type": object_type,
        "name": {"$nin": list(names)},
    })


def _mongo_load_prior_field_index(object_type):
    from quopilot.storage.db import get_validation_rules
    rules = list(get_validation_rules().find(
        {"object_type": object_type}, {"_id": 0, "prior_fields": 1}
    ))
    return sorted({f for r in rules for f in r.get("prior_fields") or []})


def _mongo_load_formula_field_index(object_type):
    from quopilot.storage.db import get_validation_rules
    rules = list(get_validation_rules().find(
        {"object_type": object_type}, {"_id": 0, "formula_fields": 1}
    ))
    return sorted({f for r in rules for f in r.get("formula_fields") or []})


def _mongo_load_global_ref_index(object_type):
    from quopilot.storage.db import get_validation_rules
    rules = list(get_validation_rules().find(
        {"object_type": object_type}, {"_id": 0, "global_refs": 1}
    ))
    return sorted({p for r in rules for p in r.get("global_refs") or []})


def _mongo_load_validation_rules(object_type):
    from quopilot.storage.db import get_validation_rules
    return list(get_validation_rules().find(
        {"object_type": object_type}, {"_id": 0}
    ))


def _mongo_store_field_metadata(object_type, label_to_api):
    from quopilot.storage.db import get_field_metadata
    get_field_metadata().update_one(
        {"object_type": object_type},
        {"$set": {
            "object_type": object_type,
            "label_to_api": label_to_api,
            "synced_at": datetime.now(timezone.utc),
        }},
        upsert=True,
    )


def _mongo_load_rules_by_messages(object_type, messages):
    from quopilot.storage.db import get_validation_rules
    return list(get_validation_rules().find(
        {"object_type": object_type, "error_message": {"$in": list(messages)}},
        {"_id": 0},
    ))


def _mongo_load_field_metadata(object_type):
    from quopilot.storage.db import get_field_metadata
    doc = get_field_metadata().find_one({"object_type": object_type})
    return doc.get("label_to_api", {}) if doc else {}


def _mongo_store_field_types(object_type, api_to_type):
    from quopilot.storage.db import get_field_metadata
    get_field_metadata().update_one(
        {"object_type": object_type},
        {"$set": {
            "api_to_type": api_to_type,
            "types_synced_at": datetime.now(timezone.utc),
        }},
        upsert=True,
    )


def _mongo_load_field_types(object_type):
    from quopilot.storage.db import get_field_metadata
    doc = get_field_metadata().find_one({"object_type": object_type})
    return doc.get("api_to_type", {}) if doc else {}


def _mongo_get_cached_object_types():
    from quopilot.storage.db import get_field_metadata
    return get_field_metadata().distinct("object_type")


def _mongo_llm_id(org_id, cache_key):
    return f"{_ns(org_id)}:{cache_key}"


def _mongo_load_llm_explanation(cache_key, org_id):
    from quopilot.storage.db import get_llm_explanations
    doc = get_llm_explanations().find_one({"_id": _mongo_llm_id(org_id, cache_key)})
    return doc.get("explanation") if doc else None


def _mongo_store_llm_explanation(cache_key, explanation, org_id):
    from quopilot.storage.db import get_llm_explanations
    get_llm_explanations().update_one(
        {"_id": _mongo_llm_id(org_id, cache_key)},
        {"$set": {
            "org_id": _ns(org_id),
            "cache_key": cache_key,
            "explanation": explanation,
            "synced_at": datetime.now(timezone.utc),
        }},
        upsert=True,
    )
