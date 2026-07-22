"""Eval entry point.

    # Deterministic checks only — no Anthropic calls at all, hermetic
    .venv/bin/python -m tools.eval.runner --dataset golden --checks-only --mode score-logged

    # Score the outputs already stored in the log, don't regenerate
    .venv/bin/python -m tools.eval.runner --dataset v1 --mode score-logged

    # Full offline eval: re-run the model under test, then score
    .venv/bin/python -m tools.eval.runner --dataset v1

    .venv/bin/python -m tools.eval.runner --dataset v1 --holdout
    .venv/bin/python -m tools.eval.runner --dataset v1 --set-baseline v1

Two run modes, and the distinction matters:

  --mode generate (default)  The harness calls `_llm_explain_branch` itself for
      each case, so it measures the CURRENT code — that is what makes it a
      prompt/model regression gate rather than a history report. It is also the
      only mode that observes target_field at all, though only AFTER production
      has nulled an out-of-branch choice, so it can report `missing` but never
      `invented` — see checks/shape.py.

  --mode score-logged        Scores `logged_llm` straight from the case. Costs
      nothing, retro-scores a dataset, and is what the online path will use.
      target_field is reported `n/a` here, honestly.

--checks-only is a hard promise of zero network calls, so it forces
score-logged; asking for generate at the same time is an error rather than a
silent downgrade. That promise is what lets the golden subset gate CI.

Exit code: non-zero when a gate breaches, when the checker self-check finds an
expectation mismatch, or when the dataset itself is broken — same convention as
tools/sweep/runner.py.
"""

import argparse
import sys
import uuid

from . import config, dataset, differ, reporter


def _open_generate_run():
    """Give this generate run a private, EMPTY explanation cache, and return the
    org namespace it should read and write under.

    Two things are load-bearing here, and generate mode is a history report
    rather than a regression gate without both:

      - The org id must be truthy: `cache._ns` RAISES on a falsy org by design
        (the retired `_global` namespace), so `org_id=None` blows up before
        `_llm_explain_branch`'s own try/except on the redis and mongodb
        backends. It must also be UNIQUE per run, because the L2 key is
        `sha256(deterministic_description + field_values)` — it carries neither
        the prompt nor the model, so the same case before and after a prompt
        edit is one indistinguishable key. A constant namespace would replay
        the previous run's answers, spend no tokens, report no change, and bake
        stale numbers into a `--set-baseline`. The per-run namespaces are
        TTL-bounded (`_LLM_EXPLAIN_TTL`), so they expire on their own.
      - The in-process L1 (`_llm_cache`) is keyed the SAME way and is not
        namespaced by org at all, so a fresh L2 namespace alone would still be
        answered from L1 within one process. Clearing it once per run — never
        per case, which would defeat nothing and hide real intra-run reuse —
        closes that.

    Both are deliberately confined to this path: score-logged and --checks-only
    make no model calls and must keep their zero-network guarantee untouched.
    """
    from quopilot.rules.formula import llm as _llm
    _llm._llm_cache.clear()
    return f"__qp_eval__{uuid.uuid4().hex}"


def _generate(case, org_id):
    """Re-run the model under test for one case. Returns (output, target_field)."""
    from quopilot.rules.formula import describe_formula
    from quopilot.rules.formula.llm import _llm_explain_branch

    from . import engine
    ctx = engine.build_context(case)
    deterministic = describe_formula(ctx.branch_node, ctx.label_map)
    result = _llm_explain_branch(deterministic, ctx.branch_node, ctx.record,
                                 ctx.label_map, org_id=org_id)
    if not result:
        return {"description": None, "fix": None, "status": "failed"}, None
    return ({"description": result["description"], "fix": result["fix"], "status": "ok"},
            result.get("target_field"))


