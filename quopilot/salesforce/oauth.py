"""Salesforce OAuth 2.0 Web Server flow with PKCE for end-user login."""

import os
import hashlib
import base64
import urllib.parse
import requests
from datetime import datetime, timezone

from quopilot import config
from quopilot.storage.db import get_users

_pending_verifiers = {}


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
        "scope": "id api",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    url = f"{config.SF_LOGIN_URL}/services/oauth2/authorize?{urllib.parse.urlencode(params)}"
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
        raise RuntimeError("Invalid or expired state parameter")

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
        raise RuntimeError(f"Token exchange failed ({resp.status_code}): {resp.text}")

    token_data = resp.json()

    identity = requests.get(
        token_data["id"],
        headers={"Authorization": f"Bearer {token_data['access_token']}"},
        timeout=30,
    ).json()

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
    else:
        users.update_one(
            {"_id": user["_id"]},
            {"$set": {
                "username": identity.get("username"),
                "email": identity.get("email"),
                "display_name": identity.get("display_name"),
                "profile_photo": identity.get("photos", {}).get("thumbnail"),
                "last_login": now,
            }},
        )
        user = users.find_one({"_id": user["_id"]})

    return user
