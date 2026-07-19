"""Explain endpoints: convert a Salesforce error toast (or proactive health check)
into a per-error / per-line explanation for the extension to render.

Routes:
    POST /api/explain                 — validation rule failure
    POST /api/quote-health            — proactive "what would fail if I save now?"
    POST /api/explain-product-error   — CPQ product-rule toast
    POST /api/explain-pricing         — CPQ pricing trace (state mutation explainer)

All four share the same auth model: org_id resolved from X-Salesforce-Id,
subscription gated via _check_subscription, salesforce_user_id surfaced for
attribution.
"""

import json
import logging

from flask import Blueprint, Response, jsonify, request

from quopilot import config, sanitize
from quopilot.rules.pricing import process_pricing_payload
from quopilot.rules.product import process_product_error
from quopilot.rules.validation import (
    process_health_payload,
    process_payload,
    stream_health_payload,
)

from .deps import _check_subscription, _resolve_org_id, _resolve_sf_user_id

log = logging.getLogger("quopilot.server")

bp = Blueprint("explain", __name__, url_prefix="/api")


@bp.route("/explain", methods=["POST", "OPTIONS"])
def explain():
    """Accept a validation-error payload from the extension and return explanations."""
    if request.method == "OPTIONS":
        return "", 204

    payload = request.get_json()
    if not payload:
        log.warning("POST /api/explain — empty payload")
        return jsonify({"error": "Missing JSON payload"}), 400

    try:
        if payload.get("objectType"):
            payload["objectType"] = sanitize.object_type(payload["objectType"])
        if payload.get("recordId"):
            payload["recordId"] = sanitize.salesforce_id(payload["recordId"])
    except ValueError as e:
        log.warning("POST /api/explain — invalid input: %s", e)
        return jsonify({"error": str(e)}), 400

    object_type = payload.get("objectType", "unknown")
    record_id = payload.get("recordId", "unknown")
    log.info("POST /api/explain — objectType=%s recordId=%s", object_type, record_id)

    try:
        org_id = _resolve_org_id()
        denied = _check_subscription(org_id)
        if denied:
            return denied
        result = process_payload(payload, org_id=org_id, salesforce_user_id=_resolve_sf_user_id())
        error_count = len(result.get("errors", [])) if isinstance(result, dict) else 0
        log.info("POST /api/explain — returned %d error(s)", error_count)
        return jsonify(result)
    except Exception as e:
        log.exception("POST /api/explain — failed")
        return jsonify({"error": str(e)}), 500


@bp.route("/quote-health", methods=["POST", "OPTIONS"])
def quote_health():
    """Return a health score for the current quote field state."""
    if request.method == "OPTIONS":
        return "", 204
    if not config.QUOTE_HEALTH_ENABLED:
        return jsonify({"error": "feature_disabled"}), 404

    payload = request.get_json()
    if not payload:
        return jsonify({"error": "Missing JSON payload"}), 400

    try:
        if payload.get("objectType"):
            payload["objectType"] = sanitize.object_type(payload["objectType"])
        if payload.get("recordId"):
            payload["recordId"] = sanitize.salesforce_id(payload["recordId"])
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    # Gates shared by both modes (streaming and non-streaming): org resolution,
    # subscription, and rep attribution run once, above the branch.
    org_id = _resolve_org_id()
    denied = _check_subscription(org_id)
    if denied:
        return denied
    salesforce_user_id = _resolve_sf_user_id()

    # Opt-in streaming: a client asks for the live phase/result feed by sending
    # `Accept: application/x-ndjson`. Every other client gets today's single-JSON
    # response byte-for-byte unchanged (backward-compat pin).
    wants_stream = "application/x-ndjson" in (request.headers.get("Accept") or "")

    if not wants_stream:
        try:
            result = process_health_payload(payload, org_id=org_id,
                                            salesforce_user_id=salesforce_user_id)
            return jsonify(result)
        except Exception as e:
            log.exception("POST /api/quote-health — failed")
            return jsonify({"error": str(e)}), 500

    def _gen():
        for event in stream_health_payload(payload, org_id=org_id,
                                           salesforce_user_id=salesforce_user_id):
            yield json.dumps(event, separators=(",", ":")) + "\n"

    resp = Response(_gen(), mimetype="application/x-ndjson")
    # Defeat proxy/nginx buffering so phases reach the extension as they happen.
    resp.headers["X-Accel-Buffering"] = "no"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@bp.route("/explain-product-error", methods=["POST", "OPTIONS"])
def explain_product_error():
    """Match a CPQ product rule toast to its rule and return an explanation."""
    if request.method == "OPTIONS":
        return "", 204
    if not config.PRODUCT_RULES_ENABLED:
        return jsonify({"error": "feature_disabled"}), 404

    payload = request.get_json()
    if not payload:
        log.warning("POST /api/explain-product-error — empty payload")
        return jsonify({"error": "Missing JSON payload"}), 400

    if payload.get("errorMessage"):
        payload["errorMessage"] = sanitize.text(payload["errorMessage"], max_len=500)

    error_msg = (payload.get("errorMessage") or "")[:80]
    log.info("POST /api/explain-product-error — errorMessage='%s'", error_msg)

    try:
        org_id = _resolve_org_id()
        denied = _check_subscription(org_id)
        if denied:
            return denied
        result = process_product_error(payload, org_id=org_id, salesforce_user_id=_resolve_sf_user_id())
        error_count = len(result.get("errors", []))
        log.info("POST /api/explain-product-error — matched %d rule(s)", error_count)
        return jsonify(result)
    except Exception as e:
        log.exception("POST /api/explain-product-error — failed")
        return jsonify({"error": str(e)}), 500


@bp.route("/explain-pricing", methods=["POST", "OPTIONS"])
def explain_pricing():
    """Compute a per-line pricing trace ('why is this priced this way?').

    Distinct from /api/explain (validation errors) and /api/explain-product-error
    (CPQ product rule toasts) because pricing is a state-mutation explainer:
    the response is a per-line, per-field list of which rules touched which
    values rather than a per-error condition list. Same auth model — org_id
    resolved from X-Salesforce-Id, subscription gate enforced.
    """
    if request.method == "OPTIONS":
        return "", 204
    if not config.PRICING_RULES_ENABLED:
        return jsonify({"error": "feature_disabled"}), 404

    payload = request.get_json()
    if not payload:
        log.warning("POST /api/explain-pricing — empty payload")
        return jsonify({"error": "Missing JSON payload"}), 400

    try:
        if payload.get("objectType"):
            payload["objectType"] = sanitize.object_type(payload["objectType"])
        if payload.get("recordId"):
            payload["recordId"] = sanitize.salesforce_id(payload["recordId"])
    except ValueError as e:
        log.warning("POST /api/explain-pricing — invalid input: %s", e)
        return jsonify({"error": str(e)}), 400

    line_count = len(payload.get("lines") or [])
    log.info("POST /api/explain-pricing — recordId=%s lines=%d",
             payload.get("recordId", "unknown"), line_count)

    try:
        org_id = _resolve_org_id()
        denied = _check_subscription(org_id)
        if denied:
            return denied
        result = process_pricing_payload(payload, org_id=org_id)
        line_count = len(result.get("lines", []))
        trace_count = sum(
            sum(len(v) for v in lr.get("field_traces", {}).values())
            for lr in result.get("lines", [])
        )
        log.info("POST /api/explain-pricing — returned %d line(s), %d trace entr(ies)",
                 line_count, trace_count)
        return jsonify(result)
    except Exception as e:
        log.exception("POST /api/explain-pricing — failed")
        return jsonify({"error": str(e)}), 500
