"""Shared `check_record` capability + residue introspection.

These are the primitives the Phase 3 LLM loop drives (via the MCP server) and
the same ones a human can call from the CLI. The LLM proposes a record for a
hard branch; check_record runs BOTH oracles and diffs. The oracle is always the
real Salesforce save — the LLM's proposal is a hypothesis, never the truth.

CLI:
    python -m tools.replay.check residue
    python -m tools.replay.check branch Comprehensive_Quote_Stress_Test 5
    python -m tools.replay.check record --after '{"SBQQ__BillingCity__c": null}'
    python -m tools.replay.check record --after '{...}' --before '{...}'
"""

import argparse
import json
import sys

from . import config, quopilot_oracle, record_gen, sf_oracle
from .differ import diff


def _rules():
    from quopilot.rules.validation import sync_field_metadata, sync_validation_rules
    from quopilot.storage import cache
    if not cache.load_validation_rules(config.OBJECT_TYPE, org_id=config.ORG_ID):
        sync_validation_rules(config.OBJECT_TYPE, org_id=config.ORG_ID)
        sync_field_metadata(config.OBJECT_TYPE, org_id=config.ORG_ID)
    return cache.load_validation_rules(config.OBJECT_TYPE, org_id=config.ORG_ID) or []


def list_residue():
    """Branches the heuristic generator couldn't solve — the LLM's work list.
    Each entry: {rule, branch_index, formula, reason}."""
    from quopilot.rules.formula import describe_formula, flatten_or, parse_formula
    out = []
    for rule in _rules():
        branches = list(flatten_or(parse_formula(rule["formula"])))
        for gc in record_gen.generate_for_rule(rule):
            if gc.ungenerable:
                br = branches[gc.branch_index - 1]
                out.append({
                    "rule": gc.rule_name,
                    "branch_index": gc.branch_index,
                    "formula": describe_formula(br, None),
                    "reason": gc.ungenerable,
                })
    return out


def get_branch(rule_name, branch_index):
    """Return the plain-English + raw sub-formula for one branch."""
    from quopilot.rules.formula import describe_formula, flatten_or, parse_formula
    rule = next((r for r in _rules() if r["name"] == rule_name), None)
    if not rule:
        return {"error": f"no rule named {rule_name}"}
    branches = list(flatten_or(parse_formula(rule["formula"])))
    if not (1 <= branch_index <= len(branches)):
        return {"error": f"branch {branch_index} out of range (1..{len(branches)})"}
    return {
        "rule": rule_name,
        "branch_index": branch_index,
        "description": describe_formula(branches[branch_index - 1], None),
    }


def check_record(after, before=None):
    """Run BOTH oracles on a proposed record and diff. Returns
    {sf_fired, quopilot_fired, verdict, detail}. SF is ground truth."""
    _rules()  # ensure cache warm
    before = before or None
    try:
        sf_fired = sf_oracle.fired_rules(after, before_fields=before)
    except sf_oracle.SfOracleError as e:
        return {"error": f"sf_oracle: {e}"}
    ql_fired = quopilot_oracle.fired_rules(after, before_fields=before)
    verdict, detail = diff(sf_fired, ql_fired)
    return {
        "sf_fired": sorted(sf_fired),
        "quopilot_fired": sorted(ql_fired),
        "verdict": verdict,
        "detail": detail,
    }


def main(argv=None):
    p = argparse.ArgumentParser(description="Replay check / residue tools")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("residue")
    bp = sub.add_parser("branch")
    bp.add_argument("rule")
    bp.add_argument("index", type=int)
    rp = sub.add_parser("record")
    rp.add_argument("--after", required=True, help="JSON field map")
    rp.add_argument("--before", default=None, help="JSON field map (change detection)")
    args = p.parse_args(argv)

    if args.cmd == "residue":
        print(json.dumps(list_residue(), indent=2))
    elif args.cmd == "branch":
        print(json.dumps(get_branch(args.rule, args.index), indent=2))
    elif args.cmd == "record":
        after = json.loads(args.after)
        before = json.loads(args.before) if args.before else None
        print(json.dumps(check_record(after, before), indent=2))


if __name__ == "__main__":
    sys.exit(main())
