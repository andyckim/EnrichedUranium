"""Flask application and API routes."""

import json
import logging
import threading

from flask import Flask, Response, jsonify, redirect, request
from flask_cors import CORS
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from quopilot import config, sanitize
from quopilot.jira import create_jira_ticket, get_user_escalations
from quopilot.rules.pricing import process_pricing_payload, sync_pricing_rules
from quopilot.rules.product import process_product_error, sync_product_rules
from quopilot.rules.validation import (
    process_health_payload,
    process_payload,
    sync_field_metadata,
    sync_validation_rules,
)
from quopilot.salesforce.oauth import create_authorize_url, exchange_code, upsert_user
from quopilot.storage import cache
from quopilot.subscription import activate_org, get_org_subscription, is_active, subscription_info

log = logging.getLogger("quopilot.server")

app = Flask(__name__)


@app.after_request
def _allow_private_network_access(response):
    """Chrome's Private Network Access policy blocks public-origin pages
    (e.g. *.vf.force.com — the CPQ Visualforce iframe) from fetching
    loopback addresses (this dev server on localhost) unless the server
    opts in via this header on the CORS preflight.

    REGISTRATION ORDER MATTERS: flask_cors writes its own
    Access-Control-Allow-Private-Network: false on OPTIONS responses by
    default. Flask runs after_request handlers in reverse-registration
    order, so this handler must be registered BEFORE CORS(app) below in
    order to run AFTER it and overwrite flask_cors's value. set() then
    replaces any existing values with our `true`.
    See https://developer.chrome.com/blog/private-network-access-preflight."""
    response.headers.set("Access-Control-Allow-Private-Network", "true")
    return response


CORS(app, resources={r"/api/*": {"origins": "*", "methods": ["GET", "POST", "OPTIONS"], "allow_headers": ["Content-Type", "Authorization", "X-Salesforce-Id"]}})


def _resolve_org_id():
    """Look up the caller's organization_id from the X-Salesforce-Id header."""
    sf_id = request.headers.get("X-Salesforce-Id")
    if not sf_id:
        log.debug("No X-Salesforce-Id header — using global namespace")
        return None
    try:
        sf_id = sanitize.salesforce_id(sf_id)
    except ValueError:
        log.warning("Invalid X-Salesforce-Id header format — using global namespace")
        return None
    from quopilot.storage.db import get_users
    user = get_users().find_one({"salesforce_id": sf_id}, {"organization_id": 1})
    org_id = user.get("organization_id") if user else None
    if org_id:
        log.debug("Resolved org_id=%s from sf_id=%s", org_id, sf_id)
    else:
        log.warning("Could not resolve org_id for sf_id=%s (user not found)", sf_id)
    return org_id


def _resolve_sf_user_id():
    """Return the sanitized X-Salesforce-Id header, or None if absent/invalid.

    Used to attribute error events to a specific rep for the admin dashboard.
    Distinct from _resolve_org_id which does an extra Mongo lookup for the org.
    """
    sf_id = request.headers.get("X-Salesforce-Id")
    if not sf_id:
        return None
    try:
        return sanitize.salesforce_id(sf_id)
    except ValueError:
        return None


def _check_subscription(org_id):
    """Return a 403 response if the org's subscription is not active, else None."""
    sub = get_org_subscription(org_id) if org_id else None
    if not is_active(sub):
        status = subscription_info(sub)["status"]
        log.warning("Subscription check failed for org=%s (status=%s)", org_id, status)
        return jsonify({"error": "subscription_inactive", "status": status}), 403
    return None


_warmup_lock = threading.Lock()
_warmup_in_progress: set = set()


def _do_warmup_sync(org_id):
    """Sync validation rules + field metadata for any cold object types in this org.
    Idempotent: per-object cache check skips already-warm entries."""
    for object_type in config.SYNC_OBJECT_TYPES:
        if cache.load_validation_rules(object_type, org_id=org_id):
            log.debug("Cache already warm for org=%s objectType=%s — skipping", org_id, object_type)
            continue
        try:
            rule_count = sync_validation_rules(object_type, org_id=org_id)
            meta_count = sync_field_metadata(object_type, org_id=org_id)
            log.info("Warmup sync complete for org=%s objectType=%s: %d rule(s), %d field(s)",
                     org_id, object_type, rule_count, meta_count)
        except Exception as e:
            log.error("Warmup sync failed for org=%s objectType=%s: %s", org_id, object_type, e)