def run(*, dataset_name, mode="generate", checks_only=False, holdout=False,
        baseline_name=None, write_report=True, native_only=True):
    cases = dataset.load(dataset_name, holdout=holdout)
    manifest = dataset.load_manifest(dataset_name)
    print(f"Dataset {dataset_name}{' (holdout)' if holdout else ''}: {len(cases)} case(s)")

    eval_org_id = _open_generate_run() if mode == "generate" else None

    rows = []
    for case in cases:
        target_field, target_known = None, False
        if mode == "generate":
            try:
                output, target_field = _generate(case, eval_org_id)
                target_known = True
            except Exception as e:
                output = {"description": None, "fix": None, "status": "failed"}
                print(f"  generate failed for {case.case_id}: {e}")
        else:
            output = dict(case.logged_llm or {})

        rows.append(differ.score_case(case, output, target_field=target_field,
                                      target_field_known=target_known))

    summary = differ.summarize(rows, native_only=native_only)
    baseline, baseline_path = reporter.load_baseline(baseline_name or dataset_name)
    # A dataset can declare itself a checker fixture (golden), in which case its
    # quality metrics are informational and the self-check owns the exit code.
    apply_gates = bool(manifest.get("gates_apply", True))
    gate = differ.compare_baseline(summary, baseline, apply_gates=apply_gates)
    mismatches = differ.check_expectations(cases, rows)

    payload = {
        "dataset": dataset_name,
        "holdout": holdout,
        "mode": mode,
        "checks_only": checks_only,
        "model": config.MODEL_UNDER_TEST if mode == "generate" else None,
        "manifest": manifest,
        "baseline_path": baseline_path,
        "summary": summary,
        "per_stratum": differ.per_stratum(rows),
        "gate": gate,
        "expectation_mismatches": mismatches,
        "rows": rows,
    }

    reporter.print_summary(payload)
    if write_report:
        json_path, md_path = reporter.write_reports(payload)
        print(f"\nReports written:\n  {json_path}\n  {md_path}")
    return payload


def main(argv=None):
    p = argparse.ArgumentParser(description="Evaluate the LLM describer fallback")
    p.add_argument("--dataset", required=True,
                   help="dataset version directory under tools/eval/dataset/ (v1, golden)")
    p.add_argument("--mode", choices=("generate", "score-logged"), default="generate")
    p.add_argument("--checks-only", action="store_true",
                   help="deterministic checks only; guarantees zero network calls")
    p.add_argument("--holdout", action="store_true", help="score the held-out split")
    p.add_argument("--baseline", default=None,
                   help="baseline name under tools/eval/baselines/ (defaults to the dataset)")
    p.add_argument("--set-baseline", default=None, metavar="NAME",
                   help="record this run's metrics as the named baseline and exit 0")
    p.add_argument("--include-reconstructed", action="store_true",
                   help="blend reconstructed-capsule cases into the headline metrics")
    p.add_argument("--no-report", action="store_true", help="don't write eval_results/ files")
    args = p.parse_args(argv)

    if args.checks_only and args.mode == "generate":
        # A silent downgrade here would quietly turn a CI step that promises "no
        # network" into one that makes 300 API calls.
        p.error("--checks-only cannot regenerate; pass --mode score-logged")

    try:
        payload = run(dataset_name=args.dataset, mode=args.mode,
                      checks_only=args.checks_only, holdout=args.holdout,
                      baseline_name=args.baseline,
                      write_report=not args.no_report,
                      native_only=not args.include_reconstructed)
    except dataset.DatasetError as e:
        print(f"eval failed: {e}", file=sys.stderr)
        return 2

    if args.set_baseline:
        path = reporter.write_baseline(args.set_baseline, payload["summary"],
                                       dataset_name=args.dataset, mode=args.mode,
                                       model=payload["model"])
        print(f"\nBaseline written: {path}")
        return 0

    if payload["expectation_mismatches"]:
        print("\nFAILED: the checkers no longer agree with the golden expectations.",
              file=sys.stderr)
        return 1
    if differ.gate_failed(payload["gate"]):
        print("\nFAILED: a gate breached.", file=sys.stderr)
        return 1
    print("\nPASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
