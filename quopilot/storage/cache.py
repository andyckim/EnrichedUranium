"""
Caching layer for Salesforce rules and field metadata.

Three backends, selected by CACHE_BACKEND in .env:
  - "memory" (default): In-process Python dicts with configurable TTL.
    Rules never touch disk — ideal for clients with data residency concerns.
  - "mongodb": Persisted in MongoDB collections. Survives restarts but
    stores rule data in the database.
  - "redis": Shared across workers, supports tenant-namespaced keys.

All backends expose the same interface. Every public function accepts an
optional org_id parameter for multi-tenant isolation. When org_id is None,
the "_global" namespace is used for backward compatibility.
"""

import json
import logging
import threading
from datetime import datetime, timezone

from quopilot import config

log = logging.getLogger("quopilot.storage.cache")

_BACKEND = getattr(config, "CACHE_BACKEND", "memory")
_TTL = int(getattr(config, "CACHE_TTL", "3600"))

_GLOBAL_NS = "_global"


def _ns(org_id):
    return org_id or _GLOBAL_NS


# ── In-memory backend ──

_lock = threading.Lock()
_mem = {}   # namespace -> {"product_rules": [], "validation_rules_by_name": {}, "rule_message_index": {}, "field_metadata": {}}
_mem_ts = {}  # cache key -> datetime