def _ensure_org_warmup(org_id):
    """Spawn a background sync if any SYNC_OBJECT_TYPES is cold for this org.
    Deduped per-org so a burst of concurrent /api/auth/me hits doesn't fan out to N
    parallel Tooling-API floods. Safe to call from every authenticated request — the
    precheck uses the in-process L1 cache and short-circuits when everything is warm.
    """
    if not org_id:
        return
    cold = [obj for obj in config.SYNC_OBJECT_TYPES
            if not cache.load_validation_rules(obj, org_id=org_id)]
    if not cold:
        return
    with _warmup_lock:
        if org_id in _warmup_in_progress:
            return
        _warmup_in_progress.add(org_id)

    log.info("Cold cache for org=%s, objects=%s — triggering background sync", org_id, cold)

    def _run():
        try:
            _do_warmup_sync(org_id)
        finally:
            with _warmup_lock:
                _warmup_in_progress.discard(org_id)

    threading.Thread(target=_run, daemon=True).start()


@app.route("/api/explain", methods=["POST", "OPTIONS"])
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


@app.route("/api/quote-health", methods=["POST", "OPTIONS"])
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

    try:
        org_id = _resolve_org_id()
        denied = _check_subscription(org_id)
        if denied:
            return denied
        result = process_health_payload(payload, org_id=org_id,
                                        salesforce_user_id=_resolve_sf_user_id())
        return jsonify(result)
    except Exception as e:
        log.exception("POST /api/quote-health — failed")
        return jsonify({"error": str(e)}), 500


@app.route("/api/explain-product-error", methods=["POST", "OPTIONS"])
def explain_product_error():
    """Match a CPQ product rule toast to its rule and return an explanation."""
    if request.method == "OPTIONS":
        return "", 204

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


@app.route("/api/sync-product-rules", methods=["POST", "OPTIONS"])
def sync_product():
    """Fetch all CPQ product rules from Salesforce and cache them."""
    if request.method == "OPTIONS":
        return "", 204

    log.info("POST /api/sync-product-rules — triggered")

    try:
        org_id = _resolve_org_id()
        count = sync_product_rules(org_id=org_id)
        log.info("POST /api/sync-product-rules — synced %d rule(s) (org=%s)", count, org_id or "global")
        return jsonify({"synced": count})
    except Exception as e:
        log.exception("POST /api/sync-product-rules — failed")
        return jsonify({"error": str(e)}), 500


@app.route("/api/sync-pricing-rules", methods=["POST", "OPTIONS"])
def sync_pricing():
    """Fetch all CPQ price rules + their conditions/actions from Salesforce and cache them."""
    if request.method == "OPTIONS":
        return "", 204

    log.info("POST /api/sync-pricing-rules — triggered")

    try:
        org_id = _resolve_org_id()
        count = sync_pricing_rules(org_id=org_id)
        log.info("POST /api/sync-pricing-rules — synced %d rule(s) (org=%s)", count, org_id or "global")
        return jsonify({"synced": count})
    except Exception as e:
        log.exception("POST /api/sync-pricing-rules — failed")
        return jsonify({"error": str(e)}), 500


@app.route("/api/explain-pricing", methods=["POST", "OPTIONS"])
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


@app.route("/api/sync-validation-rules", methods=["POST", "OPTIONS"])
def sync_validation():
    """Fetch validation rules and field metadata from Salesforce and cache them."""
    if request.method == "OPTIONS":
        return "", 204

    object_type = request.args.get("objectType")
    if object_type:
        try:
            object_type = sanitize.object_type(object_type)
        except ValueError as e:
            log.warning("POST /api/sync-validation-rules — invalid objectType: %s", e)
            return jsonify({"error": str(e)}), 400
    log.info("POST /api/sync-validation-rules — objectType=%s", object_type or "all cached")

    try:
        org_id = _resolve_org_id()
        rule_count = sync_validation_rules(object_type, org_id=org_id)
        meta_count = sync_field_metadata(object_type, org_id=org_id)
        log.info("POST /api/sync-validation-rules — synced %d rule(s), %d object(s) (org=%s)", rule_count, meta_count, org_id or "global")
        return jsonify({"rules_synced": rule_count, "objects_synced": meta_count})
    except Exception as e:
        log.exception("POST /api/sync-validation-rules — failed")
        return jsonify({"error": str(e)}), 500


