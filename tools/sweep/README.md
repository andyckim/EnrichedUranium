# Formula conformance sweep

Exhaustively compares quopilot's formula evaluator (`quopilot/rules/formula.py`)
against Salesforce's own evaluation, to find cases where the two disagree —
i.e. where quopilot would mis-predict a validation rule.

## How it works

1. A throwaway `QATest__c` object carries input fields (one per type) and one
   **formula field per function under test**. SF evaluates those formula fields
   for us — that's the ground truth oracle, no save / validation-rule install
   needed.
2. The sweep mutates an input field on a persistent test record, reads every
   dependent formula field in one SOQL query (SF's answer), and evaluates the
   same formula in-process via quopilot (our answer).
3. Disagreements are reported and (optionally) auto-appended as failing-first
   regression tests in `tests/test_formula.py`.

`formulaTreatBlanksAs` is set to `BlankAsBlank` on every formula field so the
oracle matches validation-rule blank semantics (blanks stay null, not zeroed).

## One-time setup

```bash
cd EnrichedUranium

# 1. Generate the test-bed metadata from the matrix
.venv/bin/python -m tools.sweep.generate_testbed

# 2. Deploy it to your dev org
sf project deploy start --target-org devhub --source-dir tools/sweep/testbed

# 3. Create the persistent test record
sf data create record --target-org devhub --sobject QATest__c \
  --values "Name='QATEST-SWEEP-RECORD'"
```

## Run

```bash
# Quopilot-only smoke test (no SF, validates the harness)
.venv/bin/python -m tools.sweep.runner --dry-run

# Full sweep against SF
.venv/bin/python -m tools.sweep.runner --org devhub

# Full sweep, but don't touch tests/test_formula.py
.venv/bin/python -m tools.sweep.runner --org devhub --no-regressions
```

Output lands in `sweep_results/<timestamp>.json` and `.md` (gitignored). The
runner exits non-zero when real disagreements are found, so it can gate CI.

## Verdicts

- **agree** — quopilot matches SF. Good.
- **disagree** — both evaluated, values differ. **Candidate bug.** Gets a
  regression test.
- **gap** — quopilot couldn't evaluate (function not implemented, e.g. date
  functions). Reported, not turned into a test.
- **sf_error** — the formula field didn't compile / SF errored. Usually means
  the test formula itself is malformed; fix the spec in `matrix.py`.

## Adding coverage

Edit `matrix.py` → add a `_spec(...)` entry → re-run `generate_testbed` →
redeploy. The formula field is derived from the spec, so the test bed and the
sweep stay in sync.

## Out of scope

- **PRIORVALUE / ISCHANGED / ISNEW** — formula fields have no prior-value
  context, so these can't be shadowed. They need save-based testing (a separate
  oracle, future Phase 6).
- **Apex** — a different language; quopilot doesn't evaluate it.
