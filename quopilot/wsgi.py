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

from quopilot import config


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


_materialize_private_key()


# Index setup runs AFTER key materialization in case any index work needs
# Salesforce auth (it doesn't today, but defensive ordering is free).
from quopilot.jira import ensure_escalation_indexes  # noqa: E402
from quopilot.salesforce.oauth import (  # noqa: E402
    ensure_org_credentials_indexes,
    ensure_users_indexes,
)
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
ensure_escalation_indexes()
ensure_users_indexes()
ensure_error_event_indexes()
ensure_llm_explanation_indexes()
ensure_explanation_feedback_indexes()
ensure_disagreement_indexes()

log.info("Cache backend: %s (TTL: %ss)", config.CACHE_BACKEND, config.CACHE_TTL)
log.info("Multi-tenant mode: rules sync lazily on first request per org")

app = create_app()