@app.route("/api/report-error", methods=["POST", "OPTIONS"])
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
        if payload.get("salesforce_id"):
            payload["salesforce_id"] = sanitize.salesforce_id(payload["salesforce_id"])
        if payload.get("rule"):
            payload["rule"] = sanitize.text(payload["rule"], max_len=255)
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
            salesforce_id=payload.get("salesforce_id"),
            org_id=org_id,
            error_message=payload.get("errorMessage"),
        )
        log.info("POST /api/report-error — created Jira ticket %s", result.get("key"))
        return jsonify(result)
    except Exception as e:
        log.exception("POST /api/report-error — failed")
        return jsonify({"error": str(e)}), 500


@app.route("/api/save-completed", methods=["POST", "OPTIONS"])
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


@app.route("/api/feedback", methods=["POST", "OPTIONS"])
def feedback():
    """Record a thumbs up/down on a rendered branch explanation.

    Payload: {rule, branch_index, verdict: 'agree'|'disagree', source: 'llm'|'deterministic',
              recordId?: <SF id>}

    Branch identity is (rule, branch_index) — same contract as error_events. The
    extension only renders the feedback UI on LLM-tagged branches today, but the
    endpoint accepts both `source` values so we can extend the UI later without
    a backend change. org_id and salesforce_user_id are resolved from the
    X-Salesforce-Id header, mirroring /api/explain.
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


@app.route("/api/escalations", methods=["GET", "OPTIONS"])
def escalations():
    """Return all escalated tickets for a user, with current Jira statuses."""
    if request.method == "OPTIONS":
        return "", 204

    sf_id = request.args.get("salesforce_id")
    if not sf_id:
        log.warning("GET /api/escalations — missing salesforce_id")
        return jsonify({"error": "Missing salesforce_id"}), 400

    try:
        sf_id = sanitize.salesforce_id(sf_id)
    except ValueError as e:
        log.warning("GET /api/escalations — invalid salesforce_id: %s", e)
        return jsonify({"error": str(e)}), 400

    log.info("GET /api/escalations — salesforce_id=%s", sf_id)

    try:
        result = get_user_escalations(sf_id)
        log.info("GET /api/escalations — returned %d escalation(s)", len(result))
        return jsonify(result)
    except Exception as e:
        log.exception("GET /api/escalations — failed")
        return jsonify({"error": str(e)}), 500


@app.route("/api/auth/login", methods=["GET"])
def auth_login():
    """Redirect the user to the Salesforce OAuth authorization page."""
    log.info("GET /api/auth/login — initiating OAuth flow")
    url, _ = create_authorize_url()
    return redirect(url)


@app.route("/api/auth/callback", methods=["GET"])
def auth_callback():
    """Handle the OAuth callback: exchange code for tokens, upsert user, notify popup."""
    code = request.args.get("code")
    state = request.args.get("state")
    if not code:
        log.warning("GET /api/auth/callback — missing authorization code")
        return jsonify({"error": "Missing authorization code"}), 400

    try:
        code = sanitize.oauth_token(code)
        if state:
            state = sanitize.oauth_token(state)
    except ValueError as e:
        log.warning("GET /api/auth/callback — invalid token: %s", e)
        return jsonify({"error": str(e)}), 400

    log.info("GET /api/auth/callback — exchanging code (state=%s)", state)

    try:
        result = exchange_code(code, state)
        user = upsert_user(result["user"])
        log.info("GET /api/auth/callback — authenticated user %s (org=%s)",
                 user.get("username"), user.get("organization_id"))

        org_id = user.get("organization_id")
        if org_id:
            _ensure_org_warmup(org_id)
        sub = get_org_subscription(org_id) if org_id else None
        user_json = json.dumps({
            "salesforce_id": user["salesforce_id"],
            "display_name": user.get("display_name", ""),
            "email": user.get("email", ""),
            "subscription": subscription_info(sub),
        })
        return f"""
        <html><body><script>
            window.opener?.postMessage({{
                type: "sfx-login",
                user: {user_json}
            }}, "*");
            window.close();
        </script><p>Logged in. You can close this window.</p></body></html>
        """
    except Exception as e:
        log.exception("GET /api/auth/callback — failed")
        return jsonify({"error": str(e)}), 500


@app.route("/api/auth/me", methods=["GET", "OPTIONS"])
def auth_me():
    """Return the current user's profile from MongoDB using the X-Salesforce-Id header."""
    if request.method == "OPTIONS":
        return "", 204

    sf_id = request.headers.get("X-Salesforce-Id")
    if not sf_id:
        log.debug("GET /api/auth/me — no X-Salesforce-Id header")
        return jsonify({"error": "Not authenticated"}), 401

    try:
        sf_id = sanitize.salesforce_id(sf_id)
    except ValueError as e:
        log.warning("GET /api/auth/me — invalid X-Salesforce-Id: %s", e)
        return jsonify({"error": str(e)}), 400

    log.info("GET /api/auth/me — sf_id=%s", sf_id)

    from quopilot.storage.db import get_users
    user = get_users().find_one({"salesforce_id": sf_id}, {"_id": 0})
    if not user:
        log.warning("GET /api/auth/me — user not found for sf_id=%s", sf_id)
        return jsonify({"error": "User not found"}), 404

    user["created_at"] = user["created_at"].isoformat()
    user["last_login"] = user["last_login"].isoformat()
    org_id = user.get("organization_id")
    user["subscription"] = subscription_info(get_org_subscription(org_id) if org_id else None)
    if org_id:
        _ensure_org_warmup(org_id)
    return jsonify(user)


