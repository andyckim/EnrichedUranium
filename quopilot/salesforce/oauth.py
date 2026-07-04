"""Salesforce OAuth 2.0 Web Server flow with PKCE for end-user login.

Each customer org chooses its environment (production vs. sandbox) at OAuth
time. The chosen login URL is carried through the flow in an encrypted state
cookie (see server/auth.py) so the callback can use the same URL for the token
exchange, then persisted to the org's credentials doc so subsequent refresh-
token exchanges hit the right endpoint.

A refresh token issued by test.salesforce.com (sandbox) can ONLY be exchanged
back against test.salesforce.com — using the wrong endpoint silently fails or
returns invalid_grant. This module's job is to make sure that doesn't happen.

PKCE state is STATELESS by design. The app runs under gunicorn with multiple
workers and no shared memory, so the worker that handles /api/auth/callback is
usually NOT the one that handled /api/auth/login. Keeping the code_verifier in
a per-process dict therefore failed ~50% of logins. Instead the verifier +
state + login_url travel in a short-lived, encrypted cookie (encode_oauth_state
/ decode_oauth_state below); any worker can decrypt it with the shared
FLASK_SECRET_KEY. The cookie is encrypted (not merely signed) because the PKCE
code_verifier must stay confidential - Flask/itsdangerous signed cookies are
readable by the client, Fernet's authenticated encryption is not.
"""

import base64
import binascii
import hashlib
import json
import logging
import os
import urllib.parse
from datetime import datetime, timezone

import requests
from cryptography.fernet import Fernet, InvalidToken

from quopilot import config
from quopilot.salesforce import token_crypto
from quopilot.storage.db import get_org_credentials, get_users
from quopilot.subscription import ensure_trial

log = logging.getLogger("quopilot.salesforce.oauth")

# Allowed env values for OAuth entry. Mapped to the Salesforce login endpoint
# they correspond to. Keep this short and exhaustive — custom My Domain URLs
# are out of scope for V1 (they'd need a different validation strategy).
SUPPORTED_LOGIN_ENVS = {
    "production": "https://login.salesforce.com",
    "sandbox": "https://test.salesforce.com",
}

# Name + lifetime of the encrypted PKCE state cookie set on /api/auth/login and
# read (then cleared) on /api/auth/callback. 10 minutes matches the old in-
# process verifier lifetime - long enough for a human to finish the SF login,
# short enough to bound replay if the cookie leaks.
OAUTH_STATE_COOKIE = "quopilot_oauth_state"
OAUTH_STATE_TTL_SECONDS = 600


def _fernet() -> Fernet:
    """Build the Fernet cipher used to encrypt the OAuth state cookie.

    The key is derived from config.FLASK_SECRET_KEY (SHA-256 → 32-byte urlsafe
    base64), so every gunicorn worker that shares the secret can decrypt a
    cookie any other worker issued. Derived per call (cheap) so tests that
    patch FLASK_SECRET_KEY take effect without module reloads.
    """
    key = base64.urlsafe_b64encode(
        hashlib.sha256(config.FLASK_SECRET_KEY.encode("utf-8")).digest()
    )
    return Fernet(key)


def encode_oauth_state(state, code_verifier, login_url):
    """Encrypt the PKCE state needed by the callback into a cookie-safe token.

    The payload (state, code_verifier, login_url) is JSON-encoded then encrypted
    with Fernet - authenticated encryption, so it's both tamper-proof and
    confidential (the code_verifier is never exposed to the client).
    """
    payload = json.dumps(
        {"state": state, "code_verifier": code_verifier, "login_url": login_url}
    )
    return _fernet().encrypt(payload.encode("utf-8")).decode("ascii")


def decode_oauth_state(token, ttl=OAUTH_STATE_TTL_SECONDS):
    """Decrypt + validate an OAuth state cookie token.

    Returns the payload dict, or None if the token is missing, tampered with,
    expired (older than ttl seconds), or otherwise undecryptable. Callers treat
    None as "invalid or expired state" and reject the callback.
    """
    if not token:
        return None
    try:
        raw = _fernet().decrypt(token.encode("ascii"), ttl=ttl)
    except (InvalidToken, binascii.Error, ValueError, TypeError):
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or "code_verifier" not in data:
        return None
    return data


def _generate_pkce():
    """Generate a PKCE code_verifier and code_challenge pair."""
    verifier = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    return verifier, challenge


