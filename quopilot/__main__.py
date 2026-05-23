"""Entry point: python -m quopilot"""

import logging

from quopilot import config

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
from quopilot.server import app
from quopilot.storage.cache import (
    ensure_product_indexes,
    ensure_validation_indexes,
    ensure_llm_explanation_indexes,
    ensure_pricing_indexes,
)
from quopilot.storage.events import ensure_error_event_indexes
from quopilot.storage.feedback import ensure_explanation_feedback_indexes
from quopilot.storage.disagreements import ensure_disagreement_indexes
from quopilot.salesforce.oauth import ensure_org_credentials_indexes
from quopilot.rules.watcher import start_watcher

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

# start_watcher()

app.run(port=5001, debug=True)
