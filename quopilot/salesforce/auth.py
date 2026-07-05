"""
Salesforce per-org authentication with in-memory token caching.

Each org authenticates with its own OAuth refresh token (stored at login). The
refresh-token exchange issues access tokens valid for ~2 hours; we refresh 5
minutes early to avoid mid-request expiry. The single-org service-JWT bootstrap
(a shared SF_USERNAME service user seeding the `_global` namespace) has been
retired - a real org_id is now required for every authentication.
"""

import logging
import time
from datetime import datetime, timezone

import requests

from quopilot import config
from quopilot.storage.db import get_org_credentials

log = logging.getLogger("quopilot.salesforce.auth")

_REFRESH_MARGIN = 300


def get_instance_url(base_domain: str) -> str:
    """Convert a Lightning domain prefix to the REST API instance URL."""
    return f"https://{base_domain}.my.salesforce.com"


# ── Per-org auth (multi-tenant) ──

_org_tokens: dict[str, dict] = {}  # org_id -> {"token": str, "instance_url": str, "expires_at": float}


def get_org_auth(org_id):
    """Return (access_token, instance_url) for a specific org using its stored
    refresh token.

    A real org_id is strictly required. The org-less global-JWT fallback (single-
    org service-user bootstrap) has been retired, so a falsy org_id is a
    programming error and fails loud rather than authenticating as a shared
    service identity into the `_global` namespace.
    """
    if not org_id:
        raise ValueError(
            "get_org_auth requires a real org_id; the org-less global-JWT "
            "fallback was retired with the single-org service-JWT mode"
        )

    cached = _org_tokens.get(org_id)
    if cached and time.time() < cached["expires_at"]:
        log.debug("Org token cache hit for org=%s (expires in %ds)", org_id, int(cached["expires_at"] - time.time()))
        return cached["token"], cached["instance_url"]

    log.info("Org token expired or missing for org=%s — exchanging refresh token", org_id)

    from quopilot.salesforce.oauth import load_org_credentials
    creds = load_org_credentials(org_id)
    if not creds:
        log.error("No stored credentials for org=%s", org_id)
        raise RuntimeError(
            f"No stored credentials for org {org_id}. "
            "A user from this org must log in via OAuth first."
        )

    # creds.get("login_url") falls back to None for legacy docs stored before
    # per-org login URL was tracked. _exchange_refresh_token then uses
    # config.SF_LOGIN_URL as a final fallback, preserving pre-existing behavior
    # for orgs that OAuth'd against production (the default).
    access_token, instance_url = _exchange_refresh_token(
        creds["refresh_token"],
        creds["instance_url"],
        login_url=creds.get("login_url"),
        org_id=org_id,
    )

    _org_tokens[org_id] = {
        "token": access_token,
        "instance_url": instance_url,
        "expires_at": time.time() + 7200 - _REFRESH_MARGIN,
    }

    log.info("Refresh token exchange successful for org=%s — instance_url=%s", org_id, instance_url)
    return access_token, instance_url


def _exchange_refresh_token(refresh_token, instance_url, login_url=None, org_id=None):
    """Exchange a refresh token for a fresh access token.

    login_url is the Salesforce endpoint that originally issued the refresh
    token (production vs. sandbox). Refresh tokens are endpoint-scoped — a
    sandbox-issued token can ONLY be exchanged against test.salesforce.com,
    and vice versa. Falls back to config.SF_LOGIN_URL for legacy org docs
    stored before this field was tracked.

    On success, stamps `last_used_at` on the org's credentials doc (best-effort;
    see _record_credential_use) to drive the inactivity-based retention TTL.
    """
    login_url = login_url or config.SF_LOGIN_URL
    token_url = f"{login_url}/services/oauth2/token"
    log.debug("POST %s (grant_type=refresh_token)", token_url)

    resp = requests.post(
        token_url,
        data={
            "grant_type": "refresh_token",
            "client_id": config.SF_OAUTH_CLIENT_ID,
            "client_secret": config.SF_OAUTH_CLIENT_SECRET,
            "refresh_token": refresh_token,
        },
        timeout=30,
    )
    if resp.status_code != 200:
        log.error("Refresh token exchange failed (%d): %s", resp.status_code, resp.text)
        raise RuntimeError(
            f"Refresh token exchange failed ({resp.status_code}): {resp.text}"
        )
    data = resp.json()
    if org_id:
        _record_credential_use(org_id)
    return data["access_token"], data.get("instance_url", instance_url)


def _record_credential_use(org_id):
    """Best-effort stamp of last activity on an org's stored credentials.

    Written on every successful refresh-token exchange so the (deferred)
    inactivity TTL on org_credentials measures *last use*, not last auth.
    Best-effort BY DESIGN: a Mongo failure here must NEVER fail the live token
    exchange the caller depends on — we log at WARNING and move on.
    """
    try:
        get_org_credentials().update_one(
            {"org_id": org_id},
            {"$set": {"last_used_at": datetime.now(timezone.utc)}},
        )
    except Exception as e:  # noqa: BLE001 - never let a Mongo blip fail auth
        log.warning("Failed to stamp last_used_at for org=%s: %s", org_id, e)
