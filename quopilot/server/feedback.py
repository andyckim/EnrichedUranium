"""Feedback + reporting endpoints: thumbs on rendered branches, error escalations
to Jira, and the "save succeeded" health-check confirmation hook.

Routes:
    POST /api/feedback           — thumbs up/down on an LLM-rewritten branch
    POST /api/report-error       — create a Jira ticket for an unfixable error
    POST /api/save-completed     — extension fires this after a successful save
    GET  /api/escalations        — list a user's Jira tickets w/ current status
"""

import logging

from flask import Blueprint, jsonify, request

from quopilot import sanitize
from quopilot.jira import create_jira_ticket, get_user_escalations

from .deps import _resolve_org_id, _resolve_sf_user_id

log = logging.getLogger("quopilot.server")

bp = Blueprint("feedback", __name__, url_prefix="/api")


@bp.route("/report-error", methods=["POST", "OPTIONS"])
def report_error():
    """Create a Jira ticket for an escalated validation error."""
    if request.method == "OPTIONS":
        return "", 204

    payload = request.get_json()
    if not payload:
        log.warning("POST /api/report-error — empty payload")
        return jsonify({"error": "Missing JSON payload"}), 400

    try:
        if payload.get("recordId"):
            payload["recordId"] = sanitize.salesforce_id(payload["recordId"])
        if payload.get("rule"):
            payload["rule"] = sanitize.text(payload["rule"], max_len=255)
        if payload.get("objectType"):
            payload["objectType"] = sanitize.object_type(payload["objectType"])
        if payload.get("errorMessage"):
            payload["errorMessage"] = sanitize.text(payload["errorMessage"], max_len=500)
    except ValueError as e:
        log.warning("POST /api/report-error — invalid input: %s", e)
        return jsonify({"error": str(e)}), 400

    rule = payload.get("rule") or "unmatched"
    record_id = payload.get("recordId", "unknown")
    log.info("POST /api/report-error — rule='%s' recordId=%s", rule, record_id)

    try:
        org_id = _resolve_org_id()
        result = create_jira_ticket(
            record_id=payload.get("recordId"),
            rule=payload.get("rule"),
            all_fields=payload.get("allFields", []),
            # Attribute the escalation to the VERIFIED caller (auth gate), never
            # a client-supplied body id - otherwise an authenticated caller could
            # poison another user's escalations list (read by salesforce_id).
            salesforce_id=_resolve_sf_user_id(),
            org_id=org_id,
            # object_type scopes the ticket's field table to the fired rule's
            # referenced fields; when absent, the table is omitted (privacy-safe).
            object_type=payload.get("objectType"),
            error_message=payload.get("errorMessage"),
        )
        log.info("POST /api/report-error — created Jira ticket %s", result.get("key"))
        return jsonify(result)
    except Exception as e:
        log.exception("POST /api/report-error — failed")
        return jsonify({"error": str(e)}), 500


@bp.route("/save-completed", methods=["POST", "OPTIONS"])
def save_completed():
    """Extension hook: signal that a record saved without an SF error toast.

    Payload: {objectType, recordId}

    Looks up the most recent /api/quote-health prediction for this record. If
    we predicted any failing rules, that's a false positive — we warned the
    user but SF didn't actually fire on save. Logs a `false_positive` row to
    the disagreements collection. Returns {logged: bool, rule_names: [...]}.

    No-op (silently) when there's no cached prediction — the user may have
    saved a record we never proactively health-checked, or the prediction
    expired (>10 min stale).

    Extension wiring: fire this after observing a save success — either the
    "Quote saved" lightning toast, navigation away from the edit page, or a
    timeout after a save click with no error toast surfacing.
    """
    if request.method == "OPTIONS":
        return "", 204

    payload = request.get_json() or {}
    try:
        object_type = sanitize.object_type(payload["objectType"]) if payload.get("objectType") else None
        record_id = sanitize.salesforce_id(payload["recordId"]) if payload.get("recordId") else None
    except (ValueError, KeyError) as e:
        return jsonify({"error": str(e)}), 400

    if not record_id:
        return jsonify({"error": "recordId required"}), 400

    try:
        org_id = _resolve_org_id()
        from quopilot.rules.validation import report_save_completed
        result = report_save_completed(
            org_id=org_id, object_type=object_type, record_id=record_id,
            salesforce_user_id=_resolve_sf_user_id(),
        )
        if result:
            return jsonify({"logged": True, **result})
        return jsonify({"logged": False})
    except Exception as e:
        log.exception("POST /api/save-completed — failed")
        return jsonify({"error": str(e)}), 500


