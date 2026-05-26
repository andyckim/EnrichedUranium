"""Phase 1 replay runner: drive the hand-written cases through both oracles
and diff. Proves the save-based + change-detection loop end to end before any
generator sits on top.

Usage:
    .venv/bin/python -m tools.replay.runner
"""

import sys

from . import sf_oracle, quopilot_oracle, cases, config, record_gen
from .differ import diff, Verdict


def ensure_synced():
    """Make sure rules + field metadata are in the cache (Redis TTL is 1h, so a
    standalone run after a gap finds it cold). Mirrors _get_cached_rules' lazy
    sync, but explicit so the replay is self-sufficient."""
    from quopilot.storage import cache
    from quopilot.rules.validation import sync_validation_rules, sync_field_metadata
    if not cache.load_validation_rules(config.OBJECT_TYPE, org_id=config.ORG_ID):
        print("Cache cold — syncing rules + field metadata...")
        sync_validation_rules(config.OBJECT_TYPE, org_id=config.ORG_ID)
        sync_field_metadata(config.OBJECT_TYPE, org_id=config.ORG_ID)


def run():
    ensure_synced()
    rows = []
    for case in cases.CASES:
        before = case.before or None
        try:
            sf_fired = sf_oracle.fired_rules(case.after, before_fields=before)
        except sf_oracle.SfOracleError as e:
            print(f"  [{case.name}] SF oracle error: {e}")
            rows.append({"case": case.name, "verdict": "sf_error", "detail": str(e)})
            continue

        ql_fired = quopilot_oracle.fired_rules(case.after, before_fields=before)
        verdict, detail = diff(sf_fired, ql_fired)
        rows.append({
            "case": case.name,
            "verdict": verdict,
            "sf_fired": sorted(sf_fired),
            "quopilot_fired": sorted(ql_fired),
            "detail": detail,
        })
        mark = "OK " if verdict == Verdict.AGREE else "XX "
        print(f"  {mark}{case.name:28s} verdict={verdict}")
        print(f"        SF={sorted(sf_fired)}  quopilot={sorted(ql_fired)}")
        if detail.get("missed"):
            print(f"        MISSED (FN): {detail['missed']}")
        if detail.get("extra"):
            print(f"        EXTRA  (FP): {detail['extra']}")

    print()
    agree = sum(1 for r in rows if r["verdict"] == Verdict.AGREE)
    print(f"Summary: {agree}/{len(rows)} agree")
    disagreements = [r for r in rows if r["verdict"] not in (Verdict.AGREE,)]
    return rows, disagreements


def run_generated():
    """Phase 2: auto-generate a record per branch of every rule, run each
    through both oracles, and classify. Reports branch coverage, the residue
    the heuristic couldn't generate (→ Phase 3 LLM), and any disagreements."""
    ensure_synced()
    from quopilot.storage import cache
    rules = cache.load_validation_rules(config.OBJECT_TYPE, org_id=config.ORG_ID) or []

    stats = {"agree": 0, "disagreement": 0, "ineffective": 0, "ungenerable": 0, "sf_error": 0}
    residue = []        # branches the heuristic couldn't generate
    findings = []       # real disagreements

    for rule in rules:
        for gc in record_gen.generate_for_rule(rule):
            tag = f"{gc.rule_name}#branch{gc.branch_index}"
            if gc.ungenerable:
                stats["ungenerable"] += 1
                residue.append((tag, gc.ungenerable))
                print(f"  -- {tag:48s} UNGENERABLE: {gc.ungenerable}")
                continue
            before = gc.before or None
            try:
                sf_fired = sf_oracle.fired_rules(gc.after, before_fields=before)
            except sf_oracle.SfOracleError as e:
                stats["sf_error"] += 1
                print(f"  !! {tag:48s} SF_ERROR: {e}")
                continue
            ql_fired = quopilot_oracle.fired_rules(gc.after, before_fields=before)

            if not sf_fired and not ql_fired:
                stats["ineffective"] += 1     # record didn't exercise the branch
                print(f"  ~~ {tag:48s} ineffective (neither side fired)")
                continue
            verdict, detail = diff(sf_fired, ql_fired)
            if verdict == Verdict.AGREE:
                stats["agree"] += 1
                print(f"  OK {tag:48s} agree {sorted(sf_fired)}")
            else:
                stats["disagreement"] += 1
                findings.append({
                    "rule": gc.rule_name, "branch_index": gc.branch_index,
                    "after": gc.after, "before": gc.before, "verdict": verdict,
                    "sf_fired": sorted(sf_fired), "quopilot_fired": sorted(ql_fired),
                    "detail": detail,
                })
                print(f"  XX {tag:48s} {verdict}  SF={sorted(sf_fired)} QL={sorted(ql_fired)}")

    print("\nGenerated-replay summary:")
    for k, v in stats.items():
        print(f"  {k:14s} {v}")
    if residue:
        print(f"\nResidue for Phase 3 (LLM) — {len(residue)} ungenerable branches:")
        for tag, reason in residue:
            print(f"  {tag}: {reason}")

    # Graduate disagreements into permanent failing-first regression tests,
    # the same way the sweep does. Skipped with --no-graduate.
    if findings and "--no-graduate" not in sys.argv:
        from . import reporter
        json_path, md_path = reporter.write_reports(findings)
        print(f"\nGraduated {len(findings)} finding(s) → regression tests + reports:")
        print(f"  {json_path}\n  {md_path}")

    return findings, residue


def main():
    if "--generate" in sys.argv:
        findings, _ = run_generated()
        return 1 if findings else 0
    _, disagreements = run()
    return 1 if disagreements else 0


if __name__ == "__main__":
    sys.exit(main())
