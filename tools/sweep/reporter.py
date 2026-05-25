"""Sweep output: machine-readable JSON, human Markdown summary, and
auto-appended regression tests for tests/test_formula.py.

Regression tests are only generated for DISAGREE verdicts (real value bugs),
never for GAP (known unsupported functions) — auto-asserting an unimplemented
function would just produce a wall of expected failures. Gaps are reported for
visibility but tracked separately.
"""

import json
import os
from datetime import datetime, timezone

from .differ import Verdict

_HERE = os.path.dirname(os.path.abspath(__file__))
_RESULTS_DIR = os.path.normpath(os.path.join(_HERE, "..", "..", "sweep_results"))
_TEST_FILE = os.path.normpath(os.path.join(_HERE, "..", "..", "tests", "test_formula.py"))


def _stamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M")


def write_reports(rows, *, append_regressions=True):
    """rows: list of result dicts (see runner._make_row). Writes JSON + MD,
    optionally appends a regression test class to tests/test_formula.py.
    Returns the JSON path."""
    os.makedirs(_RESULTS_DIR, exist_ok=True)
    stamp = _stamp()

    json_path = os.path.join(_RESULTS_DIR, f"{stamp}.json")
    md_path = os.path.join(_RESULTS_DIR, f"{stamp}.md")

    summary = _summarize(rows)
    with open(json_path, "w") as f:
        json.dump({"summary": summary, "results": rows}, f, indent=2, default=str)

    with open(md_path, "w") as f:
        f.write(_render_markdown(stamp, summary, rows))

    if append_regressions:
        disagreements = [r for r in rows if r["verdict"] == Verdict.DISAGREE]
        if disagreements:
            _append_regression_tests(disagreements, stamp)

    return json_path, md_path


def _summarize(rows):
    counts = {Verdict.AGREE: 0, Verdict.DISAGREE: 0, Verdict.GAP: 0, Verdict.SF_ERROR: 0}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    return {"total": len(rows), **counts}


def _render_markdown(stamp, summary, rows):
    lines = [
        f"# Formula conformance sweep — {stamp}",
        "",
        f"- Total cases: **{summary['total']}**",
        f"- Agree: **{summary[Verdict.AGREE]}**",
        f"- Disagreements (candidate bugs): **{summary[Verdict.DISAGREE]}**",
        f"- Gaps (quopilot unsupported): **{summary[Verdict.GAP]}**",
        f"- SF errors (formula didn't compile): **{summary[Verdict.SF_ERROR]}**",
        "",
    ]

    disagreements = [r for r in rows if r["verdict"] == Verdict.DISAGREE]
    if disagreements:
        lines += ["## Disagreements (fix these)", "",
                  "| Function | Input | SF | quopilot | Formula |",
                  "|---|---|---|---|---|"]
        for r in disagreements:
            lines.append(
                f"| `{r['function']}` | `{r['input_value']!r}` | `{r['sf_value']!r}` "
                f"| `{r['quopilot_value']!r}` | `{r['expression']}` |"
            )
        lines.append("")

    gaps = sorted({r["function"] for r in rows if r["verdict"] == Verdict.GAP})
    if gaps:
        lines += ["## Gaps (unsupported in quopilot)", "",
                  ", ".join(f"`{g}`" for g in gaps), ""]

    return "\n".join(lines)


def _safe_ident(s):
    return "".join(c if c.isalnum() else "_" for c in str(s))[:40]


def _append_regression_tests(disagreements, stamp):
    """Append a SweepFindings_<stamp> test class capturing each disagreement.

    Each test asserts quopilot now matches SF's observed value. Generated tests
    FAIL until the underlying formula.py bug is fixed — that's intended: they're
    failing-first regressions that turn green when the fix lands. Marked with a
    comment pointing back to the sweep report.
    """
    class_name = f"SweepFindings_{stamp.replace('-', '_')}"
    out = [
        "",
        "",
        f"class {class_name}(unittest.TestCase):",
        f'    """Auto-generated from sweep {stamp}. Each test asserts quopilot',
        "    matches Salesforce's observed evaluation. Failing-first — turns green",
        "    when the formula.py fix lands. Review before committing; some may be",
        '    SF quirks worth @unittest.skip rather than fixing."""',
        "",
    ]
    seen = set()
    for r in disagreements:
        tname = f"test_{_safe_ident(r['function'])}_{_safe_ident(r['input_value'])}"
        # Disambiguate collisions (same function+value rendered identically).
        base = tname
        i = 2
        while tname in seen:
            tname = f"{base}_{i}"
            i += 1
        seen.add(tname)

        expr = r["expression"].replace('"', '\\"')
        record = r["record"]
        expected = r["sf_value"]
        # Pass field_types so type-aware paths (ISNULL/NULLVALUE) evaluate the
        # way they do in production behind _prepare_evaluation_context.
        ft = r.get("field_types") or {}
        ft_arg = f", field_types={ft!r}" if ft else ""
        out += [
            f"    def {tname}(self):",
            f"        # SF returned {expected!r}; quopilot returned {r['quopilot_value']!r}",
            f"        result = run(\"{expr}\", {record!r}{ft_arg})",
            f"        self.assertEqual(result, {expected!r})",
            "",
        ]

    with open(_TEST_FILE, "a") as f:
        f.write("\n".join(out))

    return class_name
