"""Run output: timestamped JSON + Markdown into eval_results/ (gitignored).

Same shape as tools/sweep/reporter.py. The Markdown leads with the gate table
(metric, this run, baseline, threshold, pass/fail) so the merge decision is the
first thing on screen, then a "Failures to fix" work queue listing each failing
case with its rule/branch, the LLM output, and the specific verdict — the same
"here is your work queue" layout as the sweep's Disagreements table.
"""

import json
import os
from datetime import datetime, timezone

from . import config
from .checks.fix_verify import Verdict

_FAILING_VERDICTS = (Verdict.INEFFECTIVE, Verdict.PARTIAL, Verdict.ERROR)


def _stamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M")


def write_reports(payload):
    """Write {stamp}.json + {stamp}.md. Returns (json_path, md_path)."""
    os.makedirs(config.RESULTS_DIR, exist_ok=True)
    stamp = _stamp()
    json_path = os.path.join(config.RESULTS_DIR, f"{stamp}.json")
    md_path = os.path.join(config.RESULTS_DIR, f"{stamp}.md")

    with open(json_path, "w") as f:
        json.dump(payload, f, indent=2, default=str, sort_keys=True)
    with open(md_path, "w") as f:
        f.write(render_markdown(stamp, payload))
    return json_path, md_path


def render_markdown(stamp, payload):
    summary = payload["summary"]
    lines = [
        f"# LLM explanation eval — {stamp}",
        "",
        f"- Dataset: **{payload['dataset']}**"
        f"{' (holdout)' if payload.get('holdout') else ''}"
        f" — {summary['total']} scored case(s)",
        f"- Mode: **{payload['mode']}**"
        f"{'  ·  checks-only (no network)' if payload.get('checks_only') else ''}",
        f"- Model under test: `{payload.get('model') or 'n/a (scored from the log)'}`",
        f"- Baseline: `{payload.get('baseline_path') or 'none'}`",
        "",
        "## Gate",
        "",
        "| Metric | This run | Baseline | Threshold | Status |",
        "|---|---|---|---|---|",
    ]
    for row in payload["gate"]:
        lines.append(
            f"| `{row['metric']}` | {_fmt(row['value'])} | {_fmt(row['baseline'])} "
            f"| {row['absolute']} (±{row['tolerance']}) "
            f"| **{row['status']}**{' — ' + row['reason'] if row['reason'] else ''} |"
        )

    lines += ["", "## Verdicts", "",
              "| Verdict | Count |", "|---|---|"]
    for verdict, n in summary["verdicts"].items():
        lines.append(f"| `{verdict}` | {n} |")

    if summary.get("non_reproducing") or summary.get("reconstructed"):
        lines += [
            "",
            f"- Non-reproducing cases (dataset defects, excluded from verdicts): "
            f"**{summary.get('non_reproducing', 0)}**",
            f"- Reconstructed capsules (reported separately, never blended into the "
            f"headline): **{summary.get('reconstructed', 0)}**",
        ]

    mismatches = payload.get("expectation_mismatches") or []
    lines += ["", "## Checker self-check", ""]
    if mismatches:
        lines += [f"**{len(mismatches)} expectation mismatch(es)** — the CHECKERS "
                  "changed behaviour, not the model.", "",
                  "| Case | Field | Expected | Actual |", "|---|---|---|---|"]
        for m in mismatches:
            lines.append(f"| `{m['case_id']}` | {m['field']} | `{m['expected']!r}` "
                         f"| `{m['actual']!r}` |")
    else:
        lines.append("All pinned expectations hold.")

    failures = [r for r in payload["rows"]
                if r["verdict"] in _FAILING_VERDICTS
                or r.get("grounded_pass") is False
                or r.get("pii_pass") is False
                or r.get("jargon_pass") is False]
    lines += ["", "## Failures to fix", ""]
    if failures:
        lines += ["| Rule | Branch | Verdict | Problem | Fix text |", "|---|---|---|---|---|"]
        for r in failures:
            problem = r.get("detail") or ""
            if r.get("invented_fields"):
                problem = f"invented field(s): {', '.join(r['invented_fields'])}"
            elif r.get("pii_pass") is False:
                problem = f"PII/Id: {', '.join(r.get('pii') or [])}"
            elif r.get("jargon_pass") is False:
                problem = f"jargon: {', '.join(r.get('jargon') or [])}"
            lines.append(
                f"| `{r['rule_name']}` | {r['branch_index']} | `{r['verdict']}` "
                f"| {problem} | {_cell(r.get('fix'))} |"
            )
    else:
        lines.append("None.")

    strata = payload.get("per_stratum") or {}
    if strata:
        lines += ["", "## Per stratum", "",
                  "| Stratum | n | fix_verified | unparseable | grounded |",
                  "|---|---|---|---|---|"]
        for name, s in strata.items():
            lines.append(f"| `{name}` | {s['total']} | {_fmt(s['fix_verified_rate'])} "
                         f"| {_fmt(s['fix_unparseable_rate'])} "
                         f"| {_fmt(s['grounded_pass_rate'])} |")

    return "\n".join(lines) + "\n"


def _fmt(v):
    return "—" if v is None else (f"{v:.3f}" if isinstance(v, float) else str(v))


def _cell(text):
    if not text:
        return "—"
    return str(text).replace("|", "\\|")[:120]


# ── Baselines ──

def baseline_path(name):
    return os.path.join(config.BASELINE_DIR, f"{name}.json")


def load_baseline(name):
    path = baseline_path(name)
    if not os.path.exists(path):
        return None, None
    with open(path) as f:
        return json.load(f), path


def write_baseline(name, summary, *, dataset_name, mode, model):
    os.makedirs(config.BASELINE_DIR, exist_ok=True)
    path = baseline_path(name)
    payload = {
        "dataset": dataset_name,
        "mode": mode,
        "model": model,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "metrics": {k: summary.get(k) for k in config.GATES},
    }
    with open(path, "w") as f:
        json.dump(payload, f, indent=2, sort_keys=True)
    return path


def print_summary(payload):
    summary = payload["summary"]
    print("\nVerdicts:")
    for verdict, n in summary["verdicts"].items():
        print(f"  {verdict:18s} {n}")
    print("\nGate:")
    for row in payload["gate"]:
        print(f"  {row['status']:7s} {row['metric']:22s} {_fmt(row['value']):>7s}"
              f"  (gate {row['absolute']}{', ' + row['reason'] if row['reason'] else ''})")
    mismatches = payload.get("expectation_mismatches") or []
    if mismatches:
        print(f"\nChecker self-check: {len(mismatches)} MISMATCH(ES)")
        for m in mismatches:
            print(f"  {m['case_id']}  {m['field']}: expected {m['expected']!r}, "
                  f"got {m['actual']!r}")
    else:
        print("\nChecker self-check: all pinned expectations hold")
