"""
Append-only log of user thumbs up/down on rendered branch explanations.

Each rendered branch carries a `source` tag ('deterministic' | 'llm'); the
extension only shows the feedback UI on LLM-tagged branches because the
deterministic path is text-derived from the rule and isn't subject to model
drift worth measuring.

Identity per row: (org_id, rule_name, branch_index, salesforce_user_id) — the
same tuple used by error_events for branch aggregation, so feedback rows can
be joined to event rows on (rule_name, branches.index).

Writes are fire-and-forget on the same pattern as error_events: a small
thread pool absorbs request bursts, exceptions are logged at WARNING and
swallowed. The feedback POST returns success as soon as the row is queued.

TTL: 90 days, enforced by an index on `timestamp`.
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from quopilot.storage.db import get_explanation_feedback

log = logging.getLogger("quopilot.storage.feedback")

_feedback_executor = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix='feedback-writer',
)

_TTL_SECONDS = 90 * 24 * 60 * 60  # 90 days

# Whitelist — guard against malformed payloads writing junk into the column we
# aggregate on. Anything outside this set is rejected at the API layer.
VALID_VERDICTS = {"agree", "disagree"}
VALID_SOURCES = {"deterministic", "llm"}


def ensure_explanation_feedback_indexes():
    """Create indexes for explanation_feedback. Idempotent."""
    coll = get_explanation_feedback()
    coll.create_index("timestamp", expireAfterSeconds=_TTL_SECONDS)
    coll.create_index([("org_id", 1), ("timestamp", -1)])
    # Primary aggregation axis: per-(rule, branch) agree/disagree counts.
    coll.create_index([("org_id", 1), ("rule_name", 1), ("branch_index", 1), ("timestamp", -1)])
    log.debug("Ensured explanation_feedback indexes (TTL %ds)", _TTL_SECONDS)


def record_feedback(*, org_id, rule_name, branch_index, verdict,
                    source=None, salesforce_user_id=None, record_id=None):
    """Fire-and-forget insert into explanation_feedback.

    No-ops without an org_id or rule_name — same rule as error_events: an event
    with no tenant attribution can't be aggregated and would just bloat storage.

    Caller is expected to have validated `verdict` and `source` against the
    whitelists before calling; this function asserts as a defensive backstop.
    """
    if not org_id or not rule_name:
        return
    if verdict not in VALID_VERDICTS:
        log.warning("Refusing to record feedback with invalid verdict=%r", verdict)
        return
    if source is not None and source not in VALID_SOURCES:
        log.warning("Refusing to record feedback with invalid source=%r", source)
        return
    if not isinstance(branch_index, int):
        log.warning("Refusing to record feedback with non-integer branch_index=%r", branch_index)
        return

    doc = {
        "org_id": org_id,
        "rule_name": rule_name,
        "branch_index": branch_index,
        "verdict": verdict,
        "source": source,
        "salesforce_user_id": salesforce_user_id,
        "record_id": record_id,
        "timestamp": datetime.now(timezone.utc),
    }
    _feedback_executor.submit(_write_feedback, doc)


def _write_feedback(doc):
    try:
        get_explanation_feedback().insert_one(doc)
    except Exception as e:
        log.warning(
            "Failed to record feedback (rule=%s, org=%s): %s",
            doc.get("rule_name"), doc.get("org_id"), e,
        )