@app.route("/api/webhook/rule-change", methods=["POST"])
def webhook_rule_change():
    """Accept a rule-change notification from Salesforce and queue a background re-sync.

    Salesforce Flow calls this when SBQQ__ProductRule__c records are created,
    updated, or deleted. ValidationRule changes are handled separately by the
    background polling watcher.

    Expected JSON body:
        { "orgId": "00D...", "ruleType": "product" | "validation", "objectType": "..." }

    Authorization: Bearer <WEBHOOK_SECRET>
    """
    secret = config.WEBHOOK_SECRET
    if secret:
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or auth[7:] != secret:
            log.warning("Webhook rejected — invalid or missing secret")
            return jsonify({"error": "Unauthorized"}), 401

    payload = request.get_json()
    if not payload:
        return jsonify({"error": "Missing JSON payload"}), 400

    org_id = payload.get("orgId")
    rule_type = (payload.get("ruleType") or "validation").lower()
    object_type = payload.get("objectType")

    if not org_id:
        log.warning("Webhook received with no orgId")
        return jsonify({"error": "Missing orgId"}), 400

    try:
        org_id = sanitize.salesforce_id(org_id)
        rule_type = sanitize.text(rule_type, max_len=50)
        if object_type:
            object_type = sanitize.object_type(object_type)
    except ValueError as e:
        log.warning("Webhook rule-change — invalid input: %s", e)
        return jsonify({"error": str(e)}), 400

    log.info("Webhook: rule-change received (org=%s ruleType=%s objectType=%s)",
             org_id, rule_type, object_type)

    def _do_sync():
        try:
            if rule_type == "product":
                from quopilot.rules.product import sync_product_rules
                count = sync_product_rules(org_id=org_id)
                log.info("Webhook sync: %d product rule(s) re-synced for org=%s", count, org_id)
            else:
                from quopilot.rules.validation import sync_field_metadata, sync_validation_rules
                count = sync_validation_rules(object_type, org_id=org_id)
                sync_field_metadata(object_type, org_id=org_id)
                log.info("Webhook sync: %d validation rule(s) re-synced for org=%s objectType=%s",
                         count, org_id, object_type)
        except Exception as e:
            log.error("Webhook sync failed for org=%s: %s", org_id, e)

    threading.Thread(target=_do_sync, daemon=True).start()
    return jsonify({"status": "sync queued"}), 202


@app.route("/api/admin/activate-org", methods=["POST"])
def admin_activate_org():
    """Activate a subscription for an org (sales-led provisioning).

    Authorization: Bearer <WEBHOOK_SECRET>
    Body: { "orgId": "00D...", "plan": "standard" }
    """
    secret = config.WEBHOOK_SECRET
    if secret:
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or auth[7:] != secret:
            log.warning("Admin activate-org rejected — invalid or missing secret")
            return jsonify({"error": "Unauthorized"}), 401

    payload = request.get_json()
    if not payload:
        return jsonify({"error": "Missing JSON payload"}), 400

    org_id = payload.get("orgId")
    plan = payload.get("plan", "standard")

    if not org_id:
        return jsonify({"error": "Missing orgId"}), 400

    try:
        org_id = sanitize.salesforce_id(org_id)
        plan = sanitize.text(plan, max_len=50)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    activate_org(org_id, plan=plan)
    log.info("Admin activated subscription for org=%s (plan=%s)", org_id, plan)
    return jsonify({"status": "activated", "org_id": org_id, "plan": plan})


