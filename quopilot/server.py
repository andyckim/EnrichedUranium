"""Flask application and API routes."""

import json
import logging
import threading

from flask import Flask, request, jsonify, redirect, Response
from flask_cors import CORS
from prometheus_client import generate_latest, CONTENT_TYPE_LATEST

from quopilot import config, sanitize
from quopilot.subscription import get_org_subscription, subscription_info, is_active, activate_org

from quopilot.rules.validation import process_payload, process_health_payload, sync_validation_rules, sync_field_metadata
from quopilot.storage import cache
from quopilot.rules.product import process_product_error, sync_product_rules
from quopilot.jira import create_jira_ticket, get_user_escalations
from quopilot.salesforce.oauth import create_authorize_url, exchange_code, upsert_user

log = logging.getLogger("quopilot.server")

app = Flask(__name__)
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
        result = process_payload(payload, org_id=org_id)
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
        result = process_health_payload(payload, org_id=org_id)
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
        result = process_product_error(payload, org_id=org_id)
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
                from quopilot.rules.validation import sync_validation_rules, sync_field_metadata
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


@app.route("/metrics")
def metrics():
    """Prometheus metrics scrape endpoint."""
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)
