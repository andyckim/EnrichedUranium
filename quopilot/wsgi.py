"""Gunicorn entry point. Production runs `gunicorn quopilot.wsgi:app`.

This module differs from __main__.py in two deliberate ways:

1. It does NOT call app.run() — gunicorn owns the server loop in production.
   __main__.py runs Flask's single-threaded dev server, suitable only for
   `python -m quopilot` during local development.

2. Indexes are ensured at import time. Each gunicorn worker re-runs them on
   fork, which is wasted work but cheap (Mongo's ensure_index is a no-op when
   the index already exists). --preload would let the master run them once
   and fork workers off the result, but PyMongo connections aren't fork-safe
   so we accept the duplication.
"""

import logging

from quopilot import config
from quopilot.jira import ensure_escalation_indexes
from quopilot.salesforce.oauth import (
    ensure_org_credentials_indexes,
    ensure_users_indexes,
)
from quopilot.server import create_app
from quopilot.storage.cache import (
    ensure_llm_explanation_indexes,
    ensure_pricing_indexes,
    ensure_product_indexes,
    ensure_validation_indexes,
)
from quopilot.storage.disagreements import ensure_disagreement_indexes
from quopilot.storage.events import ensure_error_event_indexes
from quopilot.storage.feedback import ensure_explanation_feedback_indexes
from quopilot.storage.llm_fallbacks import ensure_llm_fallback_indexes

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
ensure_llm_fallback_indexes()

log.info("Cache backend: %s (TTL: %ss)", config.CACHE_BACKEND, config.CACHE_TTL)
log.info("Multi-tenant mode: rules sync lazily on first request per org")

app = create_app()
