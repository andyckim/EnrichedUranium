# Golden set — the hermetic checker fixture

40 hand-built, synthetic, PII-free cases. Committed, unlike every other dataset version.

## What it is for

This set does **not** measure the model. It measures **the checkers**.

Every case carries an `expect` block pinning what `tools/eval`'s four checks must conclude about it.
The runner's exit code comes from those expectations, not from the quality metrics — the fixture deliberately contains bad explanations, so its `fix_verified_rate` is a meaningless model gate.
Its manifest sets `gates_apply: false` and the gate table renders as informational.

```bash
.venv/bin/python -m tools.eval.runner --dataset golden --checks-only --mode score-logged
```

Sub-second, no network, no credentials. It runs in CI after `mypy`.

## Coverage

| Cases | What they pin |
| --- | --- |
| `g01`–`g14` | One per `_fix_for_condition` sentence shape, each with a known-good fix that verifies. `expect.deterministic_fix_op` additionally asserts that Tier A still parses **that function's own output** back into the right edit. |
| `g15`–`g19` | The engine quirks that only the `eval_capsule` makes replayable: percent scaling, `ISCHANGED` with a prior, `PRIORVALUE`, `ISNEW`, `NULLVALUE`. |
| `g20`–`g25` | The non-verified verdicts, each in its own bucket: `fix_partial`, `fix_ineffective`, `fix_unparseable` (vague, and grammar-shaped but out-of-branch), collateral damage. |
| `g26`–`g29` | Groundedness: an invented label, an invented label inside the fix, a raw API name (jargon but grounded), an invented API name (both). |
| `g30`–`g33` | Lint: formula vocabulary, a Salesforce record Id, an email address, a phone number. |
| `g34`–`g37` | Shape: too long, markdown + newline, non-imperative fix, missing why. |
| `g38`–`g40` | `llm_status != 'ok'` (the determinism-failed-**and**-fallback-failed stratum) plus one fully clean control. `g38`/`g39` pin `grounded_pass` / `jargon_pass` / `pii_pass` as `null`: with no text produced there is nothing to judge, so those rows must stay out of the three pass-rate denominators rather than land in them as free passes. |

## The coupling that makes this a real gate

`expect.deterministic_fix_op` runs `_fix_for_condition` on the case's own branch and asserts Tier A parses the resulting sentence into the named op.
That is what turns a change to `describer.py` into a change that has to explain itself:

- Break `_fix_for_condition`'s `Uncheck` branch → `g05` reports `deterministic_fix_op: expected 'uncheck', got None` → exit 1.
- Break the lint's `__c` rule → `g28` and `g29` report `jargon_pass: expected False, got True` → exit 1.

Both were verified by hand before this set was committed.

## Two deliberate "wrong" expectations

`g25-isnumber-backwards` pins `fix_ineffective`, and that is correct.
`_fix_for_condition` answers a firing `ISNUMBER(X)` condition with *"Ensure X contains only a number"* — which is the fix for the opposite problem.
The eval is supposed to surface that, so the expectation records the real behaviour rather than the intended one. Fixing the describer should flip this expectation, and that is the point.

`g23-unparseable-regex` pins `deterministic_fix_op: null`.
The `REGEX` shape (`"{field} must be {plain}"`) has no Tier A rule because there is no general way to synthesize a value satisfying an arbitrary regex. That is a known Tier A gap, recorded rather than hidden.

## Editing

`cases.jsonl` is the artifact of record — one JSON object per line, hand-editable.
Adding a case means adding a line with an `expect` block; the runner will tell you immediately if the expectation does not hold.
`assert_clean` rejects anything carrying `org_id` / `salesforce_user_id` / `record_id` or an underscore-prefixed record key, so a real production case can never be pasted in here by accident.
