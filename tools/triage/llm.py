"""Sonnet-backed novel-disagreement diagnosis — invoked only when the
deterministic pattern catalogue (patterns.py) doesn't recognize the case.

Given the rule formula, the record, and both verdicts, it proposes the diverging
branch, a root cause framed in SF formula semantics, and a fix to formula.py.
Diagnosis only — the output is a hypothesis for human review, never applied.

Degrades gracefully: if anthropic / the API key isn't available, returns a
needs_human result rather than raising.
"""

import json
import logging

from quopilot import config

log = logging.getLogger("quopilot.tools.triage.llm")

MODEL = "claude-sonnet-4-6"


def diagnose(rule_name, rule_formula, record, sf_fired, quopilot_fired, kind):
    """Return a triage dict (root_cause, bug_class, actionability, proposed_fix,
    source='llm') or a needs_human fallback if the LLM is unavailable."""
    try:
        import anthropic
        from pydantic import BaseModel
        from typing import Optional

        class _Diagnosis(BaseModel):
            diverging_branch: str          # which OR-branch + why it diverged
            root_cause: str                # in terms of SF formula semantics
            bug_class: str                 # short id, e.g. "date_function_gap"
            actionability: str             # 'fix' | 'oracle_artifact' | 'needs_human'
            proposed_fix: str              # concrete change to quopilot/rules/formula.py

        if not getattr(config, "ANTHROPIC_API_KEY", None):
            return _needs_human("ANTHROPIC_API_KEY not configured")

        client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY)
        resp = client.messages.parse(
            model=MODEL,
            max_tokens=1500,
            system=(
                "You diagnose disagreements between a hand-written Python evaluator "
                "of Salesforce validation-rule formulas (quopilot) and Salesforce "
                "itself. Given a rule, a record, and which side fired, identify the "
                "single most likely diverging OR-branch and the root cause in terms "
                "of Salesforce formula semantics (null/blank handling, text-vs-numeric "
                "typing, function edge cases). Set actionability to 'fix' if quopilot "
                "is wrong and should change; 'oracle_artifact' if Salesforce's behavior "
                "is a display/formula-field quirk a validation rule wouldn't exhibit; "
                "'needs_human' if you can't determine it. proposed_fix must name the "
                "concrete change to quopilot/rules/formula.py."
            ),
            messages=[{
                "role": "user",
                "content": (
                    f"Disagreement kind: {kind} "
                    f"(false_negative = SF fired but quopilot didn't; "
                    f"false_positive = quopilot fired but SF didn't)\n"
                    f"Rule: {rule_name}\n"
                    f"SF fired: {sf_fired}\nquopilot fired: {quopilot_fired}\n\n"
                    f"Record (field values at evaluation):\n"
                    f"{json.dumps(record, indent=2, default=str)}\n\n"
                    f"Rule formula:\n{rule_formula}\n"
                ),
            }],
            output_format=_Diagnosis,
        )
        d = resp.parsed_output
        return {
            "status": "triaged",
            "bug_class": d.bug_class,
            "root_cause": d.root_cause,
            "diverging_branch": d.diverging_branch,
            "actionability": d.actionability,
            "proposed_fix": d.proposed_fix,
            "source": "llm",
        }
    except Exception as e:
        log.warning("Triage LLM diagnosis failed for %s: %s", rule_name, e)
        return _needs_human(f"llm error: {e}")


def _needs_human(reason):
    return {
        "status": "triaged",
        "bug_class": "unknown",
        "root_cause": f"Deterministic patterns didn't match; LLM unavailable ({reason}).",
        "actionability": "needs_human",
        "proposed_fix": "",
        "source": "fallback",
    }
