"""Auto-triage runner: drain the untriaged disagreement backlog.

    .venv/bin/python -m tools.triage.runner               # triage untriaged rows
    .venv/bin/python -m tools.triage.runner --limit 50
    .venv/bin/python -m tools.triage.runner --dry-run     # don't annotate the collection

Annotates each disagreement doc in place with its triage result (the durable
state, so re-runs skip it) and writes a timestamped summary report. Read-only on
the disagreement *content* — only adds a `triage` field.
"""

import argparse
import sys

from quopilot.storage import disagreements as dstore

from . import engine, reporter


def _ensure_synced(object_type, org_id):
    """Triage reads rules + field_types from cache for re-eval and pattern match;
    Redis TTL is 1h, so a standalone run may find it cold."""
    from quopilot.rules.validation import sync_field_metadata, sync_validation_rules
    from quopilot.storage import cache
    if not cache.load_validation_rules(object_type, org_id=org_id):
        sync_validation_rules(object_type, org_id=org_id)
        sync_field_metadata(object_type, org_id=org_id)


def run(limit=200, dry_run=False, org_id=None):
    docs = dstore.load_untriaged(org_id=org_id, limit=limit)
    # Warm the cache for the object types present in the backlog.
    for ot in {d.get("object_type") for d in docs if d.get("object_type")}:
        _ensure_synced(ot, org_id or next((d.get("org_id") for d in docs
                                           if d.get("object_type") == ot), None))
    print(f"Untriaged disagreements: {len(docs)}")
    if not docs:
        return []

    rows = []
    for doc in docs:
        triage = engine.triage_one(doc)
        if not dry_run:
            dstore.annotate_triage(doc["_id"], triage)
        rows.append({
            "doc_id": str(doc.get("_id")),
            "rule_names": doc.get("rule_names"),
            "kind": doc.get("kind"),
            "triage": triage,
        })
        print(f"  {triage.get('status'):9s} {triage.get('actionability'):12s} "
              f"[{triage.get('source')}] {doc.get('rule_names')} — {triage.get('bug_class')}")

    json_path, md_path = reporter.write_report(rows)
    print(f"\nReport: {json_path}\n        {md_path}")
    if dry_run:
        print("(dry run — collection NOT annotated)")
    return rows


def main(argv=None):
    p = argparse.ArgumentParser(description="Auto-triage disagreements")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--org", default=None, help="restrict to one org_id")
    args = p.parse_args(argv)
    run(limit=args.limit, dry_run=args.dry_run, org_id=args.org)
    return 0


if __name__ == "__main__":
    sys.exit(main())
