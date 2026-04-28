"""Prometheus metrics definitions for Quopilot."""

from prometheus_client import Counter, Histogram

rule_triggers = Counter(
    "quopilot_rule_triggers_total",
    "Number of times each validation rule has triggered",
    ["rule_name", "object_type", "org_id"],
)

escalations_total = Counter(
    "quopilot_escalations_total",
    "Number of Jira escalations created per user",
    ["salesforce_id", "org_id"],
)

explain_duration = Histogram(
    "quopilot_explain_duration_seconds",
    "Time spent processing /api/explain requests",
    ["object_type"],
)

sync_duration = Histogram(
    "quopilot_sync_duration_seconds",
    "Time spent syncing rules from Salesforce",
    ["sync_type", "org_id"],
)
