"""Sweep entry point.

Usage:
    .venv/bin/python -m tools.sweep.runner --org devhub
    .venv/bin/python -m tools.sweep.runner --org devhub --no-regressions
    .venv/bin/python -m tools.sweep.runner --dry-run     # quopilot-only, no SF

--dry-run skips the SF oracle entirely (no `sf` calls) and just exercises the
matrix + quopilot evaluator. Useful for validating the harness without a
deployed test bed.
"""

import argparse
import sys

from . import matrix, quopilot_oracle, sf_oracle, reporter
from .differ import compare, Verdict


def _make_row(case, sf_value, ql_value, verdict):
    # field_types mirrors what _prepare_evaluation_context stashes in production,
    # so generated regression tests exercise the same (type-aware) code path the
    # sweep did — without it, ISNULL/NULLVALUE fall back to a degraded mode.
    sf_type = quopilot_oracle._INPUT_TYPE_TO_SF_TYPE.get(case.spec.input_type)
    field_types = {case.spec.input_field: sf_type} if sf_type else {}
    return {
        "function": case.spec.name,
        "expression": case.spec.expression,
        "return_type": case.spec.return_type,
        "input_field": case.spec.input_field,
        "input_value": case.input_value,
        "record": case.record,
        "field_types": field_types,
        "sf_value": sf_value,
        "quopilot_value": None if isinstance(ql_value, quopilot_oracle._Unsupported) else ql_value,
        "quopilot_unsupported": getattr(ql_value, "reason", None),
        "verdict": verdict,
        "supported": case.spec.supported,
    }


def run(org, *, append_regressions=True, dry_run=False):
    cases = matrix.build_matrix()
    print(f"Matrix: {len(cases)} test cases across {len(matrix.FUNCTION_SPECS)} specs")

    # Quopilot side is always in-process and cheap — evaluate everything up front.
    ql_results = {id(c): quopilot_oracle.evaluate_case(c) for c in cases}

    if dry_run:
        print("Dry run: skipping SF oracle. Reporting quopilot results only.")
        rows = []
        for c in cases:
            ql = ql_results[id(c)]
            verdict = Verdict.GAP if isinstance(ql, quopilot_oracle._Unsupported) else "dry_run"
            rows.append(_make_row(c, None, ql, verdict))
        _print_summary(rows)
        return rows

    record_id = sf_oracle.get_test_record_id(org)
    print(f"Test record: {record_id}")

    # SF side: batch by (input_field, value) so each value-set costs one
    # update + one SOQL covering all dependent formula fields.
    groups = matrix.group_by_input(cases)
    print(f"SF batches: {len(groups)} (input_field, value) combinations")

    rows = []
    for i, ((input_field, value), group) in enumerate(sorted(groups.items(), key=str), 1):
        batch_failed = False
        try:
            sf_values = sf_oracle.evaluate_batch(org, record_id, input_field, value, group)
        except sf_oracle.SfOracleError as e:
            # A failed batch UPDATE means we couldn't establish ground truth for
            # this input value (e.g. a domain error / overflow in some formula
            # field blocked the record save). Mark the cases SF_ERROR — skipped,
            # NOT disagreements — so the harness can't manufacture false bugs.
            print(f"  [{i}/{len(groups)}] SF batch skipped ({input_field}={value!r}): {e}")
            batch_failed = True
            sf_values = {}
        for case in group:
            ql_value = ql_results[id(case)]
            if batch_failed:
                rows.append(_make_row(case, None, ql_value, Verdict.SF_ERROR))
                continue
            sf_value = sf_values.get(case.spec.field_api)
            verdict = compare(case.spec, sf_value, ql_value)
            rows.append(_make_row(case, sf_value, ql_value, verdict))
        if i % 10 == 0:
            print(f"  ...{i}/{len(groups)} batches")

    _print_summary(rows)
    json_path, md_path = reporter.write_reports(rows, append_regressions=append_regressions)
    print(f"\nReports written:\n  {json_path}\n  {md_path}")
    return rows


def _print_summary(rows):
    counts = {}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    print("\nSummary:")
    for verdict, n in sorted(counts.items()):
        print(f"  {verdict:12s} {n}")


def main(argv=None):
    p = argparse.ArgumentParser(description="SF-formula conformance sweep for quopilot")
    p.add_argument("--org", default="devhub", help="sf CLI target org alias")
    p.add_argument("--no-regressions", action="store_true",
                   help="don't append regression tests to tests/test_formula.py")
    p.add_argument("--dry-run", action="store_true",
                   help="quopilot-only; skip all SF calls")
    args = p.parse_args(argv)

    rows = run(args.org,
               append_regressions=not args.no_regressions,
               dry_run=args.dry_run)

    # Exit non-zero if real disagreements found (useful as a CI gate later).
    disagreements = sum(1 for r in rows if r["verdict"] == Verdict.DISAGREE)
    return 1 if disagreements else 0


if __name__ == "__main__":
    sys.exit(main())