@app.route("/api/admin/cache-clear", methods=["POST"])
def admin_cache_clear():
    """Flush the in-process eval/prior caches. Safe to hit any time —
    only takes the next request slightly longer (re-evaluation, re-fetch).
    Auth-gated by WEBHOOK_SECRET."""
    secret = config.WEBHOOK_SECRET
    if secret:
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or auth[7:] != secret:
            return jsonify({"error": "Unauthorized"}), 401

    from quopilot.rules.validation import _eval_cache, _prior_cache
    eval_count = len(_eval_cache)
    prior_count = len(_prior_cache)
    _eval_cache.clear()
    _prior_cache.clear()
    log.info("Admin cleared in-process caches: eval=%d prior=%d", eval_count, prior_count)
    return jsonify({"cleared": {"eval_cache": eval_count, "prior_cache": prior_count}})


# ── Admin dashboard ──
#
# The org-insights dashboard lets RevOps / Salesforce admins see which validation
# and product rules fire most often across the org, which reps hit them, and how
# error volume trends over time. Backed by the error_events collection which is
# written to fire-and-forget on every /api/explain and /api/explain-product-error
# call (see storage/events.py).
#
# Auth model (V1): manual `is_admin: true` flag on the user doc in MongoDB. Admins
# pass `?sf_id=<their salesforce_id>` in the URL. The dashboard HTML route
# validates server-side; the embedded JS re-validates per API call by sending
# X-Salesforce-Id. Future: derive is_admin from the SF Profile (`System Administrator`)
# at OAuth time.


def _resolve_user(sf_id):
    """Return the user document for a given salesforce_id, or None.
    Centralized so the admin gate has a single source of truth."""
    if not sf_id:
        return None
    try:
        sf_id = sanitize.salesforce_id(sf_id)
    except ValueError:
        return None
    from quopilot.storage.db import get_users
    return get_users().find_one({"salesforce_id": sf_id})


def _require_admin(sf_id):
    """Validate the caller is an admin. Returns (user, None) on success or
    (None, (response, status)) on failure — mirrors the pattern used by
    _check_subscription so endpoints can early-out cleanly.
    """
    user = _resolve_user(sf_id)
    if not user:
        return None, (jsonify({"error": "unauthenticated"}), 401)
    if not user.get("is_admin"):
        return None, (jsonify({"error": "forbidden", "reason": "admin_only"}), 403)
    if not user.get("organization_id"):
        return None, (jsonify({"error": "no_org", "reason": "user has no organization_id"}), 400)
    return user, None


@app.route("/api/admin/disagreements", methods=["GET", "OPTIONS"])
def admin_disagreements():
    """List recent SF/quopilot disagreements for the caller's org.

    Query params:
      - kind: 'false_negative' | 'false_positive' (omit for both)
      - limit: max rows to return (default 50, capped at 500)
      - rule: filter to disagreements involving this rule name

    Sorted by timestamp desc. Each row includes the redacted record_state and
    branch_eval_trace, so triage can replay the disagreement locally without
    re-querying SF. Drives the bug-discovery workflow described in CLAUDE.md.
    """
    if request.method == "OPTIONS":
        return "", 204
    sf_id = request.headers.get("X-Salesforce-Id") or request.args.get("sf_id")
    user, err = _require_admin(sf_id)
    if err:
        return err

    kind = request.args.get("kind")
    if kind and kind not in {"false_negative", "false_positive"}:
        return jsonify({"error": "invalid kind"}), 400
    limit = min(int(request.args.get("limit", 50)), 500)
    rule = request.args.get("rule")

    from quopilot.storage.db import get_disagreements
    query = {"org_id": user["organization_id"]}
    if kind:
        query["kind"] = kind
    if rule:
        query["rule_names"] = rule

    rows = list(
        get_disagreements()
        .find(query, {"_id": 0})
        .sort("timestamp", -1)
        .limit(limit)
    )
    # Mongo datetimes don't JSON-serialize cleanly — stringify for the wire.
    for r in rows:
        if "timestamp" in r:
            r["timestamp"] = r["timestamp"].isoformat()
    return jsonify({"count": len(rows), "disagreements": rows})