def create_authorize_url(env="production"):
    """Return the Salesforce OAuth authorization URL with PKCE and a state key.

    Args:
        env: "production" or "sandbox". Determines which login endpoint the
             user is sent to and (via the round-tripped state) which endpoint
             the callback exchanges the code against.

    Returns:
        Tuple of (authorize_url, state, code_verifier, login_url). The caller
        (server/auth.py) stashes state/code_verifier/login_url in the encrypted
        state cookie so the callback - possibly on another worker - can finish
        the exchange. state doubles as the CSRF binding.

    Raises:
        ValueError: if env is not one of SUPPORTED_LOGIN_ENVS.
    """
    if env not in SUPPORTED_LOGIN_ENVS:
        raise ValueError(
            f"Invalid env {env!r}; expected one of {sorted(SUPPORTED_LOGIN_ENVS)}"
        )
    login_url = SUPPORTED_LOGIN_ENVS[env]

    verifier, challenge = _generate_pkce()
    state = base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode("ascii")

    params = {
        "response_type": "code",
        "client_id": config.SF_OAUTH_CLIENT_ID,
        "redirect_uri": config.SF_OAUTH_REDIRECT_URI,
        "scope": "id api refresh_token",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    url = f"{login_url}/services/oauth2/authorize?{urllib.parse.urlencode(params)}"
    log.info("Generated OAuth authorize URL (state=%s, env=%s)", state, env)
    return url, state, verifier, login_url


def exchange_code(code, code_verifier, login_url):
    """Exchange an authorization code for tokens and user identity.

    code_verifier and login_url come from the encrypted state cookie (decoded
    and CSRF-checked by the callback). login_url MUST match the endpoint that
    issued the auth code, or Salesforce returns invalid_grant.

    Args:
        code: The authorization code from the callback.
        code_verifier: The PKCE verifier issued at create_authorize_url time.
        login_url: The Salesforce login endpoint the auth code was issued from.

    Returns:
        Dict with 'access_token', 'instance_url', and 'user' (identity info).
    """
    log.info("Exchanging authorization code for tokens (login=%s)", login_url)

    resp = requests.post(
        f"{login_url}/services/oauth2/token",
        data={
            "grant_type": "authorization_code",
            "client_id": config.SF_OAUTH_CLIENT_ID,
            "client_secret": config.SF_OAUTH_CLIENT_SECRET,
            "redirect_uri": config.SF_OAUTH_REDIRECT_URI,
            "code": code,
            "code_verifier": code_verifier,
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
            login_url=login_url,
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


def ensure_users_indexes():
    """Create indexes for the users collection. Idempotent — Mongo's
    create_index is a no-op if the index already exists with matching spec.

    The unique index on `salesforce_id` backs the upsert_user lookup. The TTL on
    `last_login` bounds PII retention by inactivity (config.USER_RETENTION_SECONDS,
    24 months by default); a purged inactive user is transparently re-created by
    the next upsert_user on their next login."""
    users = get_users()
    users.create_index("salesforce_id", unique=True)
    users.create_index("last_login", expireAfterSeconds=config.USER_RETENTION_SECONDS)
    log.debug("Ensured users indexes (TTL %ds)", config.USER_RETENTION_SECONDS)


def _store_org_credentials(org_id, refresh_token, instance_url, login_url=None):
    """Upsert per-org OAuth credentials (one refresh token per Salesforce org).

    login_url, if provided, records which Salesforce login endpoint issued the
    refresh token. Subsequent refresh-token exchanges MUST hit the same endpoint
    or SF returns invalid_grant. Omitted only when called from legacy code
    paths; new OAuth flows always supply it.
    """
    coll = get_org_credentials()
    now = datetime.now(timezone.utc)
    update = {
        "org_id": org_id,
        "refresh_token": token_crypto.encrypt_token(refresh_token),
        "instance_url": instance_url,
        "updated_at": now,
        # Backfill last_used_at = updated_at so every stored row has a value for
        # the (deferred) inactivity TTL. Re-auth counts as activity, so setting
        # it on store is correct; subsequent refresh-token exchanges advance it
        # (salesforce/auth.py:_exchange_refresh_token).
        "last_used_at": now,
    }
    if login_url:
        update["login_url"] = login_url
    coll.update_one(
        {"org_id": org_id},
        {"$set": update},
        upsert=True,
    )
    log.debug("Upserted org credentials for org=%s (login_url=%s)", org_id, login_url or "<not set>")


def load_org_credentials(org_id):
    """Return the stored credentials for an org, or None."""
    creds = get_org_credentials().find_one({"org_id": org_id}, {"_id": 0})
    if creds:
        if creds.get("refresh_token"):
            creds["refresh_token"] = token_crypto.decrypt_token(creds["refresh_token"])
        log.debug("Loaded org credentials for org=%s", org_id)
    else:
        log.debug("No org credentials found for org=%s", org_id)
    return creds


def list_org_ids():
    """Return the org_ids of every org with stored credentials.

    Used by operational sweeps (e.g. `python -m quopilot.reseed`) to re-seed each
    active org's cache namespace under its OWN identity. Reads only the `org_id`
    projection — never decrypts refresh tokens."""
    return [
        doc["org_id"]
        for doc in get_org_credentials().find({}, {"_id": 0, "org_id": 1})
        if doc.get("org_id")
    ]


def ensure_org_credentials_indexes():
    """Create indexes for org credentials collection."""
    get_org_credentials().create_index("org_id", unique=True)
    # DEFERRED (retention step 2, intentional — not an oversight): a TTL index on
    # `last_used_at` (config.ORG_CREDENTIALS_RETENTION_SECONDS, 180 days of
    # inactivity) is NOT added here yet. These rows hold LIVE encrypted refresh
    # tokens; enabling the TTL before we've confirmed `last_used_at` is being
    # written on every refresh-token exchange in production would purge the
    # tokens of actively-used orgs and silently break their API access. Step 1
    # (this PR) lands the `last_used_at` write + store-time backfill; add the TTL
    # index only after prod telemetry confirms last_used_at coverage.
    log.debug("Ensured org_credentials indexes")
