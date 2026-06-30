"""Gunicorn entry point. Production runs `gunicorn quopilot.wsgi:app`.

This module differs from __main__.py in three deliberate ways:

1. It does NOT call app.run() — gunicorn owns the server loop in production.
   __main__.py runs Flask's single-threaded dev server, suitable only for
   `python -m quopilot` during local development.

2. It materializes the Salesforce JWT signing key from the `SF_PRIVATE_KEY`
   env var (set as a Fly secret) into a file on disk at the path
   config.SF_PRIVATE_KEY_FILE expects. This keeps the key OUT of the container
   image while preserving the existing file-based read path in
   quopilot/salesforce/auth.py — no auth-module refactor needed.

3. Indexes are ensured at import time. Each gunicorn worker re-runs them on
   fork, which is wasted work but cheap (Mongo's ensure_index is a no-op when
   the index already exists). --preload would let the master run them once
   and fork workers off the result, but PyMongo connections aren't fork-safe
   so we accept the duplication.
"""

import logging
import os
import sys

from quopilot import config


def _require_shared_cache_backend():
    """Refuse to boot under gunicorn with a per-process cache backend.

    Production runs multiple workers (see Dockerfile --workers). The "memory"
    backend is an in-process dict, so each worker would hold an independent
    rule cache: duplicate sync storms and answers that differ depending on
    which worker serves the request. Only "redis" (shared) or "mongodb"
    (persisted) are valid here. This is the prod-only entry point, so the dev
    server (__main__.py) is unaffected and may keep using "memory"."""
    backend = config.CACHE_BACKEND
    if backend not in ("redis", "mongodb"):
        print(
            f"ERROR: CACHE_BACKEND={backend!r} is not valid in production. "
            "gunicorn runs multiple workers, so the cache must be shared across "
            "them — set CACHE_BACKEND to 'redis' (or 'mongodb').",
            file=sys.stderr,
        )
        sys.exit(1)


def _materialize_private_key():
    """Write the SF_PRIVATE_KEY env var to the path config.SF_PRIVATE_KEY_FILE
    expects, if the env var is set and the file doesn't already exist. No-op
    locally where the file is checked into the dev environment."""
    key = os.environ.get("SF_PRIVATE_KEY")
    if not key:
        return
    path = config.SF_PRIVATE_KEY_FILE or "private.pem"
    if os.path.exists(path):
        return
    with open(path, "w") as f:
        f.write(key)
    os.chmod(path, 0o600)


_require_shared_cache_backend()
_materialize_private_key()


# Index setup runs AFTER key materialization in case any index work needs
# Salesforce auth (it doesn't today, but defensive ordering is free).
from quopilot.salesforce.oauth import ensure_org_credentials_indexes  # noqa: E402
from quopilot.server import create_app  # noqa: E402
from quopilot.storage.cache import (  # noqa: E402
    ensure_llm_explanation_indexes,
    ensure_pricing_indexes,
    ensure_product_indexes,
    ensure_validation_indexes,
)
from quopilot.storage.disagreements import ensure_disagreement_indexes  # noqa: E402
from quopilot.storage.events import ensure_error_event_indexes  # noqa: E402
from quopilot.storage.feedback import ensure_explanation_feedback_indexes  # noqa: E402

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

log = logging.getLogger("quopilot")

ensure_product_indexes()
ensure_validation_indexes()
ensure_pricing_indexes()
ensure_org_credentials_indexes()
ensure_error_event_indexes()
ensure_llm_explanation_indexes()
ensure_explanation_feedback_indexes()
ensure_disagreement_indexes()

log.info("Cache backend: %s (TTL: %ss)", config.CACHE_BACKEND, config.CACHE_TTL)
log.info("Multi-tenant mode: rules sync lazily on first request per org")

app = create_app()
