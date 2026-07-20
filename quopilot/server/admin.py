"""Admin JSON endpoints for the org-insights dashboard, plus two operational
admin actions (activate-org, cache-clear).

Operational endpoints (WEBHOOK_SECRET bearer auth):
    POST /api/admin/activate-org       — sales-led subscription provisioning
    POST /api/admin/cache-clear        — flush in-process eval/prior dicts

Dashboard data endpoints (session-token identity via the auth gate + is_admin flag):
    GET  /api/admin/disagreements      — recent SF/quopilot disagreements
    GET  /api/admin/top-rules          — top rules by event count
    GET  /api/admin/top-users          — top reps by event count
    GET  /api/admin/rule-timeseries    — daily counts for one rule
    GET  /api/admin/top-branches       — top (rule, branch_index) pairs
    GET  /api/admin/branch-timeseries  — daily counts for one branch
    GET  /api/admin/top-fallback-branches — branches by LLM-fallback volume
    GET  /api/admin/top-fallback-reasons  — fallback categories by volume
    GET  /api/admin/top-fallback-features — formula functions by volume

The three top-fallback-* endpoints read `llm_fallback_events` (not
`error_events`) and back the "Where determinism is weak" dashboard panel: the
ranked backlog of where the deterministic describer fell short.

Branch identity is the integer index into flatten_or(ast); the description
is included for display only. Aggregating by description would conflate /
split rows due to LLM-rewrite nondeterminism.

These data endpoints are correctly secured (auth gate + is_admin) but are NOT
reachable from the server-rendered /admin/dashboard page yet: that page still
drives them with the legacy X-Salesforce-Id header, which no longer
authenticates. The dashboard's own first-party auth is DEFERRED to a follow-up;
until then it is internal-only and must be network-restricted (see
server/admin_dashboard.py and docs/deploy.md).
"""

import logging

from flask import Blueprint, g, jsonify, request

from quopilot import config, sanitize
from quopilot.subscription import activate_org

from ._admin_guard import _require_admin

log = logging.getLogger("quopilot.server")

bp = Blueprint("admin", __name__, url_prefix="/api/admin")


# ── Operational endpoints (shared-secret auth) ──


@bp.route("/activate-org", methods=["POST"])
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


@bp.route("/cache-clear", methods=["POST"])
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


# ── Dashboard data endpoints (per-user is_admin auth) ──


@bp.route("/disagreements", methods=["GET", "OPTIONS"])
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
    user, err = _require_admin(g.sf_user_id)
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


@bp.route("/top-rules", methods=["GET", "OPTIONS"])
def admin_top_rules():
    """Top validation/product rules by event count over the last `days` days."""
    if request.method == "OPTIONS":
        return "", 204
    user, err = _require_admin(g.sf_user_id)
    if err:
        return err
    days = int(request.args.get("days", 30))
    from quopilot.storage.events import top_rules
    rows = top_rules(user["organization_id"], days=days, limit=20)
    return jsonify({"days": days, "rules": rows})


@bp.route("/top-users", methods=["GET", "OPTIONS"])
def admin_top_users():
    """Top reps by error event count over the last `days` days."""
    if request.method == "OPTIONS":
        return "", 204
    user, err = _require_admin(g.sf_user_id)
    if err:
        return err
    days = int(request.args.get("days", 30))
    from quopilot.storage.events import top_users
    rows = top_users(user["organization_id"], days=days, limit=20)
    return jsonify({"days": days, "users": rows})


@bp.route("/rule-timeseries", methods=["GET", "OPTIONS"])
def admin_rule_timeseries():
    """Daily event counts for a single rule over the last `days` days."""
    if request.method == "OPTIONS":
        return "", 204
    user, err = _require_admin(g.sf_user_id)
    if err:
        return err
    rule = request.args.get("rule")
    if not rule:
        return jsonify({"error": "missing_rule"}), 400
    days = int(request.args.get("days", 30))
    from quopilot.storage.events import rule_timeseries
    rows = rule_timeseries(user["organization_id"], rule, days=days)
    return jsonify({"rule": rule, "days": days, "points": rows})


@bp.route("/top-branches", methods=["GET", "OPTIONS"])
def admin_top_branches():
    """Top (rule, branch_index) pairs by event count.

    Branch identity is the integer index into flatten_or(ast); the description
    is included for display only. Aggregating by description would conflate /
    split rows due to LLM-rewrite nondeterminism, so the underlying aggregation
    groups strictly by index.
    """
    if request.method == "OPTIONS":
        return "", 204
    user, err = _require_admin(g.sf_user_id)
    if err:
        return err
    days = int(request.args.get("days", 30))
    from quopilot.storage.events import top_branches
    rows = top_branches(user["organization_id"], days=days, limit=20)
    return jsonify({"days": days, "branches": rows})


@bp.route("/top-fallback-branches", methods=["GET", "OPTIONS"])
def admin_top_fallback_branches():
    """Top (rule, branch_index) pairs by LLM-fallback count.

    Same branch identity contract as /top-branches, but sourced from
    llm_fallback_events: these are the branches the DETERMINISTIC describer
    keeps failing on, carrying the rejected text, the reason distribution, and
    a sample LLM rewrite to aim the fix at.
    """
    if request.method == "OPTIONS":
        return "", 204
    user, err = _require_admin(g.sf_user_id)
    if err:
        return err
    days = int(request.args.get("days", 30))
    from quopilot.storage.llm_fallbacks import top_fallback_branches
    rows = top_fallback_branches(user["organization_id"], days=days, limit=20)
    return jsonify({"days": days, "branches": rows})


@bp.route("/top-fallback-reasons", methods=["GET", "OPTIONS"])
def admin_top_fallback_reasons():
    """Fallback reasons by count — which CATEGORY of weakness dominates."""
    if request.method == "OPTIONS":
        return "", 204
    user, err = _require_admin(g.sf_user_id)
    if err:
        return err
    days = int(request.args.get("days", 30))
    from quopilot.storage.llm_fallbacks import top_fallback_reasons
    rows = top_fallback_reasons(user["organization_id"], days=days, limit=20)
    return jsonify({"days": days, "reasons": rows})


@bp.route("/top-fallback-features", methods=["GET", "OPTIONS"])
def admin_top_fallback_features():
    """Formula functions by count — WHICH construct most often defeats the
    describer. The most directly actionable engine backlog."""
    if request.method == "OPTIONS":
        return "", 204
    user, err = _require_admin(g.sf_user_id)
    if err:
        return err
    days = int(request.args.get("days", 30))
    from quopilot.storage.llm_fallbacks import top_fallback_features
    rows = top_fallback_features(user["organization_id"], days=days, limit=20)
    return jsonify({"days": days, "features": rows})


@bp.route("/branch-timeseries", methods=["GET", "OPTIONS"])
def admin_branch_timeseries():
    """Daily event counts for a single (rule, branch_index) pair."""
    if request.method == "OPTIONS":
        return "", 204
    user, err = _require_admin(g.sf_user_id)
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