def _ensure_ns(ns):
    if ns not in _mem:
        _mem[ns] = {
            "product_rules": [],
            "validation_rules_by_name": {},
            "rule_message_index": {},
            "field_metadata": {},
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


def _get_redis():
    global _redis_client
    if _redis_client is None:
        import redis
        log.info("Connecting to Redis at %s", config.REDIS_URL)
        _redis_client = redis.from_url(config.REDIS_URL, decode_responses=True)
    return _redis_client


def _redis_key(org_id, *parts):
    return ":".join([_ns(org_id)] + list(parts))


# ── Product rules ──

def store_product_rules(rules, org_id=None):
    """Replace all cached product rules."""
    ns = _ns(org_id)
    log.debug("Storing %d product rule(s) [backend=%s, ns=%s]", len(rules), _BACKEND, ns)
    if _BACKEND == "mongodb":
        return _mongo_store_product_rules(rules)
    if _BACKEND == "redis":
        return _redis_store_product_rules(rules, org_id)
    with _lock:
        _ensure_ns(ns)
        _mem[ns]["product_rules"] = list(rules)
        _touch(f"{ns}:product_rules")


def load_product_rules(org_id=None):
    """Return all cached product rules, or empty list if cache is cold/expired."""
    ns = _ns(org_id)
    if _BACKEND == "mongodb":
        rules = _mongo_load_product_rules()
        log.debug("Loaded %d product rule(s) from MongoDB", len(rules))
        return rules
    if _BACKEND == "redis":
        rules = _redis_load_product_rules(org_id)
        log.debug("Loaded %d product rule(s) from Redis [ns=%s]", len(rules), ns)
        return rules
    with _lock:
        _ensure_ns(ns)
        if not _is_fresh(f"{ns}:product_rules"):
            log.debug("Product rule cache expired or empty [ns=%s]", ns)
            return []
        rules = list(_mem[ns]["product_rules"])
        log.debug("Loaded %d product rule(s) from memory [ns=%s]", len(rules), ns)
        return rules


# ── Validation rules ──

def store_validation_rules(object_type, rules, org_id=None):
    """Replace cached validation rules for an object type."""
    ns = _ns(org_id)
    log.debug("Storing %d validation rule(s) for %s [backend=%s, ns=%s]", len(rules), object_type, _BACKEND, ns)
    if _BACKEND == "mongodb":
        return _mongo_store_validation_rules(object_type, rules)
    if _BACKEND == "redis":
        return _redis_store_validation_rules(object_type, rules, org_id)
    with _lock:
        _ensure_ns(ns)
        _mem[ns]["validation_rules_by_name"][object_type] = {r["name"]: r for r in rules if r.get("name")}
        index = {}
        for r in rules:
            msg = r.get("error_message", "")
            if msg and r.get("name"):
                index.setdefault(msg, []).append(r["name"])
        _mem[ns]["rule_message_index"][object_type] = index
        _touch(f"{ns}:validation_rules_by_name:{object_type}")


def load_validation_rules(object_type, org_id=None):
    """Return cached validation rules for an object type, or empty list."""
    ns = _ns(org_id)
    if _BACKEND == "mongodb":
        rules = _mongo_load_validation_rules(object_type)
        log.debug("Loaded %d validation rule(s) for %s from MongoDB", len(rules), object_type)
        return rules
    if _BACKEND == "redis":
        rules = _redis_load_validation_rules(object_type, org_id)
        log.debug("Loaded %d validation rule(s) for %s from Redis [ns=%s]", len(rules), object_type, ns)
        return rules
    with _lock:
        _ensure_ns(ns)
        if not _is_fresh(f"{ns}:validation_rules_by_name:{object_type}"):
            log.debug("Validation rule cache expired or empty for %s [ns=%s]", object_type, ns)
            return []
        rules = list(_mem[ns]["validation_rules_by_name"].get(object_type, {}).values())
        log.debug("Loaded %d validation rule(s) for %s from memory [ns=%s]", len(rules), object_type, ns)
        return rules


def load_rules_by_messages(object_type, messages, org_id=None):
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
        rules = _redis_load_rules_by_messages(object_type, messages, org_id)
        log.debug("Message-matched %d rule(s) for %s from Redis [ns=%s]", len(rules), object_type, ns)
        return rules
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


# ── Field metadata ──

def store_field_metadata(object_type, label_to_api, org_id=None):
    """Replace cached field metadata (label -> API name map) for an object type."""
    ns = _ns(org_id)
    log.debug("Storing %d field metadata entries for %s [backend=%s, ns=%s]", len(label_to_api), object_type, _BACKEND, ns)
    if _BACKEND == "mongodb":
        return _mongo_store_field_metadata(object_type, label_to_api)
    if _BACKEND == "redis":
        return _redis_store_field_metadata(object_type, label_to_api, org_id)
    with _lock:
        _ensure_ns(ns)
        _mem[ns]["field_metadata"][object_type] = dict(label_to_api)
        _touch(f"{ns}:field_metadata:{object_type}")


def load_field_metadata(object_type, org_id=None):
    """Return cached label -> API name map for an object type, or empty dict."""
    ns = _ns(org_id)
    if _BACKEND == "mongodb":
        meta = _mongo_load_field_metadata(object_type)
        log.debug("Loaded %d field metadata entries for %s from MongoDB", len(meta), object_type)
        return meta
    if _BACKEND == "redis":
        meta = _redis_load_field_metadata(object_type, org_id)
        log.debug("Loaded %d field metadata entries for %s from Redis [ns=%s]", len(meta), object_type, ns)
        return meta
    with _lock:
        _ensure_ns(ns)
        if not _is_fresh(f"{ns}:field_metadata:{object_type}"):
            log.debug("Field metadata cache expired or empty for %s [ns=%s]", object_type, ns)
            return {}
        meta = dict(_mem[ns]["field_metadata"].get(object_type, {}))
        log.debug("Loaded %d field metadata entries for %s from memory [ns=%s]", len(meta), object_type, ns)
        return meta


def get_cached_object_types(org_id=None):
    """Return list of object types that have cached field metadata."""
    ns = _ns(org_id)
    if _BACKEND == "mongodb":
        types = _mongo_get_cached_object_types()
        log.debug("Cached object types (MongoDB): %s", types)
        return types
    if _BACKEND == "redis":
        types = _redis_get_cached_object_types(org_id)
        log.debug("Cached object types (Redis, ns=%s): %s", ns, types)
        return types
    with _lock:
        _ensure_ns(ns)
        types = [
            obj for obj in _mem[ns]["field_metadata"]
            if _is_fresh(f"{ns}:field_metadata:{obj}")
        ]
        log.debug("Cached object types (memory, ns=%s): %s", ns, types)
        return types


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


def ensure_validation_indexes():
    """Create indexes for validation rule and field metadata storage. No-op for memory/redis backend."""
    if _BACKEND != "mongodb":
        return
    from quopilot.storage.db import get_validation_rules, get_field_metadata
    get_validation_rules().create_index(
        [("object_type", 1), ("name", 1)], unique=True
    )
    get_field_metadata().create_index("object_type", unique=True)
    log.debug("Ensured validation_rules and field_metadata indexes")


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


def _redis_store_validation_rules(object_type, rules, org_id):
    r = _get_redis()
    by_name = {rule["name"]: rule for rule in rules if rule.get("name")}
    r.set(_redis_key(org_id, "validation_rules_by_name", object_type), json.dumps(by_name), ex=_TTL)
    index = {}
    for rule in rules:
        msg = rule.get("error_message", "")
        if msg and rule.get("name"):
            index.setdefault(msg, []).append(rule["name"])
    r.set(_redis_key(org_id, "rule_message_index", object_type), json.dumps(index), ex=_TTL)


def _redis_load_validation_rules(object_type, org_id):
    r = _get_redis()
    data = r.get(_redis_key(org_id, "validation_rules_by_name", object_type))
    return list(json.loads(data).values()) if data else []


def _redis_load_rules_by_messages(object_type, messages, org_id):
    r = _get_redis()
    index_data = r.get(_redis_key(org_id, "rule_message_index", object_type))
    by_name_data = r.get(_redis_key(org_id, "validation_rules_by_name", object_type))
    if not index_data or not by_name_data:
        return []
    index = json.loads(index_data)
    by_name = json.loads(by_name_data)
    matched = []
    seen = set()
    for msg in messages:
        for name in index.get(msg, []):
            if name not in seen and name in by_name:
                matched.append(by_name[name])
                seen.add(name)
    return matched


def _redis_store_field_metadata(object_type, label_to_api, org_id):
    r = _get_redis()
    key = _redis_key(org_id, "field_metadata", object_type)
    r.set(key, json.dumps(label_to_api), ex=_TTL)


def _redis_load_field_metadata(object_type, org_id):
    r = _get_redis()
    key = _redis_key(org_id, "field_metadata", object_type)
    data = r.get(key)
    return json.loads(data) if data else {}


def _redis_get_cached_object_types(org_id):
    r = _get_redis()
    prefix = _redis_key(org_id, "field_metadata") + ":"
    keys = r.keys(prefix + "*")
    return [k[len(prefix):] for k in keys]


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


def _mongo_get_cached_object_types():
    from quopilot.storage.db import get_field_metadata
    return get_field_metadata().distinct("object_type")
