"""Per-case scoring rollup, run metrics, and the baseline comparison.

`score_case` runs the four checks over one case and returns a flat row.
`summarize` turns rows into the metric table from report §7. `compare_baseline`
decides whether the run passes: a metric fails when it breaches its ABSOLUTE
gate, or when it drifts past its TOLERANCE from the committed baseline even
though the absolute gate still holds.

Two accounting rules that carry the honesty of the whole system:

  - `fix_unparseable` is EXCLUDED from `fix_verified_rate`'s denominator. It is
    neither a pass nor a fail of D1; folding it in either direction would let
    the model launder a phrasing regression into a correctness number. It has
    its own gated metric instead.
  - Cases whose capsule is `reconstructed` are scored, but their verdicts are
    reported in a SEPARATE column and never blended into the headline. Their
    priors are a derived guess, so a failure there might be the dataset's fault.
"""

from . import config, engine
from .checks import fix_verify, grounded, lint, shape
from .checks.fix_verify import Verdict


def score_case(case, llm_output, *, target_field=None, target_field_known=False):
    """Score one case against one (description, fix) pair.

    llm_output: {"description", "fix", "status"}. A status other than 'ok' means
    there is nothing to score — the row records that as `fix_na` plus
    `llm_error`, which is what feeds llm_error_rate.
    """
    row = {
        "case_id": case.case_id,
        "rule_name": case.rule_name,
        "branch_index": case.branch_index,
        "stratum": case.stratum,
        "capsule": case.capsule,
        "source": case.source,
        "description": (llm_output or {}).get("description"),
        "fix": (llm_output or {}).get("fix"),
        "llm_status": (llm_output or {}).get("status"),
        "llm_error": (llm_output or {}).get("status") != "ok",
        "reproduces": None,
        "verdict": Verdict.NA,
        "collateral": [],
        "at_risk": [],
        "grounded_pass": None,
        "jargon_pass": None,
        "pii_pass": None,
        "shape_ok": None,
        "problems": [],
        "detail": "",
    }

    try:
        ctx = engine.build_context(case)
    except engine.EngineError as e:
        row["verdict"] = Verdict.ERROR
        row["reproduces"] = False
        row["detail"] = str(e)
        return row

    fired = engine.branch_fires(ctx)
    row["reproduces"] = fired is True
    if not row["reproduces"]:
        # The case no longer reproduces its own fire, so every verdict below
        # would be measuring the dataset rather than the model. Report it as an
        # error and let the reporter surface it as a dataset defect.
        row["verdict"] = Verdict.ERROR
        row["detail"] = f"case does not reproduce (branch evaluated to {fired!r})"
        return row

    description = row["description"]
    fix = row["fix"]

    shape_result = shape.check(description, fix,
                               branch_fields=ctx.branch_fields,
                               target_field=target_field,
                               target_field_known=target_field_known)
    row["shape_ok"] = shape_result["shape_ok"]
    row["problems"] = shape_result["problems"]
    row["target_field_check"] = shape_result["target_field_check"]

    if row["llm_error"]:
        # There is no text, so lint and grounding have nothing to judge. They
        # stay None so `_pass_rate` leaves the row out of their denominators
        # entirely — the same discipline `fix_unparseable` gets. Counting them
        # as passes would let a run of total LLM failures inflate three gated
        # quality metrics. `shape_ok` above still fails, honestly.
        row["detail"] = f"no output to verify (llm_status={row['llm_status']!r})"
        return row

    lint_result = lint.check(description, fix)
    row["jargon_pass"] = lint_result["jargon_pass"]
    row["pii_pass"] = lint_result["pii_pass"]
    row["jargon"] = lint_result["jargon"]
    row["pii"] = lint_result["pii"] + [f"sf_id:{i}" for i in lint_result["sf_id"]]

    grounded_result = grounded.check(ctx, description, fix)
    row["grounded_pass"] = grounded_result["grounded_pass"]
    row["invented_fields"] = grounded_result["invented_fields"]
    row["invented_values"] = grounded_result["invented_values"]
    row["vocabulary"] = grounded_result["vocabulary"]

    fix_result = fix_verify.check(ctx, fix)
    row["verdict"] = fix_result["verdict"]
    row["edit"] = fix_result["edit"]
    row["applied_value"] = fix_result["applied_value"]
    row["collateral"] = fix_result["collateral"]
    row["at_risk"] = fix_result["at_risk"]
    row["detail"] = fix_result["detail"]
    return row


def _rate(numerator, denominator):
    return None if not denominator else round(numerator / denominator, 4)


