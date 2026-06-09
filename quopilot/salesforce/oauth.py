"""Salesforce OAuth 2.0 Web Server flow with PKCE for end-user login."""

import base64
import hashlib
import logging
import os
import urllib.parse
from datetime import datetime, timezone

import requests

from quopilot import config
from quopilot.storage.db import get_org_credentials, get_users
from quopilot.subscription import ensure_trial

log = logging.getLogger("quopilot.salesforce.oauth")

_pending_verifiers: dict[str, str] = {}


def _generate_pkce():
    """Generate a PKCE code_verifier and code_challenge pair."""
    verifier = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    return verifier, challenge


def create_authorize_url():
    """Return the Salesforce OAuth authorization URL with PKCE and a state key.

    Returns:
        Tuple of (authorize_url, state).  The state is used to look up
        the code_verifier when the callback arrives.
    """
    verifier, challenge = _generate_pkce()
    state = base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode("ascii")

    _pending_verifiers[state] = verifier

    params = {
        "response_type": "code",
        "client_id": config.SF_OAUTH_CLIENT_ID,
        "redirect_uri": config.SF_OAUTH_REDIRECT_URI,
        "scope": "id api refresh_token",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    url = f"{config.SF_LOGIN_URL}/services/oauth2/authorize?{urllib.parse.urlencode(params)}"
    log.info("Generated OAuth authorize URL (state=%s)", state)
    return url, state


def exchange_code(code, state):
    """Exchange an authorization code for tokens and user identity.

    Args:
        code: The authorization code from the callback.
        state: The state parameter returned by Salesforce, used to retrieve
               the matching code_verifier.

    Returns:
        Dict with 'access_token', 'instance_url', and 'user' (identity info).
    """
    verifier = _pending_verifiers.pop(state, None)
    if not verifier:
        log.error("Invalid or expired state parameter: %s", state)
        raise RuntimeError("Invalid or expired state parameter")

    log.info("Exchanging authorization code for tokens (state=%s)", state)

    resp = requests.post(
        f"{config.SF_LOGIN_URL}/services/oauth2/token",
        data={
            "grant_type": "authorization_code",
            "client_id": config.SF_OAUTH_CLIENT_ID,
            "client_secret": config.SF_OAUTH_CLIENT_SECRET,
            "redirect_uri": config.SF_OAUTH_REDIRECT_URI,
            "code": code,
            "code_verifier": verifier,
        },
        timeout=30,
    )

    if resp.status_code != 200:
        log.error("Token exchange failed (%d): %s", resp.status_code, resp.text)
        raise RuntimeError(f"Token exchange failed ({resp.status_code}): {resp.text}")

    token_data = resp.json()
    log.info("Token exchange successful — instance_url=%s", token_data.get("instance_url"))

    log.debug("Fetching user identity from %s", token_data["id"])
    identity = requests.get(
        token_data["id"],
        headers={"Authorization": f"Bearer {token_data['access_token']}"},
        timeout=30,
    ).json()

    org_id = identity.get("organization_id")
    refresh_token = token_data.get("refresh_token")
    if org_id and refresh_token:
        log.info("Storing refresh token for org=%s", org_id)
        _store_org_credentials(
            org_id=org_id,
            refresh_token=refresh_token,
            instance_url=token_data["instance_url"],
        )
    elif not refresh_token:
        log.warning("No refresh_token in token response — org credentials not stored")

    return {
        "access_token": token_data["access_token"],
        "instance_url": token_data["instance_url"],
        "user": identity,
    }


def upsert_user(identity):
    """Insert or update a user in MongoDB from Salesforce identity data.

    Returns:
        The user document.
    """
    users = get_users()
    sf_user_id = identity.get("user_id")

    user = users.find_one({"salesforce_id": sf_user_id})
    now = datetime.now(timezone.utc)

    if user is None:
        user = {
            "salesforce_id": sf_user_id,
            "username": identity.get("username"),
            "email": identity.get("email"),
            "display_name": identity.get("display_name"),
            "organization_id": identity.get("organization_id"),
            "profile_photo": identity.get("photos", {}).get("thumbnail"),
            "created_at": now,
            "last_login": now,
        }
        users.insert_one(user)
        log.info("Created new user: %s (sf_id=%s, org=%s)",
                 user.get("username"), sf_user_id, user.get("organization_id"))
    else:
        users.update_one(
            {"_id": user["_id"]},
            {"$set": {
                "username": identity.get("username"),
                "email": identity.get("email"),
                "display_name": identity.get("display_name"),
                "organization_id": identity.get("organization_id"),
                "profile_photo": identity.get("photos", {}).get("thumbnail"),
                "last_login": now,
            }},
        )
        user = users.find_one({"_id": user["_id"]})
        log.info("Updated existing user: %s (sf_id=%s)", user.get("username"), sf_user_id)

    org_id = user.get("organization_id")
    if org_id:
        ensure_trial(org_id)

    return user


def _store_org_credentials(org_id, refresh_token, instance_url):
    """Upsert per-org OAuth credentials (one refresh token per Salesforce org)."""
    coll = get_org_credentials()
    now = datetime.now(timezone.utc)
    coll.update_one(
        {"org_id": org_id},
        {"$set": {
            "org_id": org_id,
            "refresh_token": refresh_token,
            "instance_url": instance_url,
            "updated_at": now,
        }},
        upsert=True,
    )
    log.debug("Upserted org credentials for org=%s", org_id)


def load_org_credentials(org_id):
    """Return the stored credentials for an org, or None."""
    creds = get_org_credentials().find_one({"org_id": org_id}, {"_id": 0})
    if creds:
        log.debug("Loaded org credentials for org=%s", org_id)
    else:
        log.debug("No org credentials found for org=%s", org_id)
    return creds


def ensure_org_credentials_indexes():
    """Create indexes for org credentials collection."""
    get_org_credentials().create_index("org_id", unique=True)
    log.debug("Ensured org_credentials indexes")
