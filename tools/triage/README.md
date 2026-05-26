# Auto-triage

Automates the **investigation** step for SF/quopilot disagreements logged by the
passive scaffold (`quopilot/storage/disagreements.py`). Detection says *that*
they disagree; triage explains *why* and *what to do*.

## What it does, per untriaged disagreement

1. **Re-evaluate** quopilot on the logged record. If it now matches SF's logged
   verdict → auto-close as `resolved` (the fix already landed). Free — no LLM.
2. **Change-detection guard.** If a diverging rule uses PRIORVALUE/ISCHANGED and
   the logged record has no `_prior` (the scaffold redacts underscore metadata),
   the transition can't be reproduced → flag `needs_human` with that reason. (A
   single-state cause would have auto-closed in step 1, so a change-detection
   branch is the likely culprit.)
3. **Pattern match** against the catalogue of known bug classes (`patterns.py`):
   nullvalue_text, isnull_text, null_propagation, null_arithmetic,
   parser_escape, text_formatting, oracle_trimming. Presents *all* signatures
   present in the diverging rule as candidates (we can't pinpoint the branch SF
   fired — SF names only the rule).
4. **LLM (Claude Sonnet 4.6)** — only when nothing above matches. Proposes the
   diverging branch, root cause, and a fix to `quopilot/rules/formula.py`.

Each disagreement doc is **annotated in place** with the triage result (the
durable state, so re-runs skip it). A timestamped summary report is written to
`triage_results/` (append-only; never overwrites prior runs).

## Run

```bash
.venv/bin/python -m tools.triage.runner            # drain the untriaged backlog
.venv/bin/python -m tools.triage.runner --limit 50
.venv/bin/python -m tools.triage.runner --dry-run  # don't annotate the collection
.venv/bin/python -m tools.triage.runner --org <org_id>
```

## Guardrails

- **Diagnosis only.** Triage proposes root cause + fix; it never writes
  regression tests or applies changes. Graduation stays human-gated.
- **SF-free.** The logged record is a production record (not the test Quote), so
  triage works from the snapshot — re-evaluating quopilot and reasoning — and
  never re-saves to Salesforce.

## Known limitations

- **Branch localization is coarse.** SF reports the rule, not the branch, so for
  a false negative the pattern matcher lists every known-class signature in the
  rule rather than pinpointing the one that diverged. Candidates + caveats make
  this explicit for the human.
- **Change-detection cases can't be auto-resolved** — the redacted record has no
  `_prior`. They're flagged `needs_human` for re-verification via per-rule
  replay (which can reconstruct the before/after pair).

## Keeping it current

When a new bug class is diagnosed and fixed in `formula.py`, add its AST
signature to `patterns.py` so future occurrences triage deterministically (for
free) instead of falling through to the LLM.