def summarize(rows, *, native_only=True):
    """Compute the run's metric table. `native_only` excludes reconstructed capsules."""
    scored = [r for r in rows if not native_only or r["capsule"] != "reconstructed"]
    total = len(scored)

    counts = {}
    for r in scored:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1

    verified = counts.get(Verdict.VERIFIED, 0)
    partial = counts.get(Verdict.PARTIAL, 0)
    ineffective = counts.get(Verdict.INEFFECTIVE, 0)
    unparseable = counts.get(Verdict.UNPARSEABLE, 0)
    # Unparseable is deliberately absent from this denominator — see the module
    # docstring. So are NA/ERROR rows, which had no output to verify.
    verifiable = verified + partial + ineffective
    # Numerator and denominator must describe the SAME population. `collateral`
    # is populated whenever the branch stops firing, which includes fix_partial,
    # so counting it over every row while dividing by the verified ones alone
    # would let the rate exceed 1.0 and trip the max gate spuriously.
    collateral = sum(1 for r in scored
                     if r["verdict"] == Verdict.VERIFIED and r.get("collateral"))

    def _pass_rate(key):
        judged = [r for r in scored if r.get(key) is not None]
        return _rate(sum(1 for r in judged if r[key]), len(judged))

    return {
        "total": total,
        "verdicts": dict(sorted(counts.items())),
        "fix_verified_rate": _rate(verified, verifiable),
        "fix_unparseable_rate": _rate(unparseable, total),
        "fix_collateral_rate": _rate(collateral, verified),
        "grounded_pass_rate": _pass_rate("grounded_pass"),
        "jargon_pass_rate": _pass_rate("jargon_pass"),
        "pii_pass_rate": _pass_rate("pii_pass"),
        "shape_pass_rate": _pass_rate("shape_ok"),
        "llm_error_rate": _rate(sum(1 for r in scored if r.get("llm_error")), total),
        "non_reproducing": sum(1 for r in rows if r.get("reproduces") is False),
        "reconstructed": sum(1 for r in rows if r["capsule"] == "reconstructed"),
    }


def per_stratum(rows):
    """Per-stratum breakdown. An aggregate that holds steady while one stratum
    collapses is exactly the failure an aggregate hides."""
    by = {}
    for r in rows:
        by.setdefault(r["stratum"] or "(none)", []).append(r)
    return {k: summarize(v) for k, v in sorted(by.items())}


def compare_baseline(summary, baseline, *, apply_gates=True):
    """Return the gate table: one row per metric, with a pass/fail decision.

    A metric with no measurement (None — e.g. no verifiable cases at all) is
    reported as `skipped` rather than passed. Silence is not a pass.

    `apply_gates=False` reports the metrics without judging them. The golden
    dataset sets it (via its manifest): it is a CHECKER fixture that contains
    deliberately bad explanations, so its quality metrics are meaningless as a
    model gate — its exit code comes from the expectation self-check instead.
    """
    table = []
    base_metrics = (baseline or {}).get("metrics", {})
    for metric, gate in config.GATES.items():
        value = summary.get(metric)
        base = base_metrics.get(metric)
        row = {"metric": metric, "value": value, "baseline": base,
               "absolute": gate["absolute"], "tolerance": gate["tolerance"],
               "status": "pass", "reason": ""}

        if not apply_gates:
            row["status"] = "n/a"
            row["reason"] = "informational (dataset is a checker fixture)"
            table.append(row)
            continue

        if value is None:
            row["status"] = "skipped"
            row["reason"] = "not measured in this run"
            table.append(row)
            continue

        if gate["direction"] == "min":
            if value < gate["absolute"]:
                row["status"] = "fail"
                row["reason"] = f"below absolute gate {gate['absolute']}"
            elif base is not None and value < base - gate["tolerance"]:
                row["status"] = "fail"
                row["reason"] = f"regressed {round(base - value, 4)} vs baseline {base}"
        else:
            if value > gate["absolute"]:
                row["status"] = "fail"
                row["reason"] = f"above absolute gate {gate['absolute']}"
            elif base is not None and value > base + gate["tolerance"]:
                row["status"] = "fail"
                row["reason"] = f"regressed {round(value - base, 4)} vs baseline {base}"
        table.append(row)
    return table


def gate_failed(table):
    return any(r["status"] == "fail" for r in table)


# ── Self-check: do the CHECKERS still work? ──

_EXPECTABLE = ("fix_verdict", "grounded_pass", "jargon_pass", "pii_pass", "shape_ok",
               "collateral", "invented_fields")


def check_expectations(cases, rows):
    """Compare each case's `expect` block against what the checkers concluded.

    This is what the golden dataset is FOR. The metric table above measures the
    model; this measures the harness. A case may also pin
    `expect.deterministic_fix_op`, which asserts that Tier A still parses
    `_fix_for_condition`'s OWN sentence for that branch into the named op —
    the coupling that turns a change to describer.py into a change that has to
    explain itself.

    Returns a list of mismatch dicts; empty means the checkers are intact.
    """
    by_id = {r["case_id"]: r for r in rows}
    mismatches = []
    for case in cases:
        expect = case.expect or {}
        if not expect:
            continue
        row = by_id.get(case.case_id)
        if row is None:
            mismatches.append({"case_id": case.case_id, "field": "(row)",
                               "expected": "scored", "actual": "missing"})
            continue
        for key in _EXPECTABLE:
            if key not in expect:
                continue
            actual = row["verdict"] if key == "fix_verdict" else row.get(key)
            if actual != expect[key]:
                mismatches.append({
                    "case_id": case.case_id, "rule_name": case.rule_name,
                    "field": key, "expected": expect[key], "actual": actual,
                    "detail": row.get("detail", ""),
                })
        if "deterministic_fix_op" in expect:
            try:
                ctx = engine.build_context(case)
                actual = fix_verify.deterministic_fix_op(ctx)
            except Exception as e:
                actual = f"raised: {e}"
            if actual != expect["deterministic_fix_op"]:
                mismatches.append({
                    "case_id": case.case_id, "rule_name": case.rule_name,
                    "field": "deterministic_fix_op",
                    "expected": expect["deterministic_fix_op"], "actual": actual,
                    "detail": "_fix_for_condition's own sentence no longer parses "
                              "to the expected edit",
                })
    return mismatches
