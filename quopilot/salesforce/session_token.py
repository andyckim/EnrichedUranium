"""Stateless HS256 JWT session tokens for request authentication.

A session token is minted at the OAuth callback - the only point where the
server holds a Salesforce-verified identity - and sent by the extension as
`Authorization: Bearer <token>` on every /api call. A before_request gate
(server/__init__.py) verifies the signature + expiry and sets g.sf_user_id /
g.org_id, so no endpoint has to trust a client-supplied identity header.

STATELESS by design: the signing key derives from FLASK_SECRET_KEY, which every
gunicorn worker shares, so any worker can verify a token any other minted -
there is NO per-process/shared-memory state in the auth path (the same property
the OAuth state cookie relies on; a per-worker dict is the exact bug that broke
~50% of logins with PKCE _pending_verifiers). The signing key is domain-
separated from the OAuth-state-cookie key via HKDF (info label below), so the
two credentials can never be confused even though both root in FLASK_SECRET_KEY.

Claims: {sub: sf_user_id, org: organization_id, iat, exp, v}. sf_user_id and
org_id are NOT secrets (the token is signed, not encrypted). This codec is a
pure serializer: a None org_id is carried faithfully through mint/verify. It is
the auth gate (server/__init__.py) that rejects a null-org token with 401 no_org
- a real org is required everywhere downstream (the `_global` fallback is
retired). 'v' is a forward-compat epoch seam for hard revocation - dormant in v1
(see verify_session_token).
"""

import logging
from datetime import datetime, timedelta, timezone

import jwt
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from quopilot import config

log = logging.getLogger("quopilot.salesforce.session_token")

_ALGORITHM = "HS256"

# HKDF domain-separation label. Bump the version suffix only if the token format
# changes in a backward-incompatible way (it would invalidate every live token).
_KDF_INFO = b"quopilot-session-v1"

# Stamped into every token as the 'v' claim. The revocation seam in
# verify_session_token would reject tokens with a 'v' below the current epoch;
# it is intentionally not enforced in v1 (soft revocation only).
SESSION_TOKEN_VERSION = 1


def _signing_key() -> bytes:
    """Return the HMAC signing key for session tokens.

    Prefers an explicit config.SESSION_SIGNING_KEY override; otherwise derives a
    domain-separated 32-byte key from FLASK_SECRET_KEY via HKDF so the session
    key differs from the OAuth-state-cookie key (which uses a plain SHA-256 of
    the same secret). Derived per call (cheap) so tests that patch
    FLASK_SECRET_KEY / SESSION_SIGNING_KEY take effect without a module reload.
    """
    if config.SESSION_SIGNING_KEY:
        return config.SESSION_SIGNING_KEY.encode("utf-8")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=_KDF_INFO,
    ).derive(config.FLASK_SECRET_KEY.encode("utf-8"))


def mint_session_token(sf_user_id, org_id) -> str:
    """Mint a signed session token binding (sf_user_id, org_id) to the server.

    Called only at the OAuth callback (or the refresh/transitional-upgrade
    endpoints), from the Salesforce-verified identity. org_id=None is preserved
    as JSON null in the token and resolves back to None on verify.
    """
    now = datetime.now(timezone.utc)
    claims = {
        "sub": sf_user_id,
        "org": org_id,
        "iat": now,
        "exp": now + timedelta(seconds=config.SESSION_TTL_SECONDS),
        "v": SESSION_TOKEN_VERSION,
    }
    return jwt.encode(claims, _signing_key(), algorithm=_ALGORITHM)


def verify_session_token(token) -> dict | None:
    """Verify a session token's signature + expiry.

    Returns {"sf_user_id", "org_id"} on success, or None when the token is
    absent, expired, tampered with, or signed with a different key. Callers
    treat None as "unauthenticated".
    """
    if not token:
        return None
    try:
        claims = jwt.decode(token, _signing_key(), algorithms=[_ALGORITHM])
    except jwt.InvalidTokenError:
        return None

    # Revocation seam (dormant in v1): a future hard-revocation check would load
    # the user's/org's current epoch from Mongo and reject a token whose 'v' is
    # below it, e.g.:
    #     if claims.get("v", 0) < current_epoch(claims["sub"]): return None
    # It is intentionally NOT enforced on the hot path today - v1 uses soft
    # revocation only (short TTL + the client dropping the token on logout) so
    # verification stays lookup-free. Keep this a comment, not a Mongo call.

    return {"sf_user_id": claims.get("sub"), "org_id": claims.get("org")}
