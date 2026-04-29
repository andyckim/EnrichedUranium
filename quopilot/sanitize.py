"""Input sanitization helpers applied at API request boundaries."""

import re

_SF_ID_RE = re.compile(r'^[A-Za-z0-9]{15}([A-Za-z0-9]{3})?$')
_OBJECT_TYPE_RE = re.compile(r'^[A-Za-z][A-Za-z0-9_]{0,99}$')


def salesforce_id(value):
    """Return value if it matches a 15 or 18-char Salesforce ID, else raise ValueError."""
    v = str(value).strip() if value else ""
    if not _SF_ID_RE.match(v):
        raise ValueError("Invalid Salesforce ID format")
    return v


def object_type(value):
    """Return value if it's a valid Salesforce object API name, else raise ValueError."""
    v = str(value).strip() if value else ""
    if not _OBJECT_TYPE_RE.match(v):
        raise ValueError(f"Invalid object type: {v!r}")
    return v


def text(value, max_len=500):
    """Strip whitespace and truncate to max_len."""
    if value is None:
        return ""
    return str(value).strip()[:max_len]


def oauth_token(value):
    """Return value if it looks like a valid OAuth token, else raise ValueError."""
    v = str(value).strip() if value else ""
    if not v or len(v) > 2048:
        raise ValueError("Invalid OAuth token")
    return v
