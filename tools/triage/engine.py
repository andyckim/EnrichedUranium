"""Triage one disagreement: re-evaluate → localize → pattern-match → (LLM)."""

import logging

from quopilot.rules.formula import evaluate, parse_formula
from quopilot.storage import cache

from . import llm, patterns

log = logging.getLogger("quopilot.tools.triage.engine")


def _uses_change_detection(rule, prior_fields):
    """True if the rule references any field that drives PRIORVALUE/ISCHANGED."""
    return bool(set(rule.get("prior_fields") or []) & prior_fields) or \
        bool(set(rule.get("prior_fields") or []))


def _rules_for(object_type, org_id):
    return cache.load_validation_rules(object_type, org_id=org_id) or []


def _field_types_for(object_type, org_id):
    return cache.load_field_types(object_type, org_id=org_id) or {}


def _quopilot_still_disagrees(doc, rules, field_types):
    """Re-evaluate quopilot on the logged record. Return (still_disagrees,
    current_quopilot_fired). Best-effort: the logged record_state is redacted
    (underscore metadata stripped, strings truncated), so this is most reliable
    for single-state rules; change-detection prior is not reconstructable."""
    record = dict(doc.get("record_state") or {})
    record["attributes"] = {"type": doc.get("object_type")}
    record["_field_types"] = field_types
    fired = set()
    for rule in rules:
        try:
            if evaluate(parse_formula(rule["formula"]), record, is_new=False):
                fired.add(rule["name"])
        except Exception:
            pass

    sf_rules = set(doc.get("rule_names") or [])
    if doc.get("kind") == "false_negative":
        # SF fired sf_rules; quopilot now agrees iff it fires them all.
        still = not sf_rules.issubset(fired)
    else:  # false_positive: quopilot fired sf-clean rules; agrees iff it no longer does
        still = bool(fired & sf_rules)
    return still, sorted(fired)


def triage_one(doc):
    """Return a triage dict for one disagreement doc."""
    object_type = doc.get("object_type")
    org_id = doc.get("org_id")
    rules = _rules_for(object_type, org_id)
    field_types = _field_types_for(object_type, org_id)
    sf_rules = doc.get("rule_names") or []

    # 1. Free re-evaluation — auto-close if the fix already landed.
    if rules:
        still, current = _quopilot_still_disagrees(doc, rules, field_types)
        if not still:
            return {
                "status": "resolved",
                "bug_class": "already_fixed",
                "root_cause": "quopilot now matches SF's logged verdict — fixed since logging.",
                "actionability": "none",
                "proposed_fix": "",
                "source": "re-eval",
                "current_quopilot_fired": current,
            }

    # Change-detection caveat: the scaffold redacts underscore metadata, so a
    # logged record has no _prior. If a diverging rule uses PRIORVALUE/ISCHANGED
    # we can't faithfully reproduce the transition — surface that as a caveat
    # (and as the fallback when nothing else matches), since SF only names the
    # rule, not the branch, so we can't be sure which branch diverged.
    prior_fields = set(cache.load_prior_field_index(object_type, org_id=org_id) or [])
    has_prior = bool((doc.get("record_state") or {}).get("_prior"))
    cd_rule = next((r for r in rules if r["name"] in sf_rules
                    and _uses_change_detection(r, prior_fields)), None)
    caveats = []
    if cd_rule and not has_prior:
        caveats.append("diverging rule uses PRIORVALUE/ISCHANGED; logged record has no "
                       "_prior (redacted) — a change-detection branch can't be reproduced.")

    # 2. Deterministic pattern match against known bug classes. We can't pinpoint
    #    the branch SF fired (SF names only the rule), so collect EVERY known-class
    #    signature present in the diverging rule(s) as candidates.
    candidates = [
        {"class": c.name, "actionability": c.actionability,
         "root_cause": c.root_cause, "fix": c.fix, "branch": c.branch_index}
        for rule in rules if rule["name"] in sf_rules
        for c in patterns.match(rule["formula"], field_types)
    ]

    # 3a. If a diverging rule uses change detection and we have no _prior, that's
    #     the most likely cause for a disagreement that survived re-eval (the
    #     single-state cases auto-close above). Make it the PRIMARY, with the
    #     pattern signatures kept as secondary candidates for the human.
    if cd_rule and not has_prior:
        return {
            "status": "triaged", "bug_class": "change_detection_unreconstructable",
            "root_cause": ("Diverging rule uses PRIORVALUE/ISCHANGED but the logged record "
                           "has no _prior (redacted) — can't reproduce the transition. "
                           "Single-state causes would have auto-closed on re-eval, so a "
                           "change-detection branch is the likely cause."),
            "actionability": "needs_human",
            "proposed_fix": "Re-verify with a before/after pair via per-rule replay.",
            "candidate_classes": candidates, "caveats": caveats, "source": "guard",
        }

    # 3b. Otherwise, lead with the first known-class signature.
    if candidates:
        primary = candidates[0]
        return {
            "status": "triaged", "bug_class": primary["class"],
            "candidate_classes": candidates,
            "root_cause": primary["root_cause"],
            "actionability": primary["actionability"],
            "proposed_fix": primary["fix"],
            "caveats": caveats, "source": "pattern",
        }

    # 4. Novel — hand to Sonnet for root-cause reasoning.
    target = next((r for r in rules if r["name"] in sf_rules), None)
    if not target:
        return {
            "status": "triaged", "bug_class": "unattributable",
            "root_cause": "SF reported a rule not in the cached rule set (sync drift?).",
            "actionability": "needs_human", "proposed_fix": "",
            "caveats": caveats, "source": "fallback",
        }
    result = llm.diagnose(
        target["name"], target["formula"], doc.get("record_state") or {},
        sf_fired=sf_rules, quopilot_fired=doc.get("quopilot_errors") or [],
        kind=doc.get("kind"),
    )
    result["caveats"] = caveats
    return result
