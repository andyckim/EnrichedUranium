"""Formal MCP server exposing the replay loop to an LLM (Phase 3 transport).

An LLM session connects to this server and, for each branch the heuristic
generator couldn't solve (list_residue), reasons out a record that triggers it,
calls check_record to get the real Salesforce verdict + quopilot's, and — on a
disagreement — proposes a regression test for human review.

GUARDRAIL: check_record's SF side is a real save = ground truth. The LLM's
prediction of what SF "should" do is a hypothesis, only confirmed by check_record.
graduate_proposal NEVER writes to the test file directly; it returns a proposed
test block for a human to review and commit.

Run standalone:   .venv/bin/python -m tools.replay.mcp_server
Register in Claude Code via .mcp.json (see tools/replay/README.md).
"""

from mcp.server.fastmcp import FastMCP

from . import check

mcp = FastMCP("quopilot-replay")


@mcp.tool()
def list_residue() -> list:
    """List the validation-rule branches the deterministic generator could NOT
    construct a triggering record for (nested functions, multi-field comparisons,
    REGEX, math). Each entry has rule, branch_index, a plain-English formula
    description, and the reason. This is your work list — pick a branch and
    construct a record that makes it fire."""
    return check.list_residue()


@mcp.tool()
def get_branch(rule_name: str, branch_index: int) -> dict:
    """Get the plain-English description of one OR-branch of a rule, to help you
    reason about what field values would trigger it."""
    return check.get_branch(rule_name, branch_index)


@mcp.tool()
def check_record(after: dict, before: dict = None) -> dict:
    """Run a proposed record through BOTH oracles and diff.

    `after` is the field map under test (api_name -> value); `before` is the
    optional persisted prior state for change-detection branches (the record is
    saved with `before` first, then `after`). Returns sf_fired (GROUND TRUTH —
    a real Salesforce save), quopilot_fired, and the verdict
    (agree / false_negative / false_positive).

    Your job: find an `after` (and `before`) that makes the target branch fire.
    If sf_fired and quopilot_fired disagree, you've found a convergence bug."""
    return check.check_record(after, before)


@mcp.tool()
def graduate_proposal(rule: str, after: dict, before: dict, sf_fired: list,
                      quopilot_fired: list, note: str) -> dict:
    """Propose a regression test for a confirmed disagreement. Returns a
    paste-ready, RUNNABLE test block for HUMAN REVIEW — does not write any file.
    The test embeds the rule formula + record + _prior + field_types and asserts
    quopilot's verdict matches Salesforce's. Include a `note` on root cause and
    whether the SF behavior is genuine (fix quopilot) or an oracle quirk (skip)."""
    from . import reporter
    from .differ import diff
    verdict, _ = diff(sf_fired, quopilot_fired)
    finding = {
        "rule": rule, "after": after, "before": before or {},
        "sf_fired": sf_fired, "quopilot_fired": quopilot_fired, "verdict": verdict,
    }
    test = reporter.emit_test(finding)
    if test is None:
        return {"error": f"could not resolve formula for rule {rule}"}
    return {"proposed_test": f"        # {note}\n" + test, "requires_human_review": True}


if __name__ == "__main__":
    mcp.run()
