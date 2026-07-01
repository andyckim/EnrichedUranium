"""Application-layer encryption for Salesforce refresh tokens at rest.

Refresh tokens are bearer credentials granting standing API access to a
customer's entire org. We Fernet-encrypt them before they touch Mongo and
decrypt on read. A versioned "v1:" prefix lets the scheme evolve (e.g. a
future v2 KMS-envelope format) and marks a value as ciphertext.

Decryption is STRICT and fail-closed: a stored value MUST carry the "v1:"
prefix. The org_credentials collection has never held anything but ciphertext
(there is no legacy plaintext to preserve), so a non-"v1:" value is a bug or a
tampered row, not a token to trust - we raise rather than hand an unencrypted
value on to Salesforce.
"""

import logging

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from quopilot import config

log = logging.getLogger("quopilot.salesforce.token_crypto")

_PREFIX = "v1:"
_fernet: MultiFernet | None = None


def _get_fernet() -> MultiFernet | None:
    """Build a MultiFernet from config.SF_TOKEN_ENC_KEY, or None if unset.

    The key may be a comma-separated list (newest first) for rotation: we
    encrypt with the first key and decrypt with any, so rotating is
    `new,old` -> re-auth/backfill -> drop `old`. Memoized; tests reset
    `_fernet` after mutating config.SF_TOKEN_ENC_KEY.
    """
    global _fernet
    if _fernet is None and config.SF_TOKEN_ENC_KEY:
        keys = [k.strip() for k in config.SF_TOKEN_ENC_KEY.split(",") if k.strip()]
        _fernet = MultiFernet([Fernet(k.encode()) for k in keys])
    return _fernet


def is_encrypted(stored: str) -> bool:
    """True if `stored` carries the versioned ciphertext prefix."""
    return isinstance(stored, str) and stored.startswith(_PREFIX)


def encrypt_token(plaintext: str) -> str:
    """Return 'v1:<fernet-token>'.

    If no key is configured, return the plaintext unchanged and log a loud
    warning (a dev/CI convenience only; production MUST set SF_TOKEN_ENC_KEY).
    """
    f = _get_fernet()
    if f is None:
        log.warning("SF_TOKEN_ENC_KEY not set - storing refresh token as PLAINTEXT")
        return plaintext
    return _PREFIX + f.encrypt(plaintext.encode()).decode()


def decrypt_token(stored: str) -> str:
    """Decrypt a 'v1:'-prefixed token; raise loudly on anything else.

    Strict by design: the store only ever holds 'v1:' ciphertext, so a value
    without the prefix is treated as corruption/tampering and rejected rather
    than passed through as if it were a usable plaintext token. A configured
    but wrong key, or a missing key against ciphertext, also raises - we never
    silently return garbage that would be sent to Salesforce as a bogus token.
    """
    if not is_encrypted(stored):
        raise RuntimeError(
            "Refresh token is not encrypted (missing 'v1:' prefix); refusing to use it"
        )
    f = _get_fernet()
    if f is None:
        raise RuntimeError("Encrypted refresh token found but SF_TOKEN_ENC_KEY is not set")
    try:
        return f.decrypt(stored[len(_PREFIX):].encode()).decode()
    except InvalidToken as e:
        raise RuntimeError("Failed to decrypt refresh token (wrong SF_TOKEN_ENC_KEY?)") from e
