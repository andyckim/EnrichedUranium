"""Timestamped, append-only triage summary reports (JSON + Markdown).

The disagreement docs are annotated in place (the durable triage state); these
reports are a per-run human-readable summary. New report each run; never deletes
or overwrites prior ones."""

import json
import os
from datetime import datetime, timezone

_HERE = os.path.dirname(os.path.abspath(__file__))
_RESULTS_DIR = os.path.normpath(os.path.join(_HERE, "..", "..", "triage_results"))


def write_report(rows):
    """rows: list of {doc_id, rule_names, kind, triage}. Returns (json, md) paths."""
    os.makedirs(_RESULTS_DIR, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M")
    json_path = os.path.join(_RESULTS_DIR, f"{stamp}.json")
    md_path = os.path.join(_RESULTS_DIR, f"{stamp}.md")

    with open(json_path, "w") as f:
        json.dump({"count": len(rows), "triaged": rows}, f, indent=2, default=str)
    with open(md_path, "w") as f:
        f.write(_markdown(stamp, rows))
    return json_path, md_path


def _markdown(stamp, rows):
    by_status, by_action, by_source = {}, {}, {}
    for r in rows:
        t = r["triage"]
        by_status[t.get("status")] = by_status.get(t.get("status"), 0) + 1
        by_action[t.get("actionability")] = by_action.get(t.get("actionability"), 0) + 1
        by_source[t.get("source")] = by_source.get(t.get("source"), 0) + 1

    lines = [f"# Triage run — {stamp}", "", f"Triaged **{len(rows)}** disagreement(s).", ""]
    lines += ["## By status", ""] + [f"- {k}: {v}" for k, v in sorted(by_status.items())] + [""]
    lines += ["## By actionability", ""] + [f"- {k}: {v}" for k, v in sorted(by_action.items())] + [""]
    lines += ["## By source (pattern vs llm vs re-eval)", ""] + \
             [f"- {k}: {v}" for k, v in sorted(by_source.items())] + [""]

    actionable = [r for r in rows if r["triage"].get("actionability") == "fix"]
    if actionable:
        lines += ["## Actionable (real quopilot bugs to fix)", "",
                  "| Rule(s) | Class | Root cause | Proposed fix |", "|---|---|---|---|"]
        for r in actionable:
            t = r["triage"]
            lines.append(
                f"| {', '.join(r.get('rule_names') or [])} | {t.get('bug_class')} "
                f"| {t.get('root_cause')} | {t.get('proposed_fix')} |"
            )
        lines.append("")
    return "\n".join(lines)
