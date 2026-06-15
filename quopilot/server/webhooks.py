"""External-system → us webhooks. Today only one: SF Flow tells us when
SBQQ__ProductRule__c records change so we can invalidate cache out-of-band
without waiting for the watcher's polling interval.

ValidationRule changes are handled by the watcher (rules/watcher.py) on a
poll loop because SF metadata objects can't fire triggers/flows directly.

Auth: shared bearer secret (WEBHOOK_SECRET). The sync runs in a background
thread so SF Flow gets a fast 202 ACK and isn't blocked on a Tooling API
round-trip.
"""

import logging
import threading

from flask import Blueprint, jsonify, request

from quopilot import config, sanitize

log = logging.getLogger("quopilot.server")

bp = Blueprint("webhooks", __name__, url_prefix="/api/webhook")


@bp.route("/rule-change", methods=["POST"])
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
