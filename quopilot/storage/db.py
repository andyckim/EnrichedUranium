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
