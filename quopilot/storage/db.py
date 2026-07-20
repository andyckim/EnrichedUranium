"""MongoDB connection and collections."""

from pymongo import MongoClient

from quopilot import config

_client = None
_db = None


def get_db():
    """Return the MongoDB database instance, creating the connection on first call."""
    global _client, _db
    if _db is None:
        _client = MongoClient(config.MONGO_URI)
        _db = _client[config.MONGO_DB_NAME]
    return _db


def get_users():
    """Return the 'users' collection for storing authenticated Salesforce users."""
    return get_db()["users"]


def get_escalations():
    """Return the 'escalations' collection for storing reported Jira tickets."""
    return get_db()["escalations"]


def get_product_rules():
    """Return the 'product_rules' collection for cached CPQ product rules."""
    return get_db()["product_rules"]


def get_pricing_rules():
    """Return the 'pricing_rules' collection for cached CPQ price rules.
    Stores SBQQ__PriceRule__c documents along with their PriceCondition and
    PriceAction children, plus a per-rule field-label map. Read-only on the
    request hot path; writes happen only during sync_pricing_rules."""
    return get_db()["pricing_rules"]


def get_validation_rules():
    """Return the 'validation_rules' collection for cached validation rules."""
    return get_db()["validation_rules"]


def get_field_metadata():
    """Return the 'field_metadata' collection for cached Describe API results."""
    return get_db()["field_metadata"]


def get_org_credentials():
    """Return the 'org_credentials' collection for per-org OAuth refresh tokens."""
    return get_db()["org_credentials"]


def get_org_subscriptions():
    """Return the 'org_subscriptions' collection for per-org subscription state."""
    return get_db()["org_subscriptions"]


def get_error_events():
    """Return the 'error_events' collection — append-only log of every validation /
    product-rule error that fired against the explain endpoint. Drives the admin
    dashboard's top-rules / top-users / time-series views. TTL-purged after 90 days."""
    return get_db()["error_events"]


def get_llm_explanations():
    """Return the 'llm_explanations' collection — L2 cache of LLM-rewritten
    branch explanations behind the in-process L1 dict in formula._llm_cache.
    Keyed by content hash of (description + record field values); TTL-purged
    after 30 days via an index on `synced_at`."""
    return get_db()["llm_explanations"]


def get_explanation_feedback():
    """Return the 'explanation_feedback' collection — append-only log of
    user thumbs up/down on rendered branch explanations. Used to measure
    LLM explanation quality and to decide promotion to a deterministic
    cache. TTL-purged after 90 days."""
    return get_db()["explanation_feedback"]


def get_llm_fallback_events():
    """Return the 'llm_fallback_events' collection — append-only log of every
    branch where the deterministic describer was judged inadequate (whether or
    not the LLM rewrite then succeeded). Captures the rejected deterministic
    description, the structured reason, the LLM outcome, and the branch's own
    referenced field values (allowlist-masked). Drives the formula-engine
    improvement backlog. TTL-purged after 90 days."""
    return get_db()["llm_fallback_events"]


def get_disagreements():
    """Return the 'disagreements' collection — append-only log of cases
    where the quopilot evaluator and Salesforce disagreed about whether a
    record violates validation. Kind is 'false_negative' (SF fires, quopilot
    silent) or 'false_positive' (quopilot predicts, SF doesn't fire on save).
    Drives the bug-triage workflow + becomes the seed corpus for regression
    tests. TTL-purged after 30 days."""
    return get_db()["disagreements"]