@bp.route("/feedback", methods=["POST", "OPTIONS"])
def feedback():
    """Record a thumbs up/down on a rendered branch explanation.

    Payload: {rule, branch_index, verdict: 'agree'|'disagree', source: 'llm'|'deterministic',
              recordId?: <SF id>}

    Branch identity is (rule, branch_index) — same contract as error_events. The
    extension only renders the feedback UI on LLM-tagged branches today, but the
    endpoint accepts both `source` values so we can extend the UI later without
    a backend change. org_id and salesforce_user_id come from the verified auth
    gate (g), mirroring /api/explain.
    """
    if request.method == "OPTIONS":
        return "", 204

    payload = request.get_json()
    if not payload:
        log.warning("POST /api/feedback — empty payload")
        return jsonify({"error": "Missing JSON payload"}), 400

    rule = payload.get("rule")
    branch_index = payload.get("branch_index")
    verdict = payload.get("verdict")
    source = payload.get("source")
    record_id = payload.get("recordId")

    from quopilot.storage.feedback import VALID_SOURCES, VALID_VERDICTS, record_feedback

    if not rule or not isinstance(rule, str):
        return jsonify({"error": "Missing or invalid 'rule'"}), 400
    if not isinstance(branch_index, int):
        return jsonify({"error": "Missing or invalid 'branch_index' (must be int)"}), 400
    if verdict not in VALID_VERDICTS:
        return jsonify({"error": f"Invalid 'verdict' (must be one of {sorted(VALID_VERDICTS)})"}), 400
    if source is not None and source not in VALID_SOURCES:
        return jsonify({"error": f"Invalid 'source' (must be one of {sorted(VALID_SOURCES)})"}), 400

    try:
        rule = sanitize.text(rule, max_len=255)
        if record_id:
            record_id = sanitize.salesforce_id(record_id)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    org_id = _resolve_org_id()
    if not org_id:
        # Without an org we can't attribute the row; return 200 to keep the
        # extension UI silent rather than surfacing an auth error on a
        # secondary action.
        log.debug("POST /api/feedback — no org resolved, skipping write")
        return jsonify({"recorded": False, "reason": "no_org"}), 200

    log.info(
        "POST /api/feedback — rule=%s branch=%d verdict=%s source=%s (org=%s)",
        rule, branch_index, verdict, source, org_id,
    )

    record_feedback(
        org_id=org_id,
        rule_name=rule,
        branch_index=branch_index,
        verdict=verdict,
        source=source,
        salesforce_user_id=_resolve_sf_user_id(),
        record_id=record_id,
    )
    return jsonify({"recorded": True}), 200


@bp.route("/escalations", methods=["GET", "OPTIONS"])
def escalations():
    """Return the caller's OWN escalated tickets, with current Jira statuses.

    Identity comes from the before_request auth gate (_resolve_sf_user_id ->
    g.sf_user_id), never a ?salesforce_id query param - a caller may only read
    their own tickets, so the query-param IDOR is closed cryptographically: you
    cannot mint a token for another user.
    """
    if request.method == "OPTIONS":
        return "", 204

    sf_id = _resolve_sf_user_id()
    if not sf_id:
        log.warning("GET /api/escalations — no authenticated identity")
        return jsonify({"error": "unauthenticated"}), 401

    log.info("GET /api/escalations — sf_id=%s", sf_id)

    try:
        result = get_user_escalations(sf_id)
        log.info("GET /api/escalations — returned %d escalation(s)", len(result))
        return jsonify(result)
    except Exception as e:
        log.exception("GET /api/escalations — failed")
        return jsonify({"error": str(e)}), 500
