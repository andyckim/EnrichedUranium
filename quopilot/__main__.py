"""Dev-only entry point: `python -m quopilot`.

Runs Flask's single-threaded dev server with debug=True. Suitable for local
development only. Production uses gunicorn against quopilot.wsgi:app via the
Dockerfile / Procfile — see docs/deploy.md.
"""

import logging

from quopilot import config

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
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

# start_watcher()

app = create_app()
app.run(port=5001, debug=True)
