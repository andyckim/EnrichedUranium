"""
Append-only log of SF/quopilot disagreement events. Two kinds:

  'false_negative' — Salesforce returned a validation error on save, but the
                     quopilot evaluator found zero triggered rules for the
                     same record state. The dangerous direction: a silent
                     miss means the user hits a save-time surprise we should
                     have caught proactively.

  'false_positive' — quopilot predicted failing rules at health-check time
                     (via /api/quote-health), but the user successfully
                     saved the record without observing an SF error toast.
                     The noisy direction: warns the user about a rule that
                     wouldn't have fired, eroding trust in the indicator.

Wired in from two places:
  - rules/validation.py:_log_evaluator_disagreement_diagnostic
      Calls record_disagreement(kind='false_negative', ...) after dumping
      the per-branch diagnostic to the log.
  - server.py:/api/save-completed
      Extension fires this after observing a successful save (no error
      toast within N seconds). Backend looks up the last health-check
      prediction for that (org, record_id) and, if non-empty, records FP.

Fire-and-forget writer (same pattern as feedback.py and error_events): a
small thread pool absorbs request bursts, exceptions are logged at WARNING
and swallowed so the request path never blocks on disagreement persistence.

TTL: 30 days. Disagreements are debugging artifacts, not long-term records.

Privacy: the persisted record_state is redacted by '_redact_record', which
always drops underscore-prefixed request-scope metadata and the `attributes`
block, then applies the mode from config.DISAGREEMENT_FIELD_REDACTION (via the
shared quopilot.privacy.mask_record helper):

  "rule-fields" (default, redact-on): keep only the values of the fields the
      involved rule(s) reference — the caller passes that set as
      `allowlist_fields`; every other field is retained by name but its value
      collapses to a shape token. SF errors fire on the user's UNSAVED page
      edits, so the rule-referenced values are the diagnostic signal (and are
      irrecoverable from the saved SF record); the unrelated scraped fields are
      the sensitive bulk and get masked.
  "<comma,separated,API,names>": static allowlist — keep exactly those values.
  "off": legacy truncate-only (no masking), for local debugging.

Kept string values are still truncated to 200 chars.
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from quopilot import config
from quopilot.privacy import mask_record
from quopilot.storage.db import get_disagreements

log = logging.getLogger("quopilot.storage.disagreements")

_writer = ThreadPoolExecutor(max_workers=2, thread_name_prefix='disagreement-writer')

_TTL_SECONDS = 30 * 24 * 60 * 60

VALID_KINDS = {"false_negative", "false_positive"}


def ensure_disagreement_indexes():
    """Create indexes for the disagreements collection. Idempotent."""
    coll = get_disagreements()
    coll.create_index("timestamp", expireAfterSeconds=_TTL_SECONDS)
    # Triage queries: most recent disagreements per org/kind
    coll.create_index([("org_id", 1), ("kind", 1), ("timestamp", -1)])
    # Rule-attribution queries: which rules drive the most disagreements
    coll.create_index([("org_id", 1), ("rule_names", 1), ("timestamp", -1)])
    # De-dup: a single record state shouldn't generate the same disagreement
    # over and over within a short window. Caller is expected to hash and pass
    # `dedup_key`; we add a unique partial index when present.
    coll.create_index(
        [("dedup_key", 1)],
        unique=True,
        partialFilterExpression={"dedup_key": {"$exists": True}},
    )
    # Triage: skip already-triaged rows on re-runs.
    coll.create_index([("triage.status", 1), ("timestamp", -1)])
    log.debug("Ensured disagreements indexes (TTL %ds)", _TTL_SECONDS)


def load_untriaged(org_id=None, limit=200):
    """Return disagreement docs that haven't been triaged yet (no `triage`
    field), oldest first so the backlog drains in order. Read-only."""
    query = {"triage": {"$exists": False}}
    if org_id:
        query["org_id"] = org_id
    return list(
        get_disagreements().find(query).sort("timestamp", 1).limit(limit)
    )


def annotate_triage(doc_id, triage):
    """Attach a triage result to one disagreement doc, in place. `triage` is a
    dict (status, bug_class, root_cause, actionability, proposed_fix, source,
    triaged_at). Returns the modified count."""
    from datetime import datetime, timezone
    triage = {**triage, "triaged_at": datetime.now(timezone.utc)}
    res = get_disagreements().update_one({"_id": doc_id}, {"$set": {"triage": triage}})
    return res.modified_count


def record_disagreement(*, kind, org_id, object_type, record_id,
                        sf_error_messages=None, quopilot_errors=None,
                        rule_names=None, record_state=None,
                        salesforce_user_id=None, dedup_key=None,
                        branch_eval_trace=None, allowlist_fields=None):
    """Fire-and-forget insert into disagreements.

    No-ops without an org_id — same rule as error_events. Without tenant
    attribution the row can't be triaged or aggregated.

    Args:
        kind: 'false_negative' | 'false_positive'
        org_id: tenant identifier (required)
        object_type: SF object API name (e.g., 'SBQQ__Quote__c')
        record_id: SF record Id; None for new-record evaluations
        sf_error_messages: list of strings SF reported (FN only; None for FP)
        quopilot_errors: list of {rule, message, branches} quopilot returned
        rule_names: flat list of rule names involved (for index lookups)
        record_state: dict of field values at evaluation time (will be redacted)
        salesforce_user_id: who hit the disagreement (for triage notification)
        dedup_key: optional hash; same key within TTL writes once
        branch_eval_trace: optional per-branch eval results, e.g.
            [{'rule': 'X', 'branch_index': 5, 'evaluator_result': False}, ...]
        allowlist_fields: optional set of API names whose values are kept when
            config.DISAGREEMENT_FIELD_REDACTION is "rule-fields" (the involved
            rules' referenced-field union). None → fall back to the config mode.
    """
    if not org_id:
        return
    if kind not in VALID_KINDS:
        log.warning("Refusing to record disagreement with invalid kind=%r", kind)
        return

    doc = {
        "kind": kind,
        "org_id": org_id,
        "object_type": object_type,
        "record_id": record_id,
        "sf_error_messages": list(sf_error_messages or []),
        "quopilot_errors": _summarize_errors(quopilot_errors or []),
        "rule_names": sorted(set(rule_names or [])),
        "record_state": _redact_record(record_state or {}, allowlist_fields),
        "salesforce_user_id": salesforce_user_id,
        "branch_eval_trace": branch_eval_trace or [],
        "timestamp": datetime.now(timezone.utc),
    }
    if dedup_key:
        doc["dedup_key"] = dedup_key

    _writer.submit(_write_disagreement, doc)


def _write_disagreement(doc):
    try:
        get_disagreements().insert_one(doc)
    except Exception as e:
        # DuplicateKeyError on dedup_key is expected and benign — same record
        # state, same disagreement, already logged. Anything else gets surfaced
        # at WARNING but never propagated to the request.
        msg = str(e)
        if "duplicate key" in msg.lower() or "E11000" in msg:
            log.debug("Disagreement already logged for dedup_key=%s", doc.get("dedup_key"))
            return
        log.warning("Failed to record disagreement (kind=%s, org=%s): %s",
                    doc.get("kind"), doc.get("org_id"), e)


def _summarize_errors(errors):
    """Shrink the full error dicts to {rule, message} pairs for storage.
    Full per-branch detail lives in branch_eval_trace when triage needs it."""
    summary = []
    for e in errors:
        summary.append({
            "rule": e.get("rule"),
            "message": (e.get("message") or e.get("error_message") or "")[:300],
        })
    return summary


def _redact_record(record, allowlist_fields=None):
    """Minimize the record for storage.

    Always drops underscore-prefixed request-scope metadata (_prior,
    _hydrated_fields, _field_types) and the `attributes` block — these are
    request-scoped state, not persistent record content, so they pollute the
    log without aiding triage. Then applies the redaction mode from
    config.DISAGREEMENT_FIELD_REDACTION (via the shared privacy.mask_record):

      "rule-fields" (default): keep only the values of `allowlist_fields` (the
          fields the involved rule(s) reference); every other field is retained
          by name but its value collapses to a shape token. With no
          allowlist_fields, all values are masked (redact-on default).
      "<comma,separated,API,names>": static allowlist — keep exactly those.
      "off": legacy truncate-only (no masking); local debugging.

    Kept string values are still truncated to 200 chars by mask_record.
    """
    cleaned = {
        k: v for k, v in record.items()
        if not (isinstance(k, str) and k.startswith("_")) and k != "attributes"
    }

    mode = (config.DISAGREEMENT_FIELD_REDACTION or "").strip()
    if mode == "off":
        return mask_record(cleaned)
    if mode == "rule-fields":
        return mask_record(cleaned, allowlist=set(allowlist_fields or ()))
    # Otherwise: an explicit comma-separated static allowlist of API names.
    static = {f.strip() for f in mode.split(",") if f.strip()}
    return mask_record(cleaned, allowlist=static)