@app.route("/api/admin/top-rules", methods=["GET", "OPTIONS"])
def admin_top_rules():
    """Top validation/product rules by event count over the last `days` days."""
    if request.method == "OPTIONS":
        return "", 204
    sf_id = request.headers.get("X-Salesforce-Id") or request.args.get("sf_id")
    user, err = _require_admin(sf_id)
    if err:
        return err
    days = int(request.args.get("days", 30))
    from quopilot.storage.events import top_rules
    rows = top_rules(user["organization_id"], days=days, limit=20)
    return jsonify({"days": days, "rules": rows})


@app.route("/api/admin/top-users", methods=["GET", "OPTIONS"])
def admin_top_users():
    """Top reps by error event count over the last `days` days."""
    if request.method == "OPTIONS":
        return "", 204
    sf_id = request.headers.get("X-Salesforce-Id") or request.args.get("sf_id")
    user, err = _require_admin(sf_id)
    if err:
        return err
    days = int(request.args.get("days", 30))
    from quopilot.storage.events import top_users
    rows = top_users(user["organization_id"], days=days, limit=20)
    return jsonify({"days": days, "users": rows})


@app.route("/api/admin/rule-timeseries", methods=["GET", "OPTIONS"])
def admin_rule_timeseries():
    """Daily event counts for a single rule over the last `days` days."""
    if request.method == "OPTIONS":
        return "", 204
    sf_id = request.headers.get("X-Salesforce-Id") or request.args.get("sf_id")
    user, err = _require_admin(sf_id)
    if err:
        return err
    rule = request.args.get("rule")
    if not rule:
        return jsonify({"error": "missing_rule"}), 400
    days = int(request.args.get("days", 30))
    from quopilot.storage.events import rule_timeseries
    rows = rule_timeseries(user["organization_id"], rule, days=days)
    return jsonify({"rule": rule, "days": days, "points": rows})


@app.route("/api/admin/top-branches", methods=["GET", "OPTIONS"])
def admin_top_branches():
    """Top (rule, branch_index) pairs by event count.

    Branch identity is the integer index into flatten_or(ast); the description
    is included for display only. Aggregating by description would conflate /
    split rows due to LLM-rewrite nondeterminism, so the underlying aggregation
    groups strictly by index.
    """
    if request.method == "OPTIONS":
        return "", 204
    sf_id = request.headers.get("X-Salesforce-Id") or request.args.get("sf_id")
    user, err = _require_admin(sf_id)
    if err:
        return err
    days = int(request.args.get("days", 30))
    from quopilot.storage.events import top_branches
    rows = top_branches(user["organization_id"], days=days, limit=20)
    return jsonify({"days": days, "branches": rows})


@app.route("/api/admin/branch-timeseries", methods=["GET", "OPTIONS"])
def admin_branch_timeseries():
    """Daily event counts for a single (rule, branch_index) pair."""
    if request.method == "OPTIONS":
        return "", 204
    sf_id = request.headers.get("X-Salesforce-Id") or request.args.get("sf_id")
    user, err = _require_admin(sf_id)
    if err:
        return err
    rule = request.args.get("rule")
    branch_index_raw = request.args.get("branch")
    if not rule or branch_index_raw is None:
        return jsonify({"error": "missing_rule_or_branch"}), 400
    try:
        branch_index = int(branch_index_raw)
    except ValueError:
        return jsonify({"error": "invalid_branch"}), 400
    days = int(request.args.get("days", 30))
    from quopilot.storage.events import branch_timeseries
    rows = branch_timeseries(user["organization_id"], rule, branch_index, days=days)
    return jsonify({"rule": rule, "branch": branch_index, "days": days, "points": rows})


@app.route("/admin/dashboard", methods=["GET"])
def admin_dashboard():
    """Server-rendered dashboard. Auth-gates via ?sf_id=… ; the embedded JS
    re-uses that sf_id as X-Salesforce-Id when calling the JSON endpoints,
    so each fetch independently re-validates admin."""
    sf_id = request.args.get("sf_id", "")
    user, err = _require_admin(sf_id)
    if err:
        # Return the error response status to keep behavior consistent with the API.
        return err

    # Single-string template — no Jinja, no static folder. Kept here so the
    # dashboard ships with the server module as a self-contained unit.
    html = _DASHBOARD_HTML.replace("__SF_ID__", sf_id).replace(
        "__ORG_ID__", user["organization_id"],
    ).replace(
        "__DISPLAY_NAME__", (user.get("display_name") or user.get("username") or sf_id),
    )
    return Response(html, mimetype="text/html")


_DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Quopilot — Org Insights</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
<style>
  :root {
    --bg: #0F1115; --card: #1A1D24; --border: #2A2E38;
    --fg: #E6E9EF; --muted: #8A94A0; --blue: #4DA3FF; --accent: #FFD166;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: var(--bg); color: var(--fg); }
  header { padding: 18px 28px; border-bottom: 1px solid var(--border);
           display: flex; align-items: baseline; justify-content: space-between; }
  header h1 { margin: 0; font-size: 18px; font-weight: 700; }
  header .meta { color: var(--muted); font-size: 13px; }
  main { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; padding: 16px 28px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 16px; }
  .card.full { grid-column: 1 / -1; }
  .card h2 { margin: 0 0 12px; font-size: 14px; font-weight: 600; color: var(--muted);
             text-transform: uppercase; letter-spacing: 0.5px; }
  .controls { display: flex; gap: 8px; align-items: center; margin-bottom: 12px; }
  select, button { background: var(--bg); color: var(--fg); border: 1px solid var(--border);
                   border-radius: 6px; padding: 6px 10px; font-size: 13px; }
  button { cursor: pointer; }
  button:hover { border-color: var(--blue); }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; font-size: 11px; text-transform: uppercase; letter-spacing: 0.4px; }
  tr:last-child td { border-bottom: none; }
  td.num { text-align: right; font-variant-numeric: tabular-nums; color: var(--accent); }
  tr.clickable { cursor: pointer; }
  tr.clickable:hover { background: rgba(77, 163, 255, 0.08); }
  .empty { padding: 24px; text-align: center; color: var(--muted); font-size: 13px; }
  canvas { max-height: 280px; }
</style>
</head>
<body>
<header>
  <div>
    <h1>Quopilot — Org Insights</h1>
    <div class="meta">org <code>__ORG_ID__</code> · admin <code>__DISPLAY_NAME__</code></div>
  </div>
  <div class="controls">
    <label class="meta" for="days">Window:</label>
    <select id="days">
      <option value="7">Last 7 days</option>
      <option value="30" selected>Last 30 days</option>
      <option value="90">Last 90 days</option>
    </select>
    <button id="refresh">Refresh</button>
  </div>
</header>
<main>
  <section class="card">
    <h2>Top Rules</h2>
    <table id="rules-table">
      <thead><tr><th>Rule</th><th>Events</th><th>Reps</th></tr></thead>
      <tbody></tbody>
    </table>
  </section>

  <section class="card">
    <h2>Top Reps</h2>
    <table id="users-table">
      <thead><tr><th>Rep</th><th>Events</th><th>Distinct rules</th></tr></thead>
      <tbody></tbody>
    </table>
  </section>

  <section class="card full">
    <h2>Top Branches <span class="meta">— specific OR-branches firing within rules</span></h2>
    <table id="branches-table">
      <thead><tr>
        <th>Rule</th>
        <th>Branch</th>
        <th>Description</th>
        <th>Events</th>
        <th>Reps</th>
      </tr></thead>
      <tbody></tbody>
    </table>
  </section>

  <section class="card full">
    <h2>Daily Volume <span id="ts-rule" class="meta"></span></h2>
    <canvas id="ts-chart"></canvas>
  </section>
</main>

<script>
const SF_ID = "__SF_ID__";

function fetchJSON(path) {
  return fetch(path, { headers: { "X-Salesforce-Id": SF_ID } })
    .then(r => r.ok ? r.json() : Promise.reject(r.statusText));
}

function days() { return document.getElementById("days").value; }
function fmtTs(s) { if (!s) return ""; return new Date(s).toLocaleDateString(); }

let chart = null;

