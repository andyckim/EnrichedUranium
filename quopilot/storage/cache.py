"""
Caching layer for Salesforce rules and field metadata.

Two backends, selected by CACHE_BACKEND in .env:
  - "memory" (default): In-process Python dicts with configurable TTL.
    Rules never touch disk — ideal for clients with data residency concerns.
  - "mongodb": Persisted in MongoDB collections. Survives restarts but
    stores rule data in the database.

Both backends expose the same interface so callers don't need to know
which is active.
"""

import threading
from datetime import datetime, timezone

from quopilot import config


_BACKEND = getattr(config, "CACHE_BACKEND", "memory")
_TTL = int(getattr(config, "CACHE_TTL", "3600"))


# ── In-memory backend ──

_lock = threading.Lock()
_mem = {
    "product_rules": [],
    "validation_rules": {},   # object_type -> list[dict]
    "field_metadata": {},     # object_type -> label_to_api dict
}
_mem_ts = {}  # cache key -> datetime


def _touch(key):
    _mem_ts[key] = datetime.now(timezone.utc)


def _is_fresh(key):
    ts = _mem_ts.get(key)
    if not ts:
        return False
    return (datetime.now(timezone.utc) - ts).total_seconds() < _TTL


# ── Product rules ──

def store_product_rules(rules):
    """Replace all cached product rules."""
    if _BACKEND == "mongodb":
        return _mongo_store_product_rules(rules)
    with _lock:
        _mem["product_rules"] = list(rules)
        _touch("product_rules")


def load_product_rules():
    """Return all cached product rules, or empty list if cache is cold/expired."""
    if _BACKEND == "mongodb":
        return _mongo_load_product_rules()
    with _lock:
        if not _is_fresh("product_rules"):
            return []
        return list(_mem["product_rules"])


# ── Validation rules ──

def store_validation_rules(object_type, rules):
    """Replace cached validation rules for an object type."""
    if _BACKEND == "mongodb":
        return _mongo_store_validation_rules(object_type, rules)
    with _lock:
        _mem["validation_rules"][object_type] = list(rules)
        _touch(f"validation_rules:{object_type}")


def load_validation_rules(object_type):
    """Return cached validation rules for an object type, or empty list."""
    if _BACKEND == "mongodb":
        return _mongo_load_validation_rules(object_type)
    with _lock:
        if not _is_fresh(f"validation_rules:{object_type}"):
            return []
        return list(_mem["validation_rules"].get(object_type, []))


# ── Field metadata ──

def store_field_metadata(object_type, label_to_api):
    """Replace cached field metadata (label -> API name map) for an object type."""
    if _BACKEND == "mongodb":
        return _mongo_store_field_metadata(object_type, label_to_api)
    with _lock:
        _mem["field_metadata"][object_type] = dict(label_to_api)
        _touch(f"field_metadata:{object_type}")


def load_field_metadata(object_type):
    """Return cached label -> API name map for an object type, or empty dict."""
    if _BACKEND == "mongodb":
        return _mongo_load_field_metadata(object_type)
    with _lock:
        if not _is_fresh(f"field_metadata:{object_type}"):
            return {}
        return dict(_mem["field_metadata"].get(object_type, {}))


def get_cached_object_types():
    """Return list of object types that have cached field metadata."""
    if _BACKEND == "mongodb":
        return _mongo_get_cached_object_types()
    with _lock:
        return [
            obj for obj in _mem["field_metadata"]
            if _is_fresh(f"field_metadata:{obj}")
        ]


# ── Index setup ──

def ensure_product_indexes():
    """Create indexes for product rule storage. No-op for memory backend."""
    if _BACKEND != "mongodb":
        return
    from quopilot.storage.db import get_product_rules
    coll = get_product_rules()
    coll.create_index("rule_id", unique=True)
    coll.create_index("error_message")


def ensure_validation_indexes():
    """Create indexes for validation rule and field metadata storage. No-op for memory backend."""
    if _BACKEND != "mongodb":
        return
    from quopilot.storage.db import get_validation_rules, get_field_metadata
    get_validation_rules().create_index(
        [("object_type", 1), ("name", 1)], unique=True
    )
    get_field_metadata().create_index("object_type", unique=True)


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


def _mongo_load_field_metadata(object_type):
    from quopilot.storage.db import get_field_metadata
    doc = get_field_metadata().find_one({"object_type": object_type})
    return doc.get("label_to_api", {}) if doc else {}


def _mongo_get_cached_object_types():
    from quopilot.storage.db import get_field_metadata
    return get_field_metadata().distinct("object_type")
