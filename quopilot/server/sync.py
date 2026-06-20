"""Manual cache-refresh endpoints. Validation, product, and pricing sync each
reach Salesforce, fetch the current ruleset, and overwrite the org-scoped cache.

Routes:
    POST /api/sync-validation-rules   — rules + field_metadata + field_types
    POST /api/sync-product-rules
    POST /api/sync-pricing-rules

Public (no subscription gate) by design: an admin force-resyncs from a CLI /
curl, and the lazy per-org warmup in deps.py handles the common case.
"""

import logging

from flask import Blueprint, jsonify, request

from quopilot import config, sanitize
from quopilot.rules.pricing import sync_pricing_rules
from quopilot.rules.product import sync_product_rules
from quopilot.rules.validation import sync_field_metadata, sync_validation_rules

from .deps import _resolve_org_id

log = logging.getLogger("quopilot.server")

bp = Blueprint("sync", __name__, url_prefix="/api")


@bp.route("/sync-product-rules", methods=["POST", "OPTIONS"])
def sync_product():
    """Fetch all CPQ product rules from Salesforce and cache them."""
    if request.method == "OPTIONS":
        return "", 204
    if not config.PRODUCT_RULES_ENABLED:
        return jsonify({"error": "feature_disabled"}), 404

    log.info("POST /api/sync-product-rules — triggered")

    try:
        org_id = _resolve_org_id()
        count = sync_product_rules(org_id=org_id)
        log.info("POST /api/sync-product-rules — synced %d rule(s) (org=%s)", count, org_id or "global")
        return jsonify({"synced": count})
    except Exception as e:
        log.exception("POST /api/sync-product-rules — failed")
        return jsonify({"error": str(e)}), 500


@bp.route("/sync-pricing-rules", methods=["POST", "OPTIONS"])
def sync_pricing():
    """Fetch all CPQ price rules + their conditions/actions from Salesforce and cache them."""
    if request.method == "OPTIONS":
        return "", 204
    if not config.PRICING_RULES_ENABLED:
        return jsonify({"error": "feature_disabled"}), 404

    log.info("POST /api/sync-pricing-rules — triggered")

    try:
        org_id = _resolve_org_id()
        count = sync_pricing_rules(org_id=org_id)
        log.info("POST /api/sync-pricing-rules — synced %d rule(s) (org=%s)", count, org_id or "global")
        return jsonify({"synced": count})
    except Exception as e:
        log.exception("POST /api/sync-pricing-rules — failed")
        return jsonify({"error": str(e)}), 500


@bp.route("/sync-validation-rules", methods=["POST", "OPTIONS"])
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