async function loadRules() {
  const tbody = document.querySelector("#rules-table tbody");
  tbody.innerHTML = "";
  try {
    const data = await fetchJSON(`/api/admin/top-rules?days=${days()}`);
    if (!data.rules.length) {
      tbody.innerHTML = '<tr><td colspan="3" class="empty">No events yet — try the extension on Salesforce first.</td></tr>';
      return;
    }
    for (const r of data.rules) {
      const tr = document.createElement("tr");
      tr.className = "clickable";
      tr.innerHTML = `<td>${r.rule_name}</td><td class="num">${r.count}</td><td class="num">${r.unique_users}</td>`;
      tr.addEventListener("click", () => loadTimeseries(r.rule_name));
      tbody.appendChild(tr);
    }
    if (data.rules[0]) loadTimeseries(data.rules[0].rule_name);
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="3" class="empty">Error: ${e}</td></tr>`;
  }
}

async function loadUsers() {
  const tbody = document.querySelector("#users-table tbody");
  tbody.innerHTML = "";
  try {
    const data = await fetchJSON(`/api/admin/top-users?days=${days()}`);
    if (!data.users.length) {
      tbody.innerHTML = '<tr><td colspan="3" class="empty">No rep activity yet.</td></tr>';
      return;
    }
    for (const u of data.users) {
      const name = u.display_name || u.email || u.salesforce_user_id;
      const tr = document.createElement("tr");
      tr.innerHTML = `<td title="${u.salesforce_user_id}">${name}</td>`
                   + `<td class="num">${u.count}</td>`
                   + `<td class="num">${u.unique_rules}</td>`;
      tbody.appendChild(tr);
    }
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="3" class="empty">Error: ${e}</td></tr>`;
  }
}

function renderChart(labels, counts, suffix) {
  document.getElementById("ts-rule").textContent = suffix ? `· ${suffix}` : "";
  const ctx = document.getElementById("ts-chart");
  if (chart) chart.destroy();
  chart = new Chart(ctx, {
    type: "line",
    data: { labels, datasets: [{ label: "Events", data: counts, borderColor: "#4DA3FF",
            backgroundColor: "rgba(77,163,255,0.15)", fill: true, tension: 0.25 }] },
    options: { plugins: { legend: { display: false } },
               scales: { x: { ticks: { color: "#8A94A0" }, grid: { color: "#2A2E38" } },
                         y: { beginAtZero: true, ticks: { color: "#8A94A0" }, grid: { color: "#2A2E38" } } } }
  });
}

async function loadTimeseries(rule) {
  if (!rule) { document.getElementById("ts-rule").textContent = ""; return; }
  try {
    const data = await fetchJSON(`/api/admin/rule-timeseries?rule=${encodeURIComponent(rule)}&days=${days()}`);
    renderChart(data.points.map(p => p.date), data.points.map(p => p.count), rule);
  } catch (e) {
    console.warn("rule timeseries failed:", e);
  }
}

async function loadBranchTimeseries(rule, branchIndex) {
  try {
    const data = await fetchJSON(
      `/api/admin/branch-timeseries?rule=${encodeURIComponent(rule)}&branch=${branchIndex}&days=${days()}`
    );
    renderChart(data.points.map(p => p.date), data.points.map(p => p.count),
                `${rule} · branch ${branchIndex}`);
  } catch (e) {
    console.warn("branch timeseries failed:", e);
  }
}

async function loadBranches() {
  const tbody = document.querySelector("#branches-table tbody");
  tbody.innerHTML = "";
  try {
    const data = await fetchJSON(`/api/admin/top-branches?days=${days()}`);
    if (!data.branches.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="empty">No branch-level data yet — events recorded before this feature shipped will not appear here.</td></tr>';
      return;
    }
    for (const b of data.branches) {
      const tr = document.createElement("tr");
      tr.className = "clickable";
      const desc = b.description || "(no description recorded)";
      const truncated = desc.length > 90 ? desc.slice(0, 87) + "…" : desc;
      tr.innerHTML = `<td>${b.rule_name}</td>`
                   + `<td class="num">#${b.branch_index}</td>`
                   + `<td title="${desc.replace(/"/g, '&quot;')}">${truncated}</td>`
                   + `<td class="num">${b.count}</td>`
                   + `<td class="num">${b.unique_users}</td>`;
      tr.addEventListener("click", () => loadBranchTimeseries(b.rule_name, b.branch_index));
      tbody.appendChild(tr);
    }
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="5" class="empty">Error: ${e}</td></tr>`;
  }
}

function refreshAll() { loadRules(); loadUsers(); loadBranches(); }

document.getElementById("refresh").addEventListener("click", refreshAll);
document.getElementById("days").addEventListener("change", refreshAll);
refreshAll();
</script>
</body>
</html>
"""


@app.route("/metrics")
def metrics():
    """Prometheus metrics scrape endpoint."""
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)
