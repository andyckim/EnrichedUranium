"""
MongoDB connection and collections.
"""

from pymongo import MongoClient
import config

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
