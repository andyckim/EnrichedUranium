"""Phase 1 replay runner: drive the hand-written cases through both oracles
and diff. Proves the save-based + change-detection loop end to end before any
generator sits on top.

Usage:
    .venv/bin/python -m tools.replay.runner
"""

import sys

from . import sf_oracle, quopilot_oracle, cases, config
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


def main():
    _, disagreements = run()
    return 1 if disagreements else 0


if __name__ == "__main__":
    sys.exit(main())
