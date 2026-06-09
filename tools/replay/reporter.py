"""Graduate replay findings into permanent regression tests — the replay analog
of tools/sweep/reporter.

A replay finding is a rule-level disagreement: SF fired (or didn't) a rule on a
record, quopilot disagreed. Each generated test is self-contained — it embeds
the rule formula, the merged current record (+ _prior for change detection, +
_field_types for type-aware paths) restricted to the fields the formula
references, and asserts quopilot's fired/not-fired verdict matches Salesforce's.

Tests are FAILING-FIRST (they encode SF's verdict, which quopilot currently
disagrees with) — they turn green when the formula.py fix lands. Output also
includes a JSON + Markdown report.
"""

import json
import os
from datetime import datetime, timezone

from quopilot.rules.formula import extract_fields, parse_formula
from quopilot.storage import cache

from . import config

_HERE = os.path.dirname(os.path.abspath(__file__))
_RESULTS_DIR = os.path.normpath(os.path.join(_HERE, "..", "..", "replay_results"))
_TEST_FILE = os.path.normpath(os.path.join(_HERE, "..", "..", "tests", "test_formula.py"))


def _stamp():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M")


def _rule_formula(rule_name):
    rules = cache.load_validation_rules(config.OBJECT_TYPE, org_id=config.ORG_ID) or []
    for r in rules:
        if r["name"] == rule_name:
            return r["formula"]
    return None


def _referenced(formula):
    try:
        return sorted(extract_fields(parse_formula(formula)))
    except Exception:
        return []


def _build_test_block(finding, idx):
    """Return the source lines for one failing-first regression test, or None
    if the rule formula can't be resolved."""
    rule = finding["rule"]
    formula = _rule_formula(rule)
    if not formula:
        return None

    refs = _referenced(formula)
    field_types_all = cache.load_field_types(config.OBJECT_TYPE, org_id=config.ORG_ID) or {}

    # Merged states, restricted to the fields the formula actually reads (others
    # can't affect the result). current = baseline+before+after; prior =
    # baseline+before (the persisted state before the observed save).
    before = {**config.CLEAN_BASELINE, **(finding.get("before") or {})}
    current = {**before, **(finding.get("after") or {})}
    cur_r = {f: current.get(f) for f in refs if f in current}
    prior_r = {f: before.get(f) for f in refs if f in before}
    ft_r = {f: field_types_all[f] for f in refs if f in field_types_all}

    expected = rule in set(finding.get("sf_fired") or [])
    tname = f"test_replay_{_safe(rule)}_{idx}"

    record_literal = {**cur_r, "_prior": prior_r, "_field_types": ft_r}
    return [
        f"    def {tname}(self):",
        f"        # SF fired {sorted(finding.get('sf_fired') or [])}; "
        f"quopilot fired {sorted(finding.get('quopilot_fired') or [])} ({finding.get('verdict')})",
        f"        # after={finding.get('after')!r} before={finding.get('before')!r}",
        f"        record = {record_literal!r}",
        f"        result = evaluate(parse_formula({formula!r}), record, is_new=False)",
        f"        self.assertEqual(bool(result), {expected})",
        "",
    ]


def emit_test(finding):
    """Return a single paste-ready test block (string) for one finding — used by
    the MCP graduate tool for human review."""
    block = _build_test_block(finding, 1)
    return "\n".join(block) if block else None


def write_reports(findings):
    """Write JSON + Markdown, and append a ReplayFindings_<stamp> class of
    failing-first regression tests. Returns (json_path, md_path)."""
    os.makedirs(_RESULTS_DIR, exist_ok=True)
    stamp = _stamp()
    json_path = os.path.join(_RESULTS_DIR, f"{stamp}.json")
    md_path = os.path.join(_RESULTS_DIR, f"{stamp}.md")

    with open(json_path, "w") as f:
        json.dump({"count": len(findings), "findings": findings}, f, indent=2, default=str)

    with open(md_path, "w") as f:
        f.write(_markdown(stamp, findings))

    if findings:
        _append_tests(findings, stamp)
    return json_path, md_path


def _markdown(stamp, findings):
    lines = [f"# Per-rule replay findings — {stamp}", "",
             f"- Disagreements: **{len(findings)}**", ""]
    if findings:
        lines += ["| Rule | Branch | Verdict | SF | quopilot |", "|---|---|---|---|---|"]
        for fd in findings:
            lines.append(
                f"| `{fd['rule']}` | {fd.get('branch_index','?')} | {fd['verdict']} "
                f"| {sorted(fd.get('sf_fired') or [])} | {sorted(fd.get('quopilot_fired') or [])} |"
            )
    return "\n".join(lines) + "\n"


def _append_tests(findings, stamp):
    class_name = f"ReplayFindings_{stamp.replace('-', '_')}"
    out = [
        "", "",
        f"class {class_name}(unittest.TestCase):",
        f'    """Auto-generated from per-rule replay {stamp}. Each asserts',
        "    quopilot's fired/not-fired verdict for a rule matches Salesforce's",
        "    observed verdict on a record. Failing-first — turns green when the",
        '    formula.py fix lands. Review before committing."""',
        "",
    ]
    for idx, fd in enumerate(findings, 1):
        block = _build_test_block(fd, idx)
        if block:
            out += block
    with open(_TEST_FILE, "a") as f:
        f.write("\n".join(out))
    return class_name


def _safe(s):
    return "".join(c if c.isalnum() else "_" for c in str(s))[:48]
