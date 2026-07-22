# LLM explanation eval

Scores the output of the LLM describer fallback (`quopilot/rules/formula/llm.py:_llm_explain_branch`)
against quopilot's own rule engine.

The whole design rests on one observation: the most important question about an
explanation — **"if the rep does what the fix says, does the rule stop firing?"** —
is a programmatic assertion, not a judgment call.
We can apply the proposed field change to the record and re-evaluate.
The same is true for "did it invent a field?", "did it leak `__c`?" and "is it shaped like a why plus a fix?".

So the deterministic layer carries roughly 90% of the signal at zero marginal cost, and it is what is built here.

## What exists, and what does not

| Unit | Status |
| --- | --- |
| Replay capsule on `llm_fallback_events` + dataset extractor | built |
| Oracle-backed checks + offline harness + baselines | built |
| Hermetic golden set + CI gate | built |
| LLM judge (clarity/understandability, pairwise, human-validated) | **not built** |
| Online scoring + `/admin/dashboard` panel | **not built** |

There is deliberately no `judge/` directory.
The judge is a separate unit gated on a measured judge-vs-human agreement threshold, and nothing here depends on it.

## The four checks

| | Question | Severity |
| --- | --- | --- |
| **C1** `checks/fix_verify.py` | Does the suggested fix make the branch stop firing? | blocking |
| **C2** `checks/grounded.py` | Does the text only name fields and values that are actually in this branch? | blocking (invented field) |
| **C3** `checks/lint.py` | Did it leak `__c`, `PRIORVALUE`, formula syntax, a record Id, or PII? | high / blocking (PII) |
| **C4** `checks/shape.py` | Is it a why plus an actionable fix, within the renderer's bounds? | high |

All four run in-process. No Salesforce, no Mongo, no Anthropic.

### C1 in more detail

Three tiers, in order:

- **Tier A — deterministic grammar.** `describer._fix_for_condition` emits a closed set of sentence shapes, and the LLM prompt feeds that deterministic text in as `Technical description:`, so LLM fixes frequently echo them.
Anchored regexes cover the whole grammar; `{field}` is resolved through the label map, restricted to the branch's own fields.
- **Tier B — structured extraction.** Not built. It needs an Anthropic call, which would break the "`--checks-only` makes zero network calls" property that lets the golden subset gate CI.
The seam is `parse_fix`: a Tier B extractor slots in behind it and returns the same `FixEdit` with `confidence='extracted'`.
- **Tier C — unparseable.** Its **own verdict bucket** (`fix_unparseable`), never a silent pass and never a fail of D1 — the same discipline `tools/sweep` applies to `GAP` / `SF_ERROR`, which is what stops a harness from manufacturing false bugs.
`fix_unparseable_rate` is a tracked, gated metric on its own.

**Honesty about what a pass proves.** The engine that decided the rule fired is the same engine that decides the fix resolves it.
That is self-consistency, not Salesforce ground truth.
A *failed* verification is unambiguously bad; a passed one is "consistent with our model of Salesforce".
The mitigation is to periodically route a sample of `fix_verified` cases through `tools/replay`, which saves the mutated record to a real dev org and uses the actual save as the oracle.
That is a manual, low-frequency cross-check, deliberately not part of this gate.

## Run

```bash
# Hermetic: deterministic checks over the committed golden set, no network.
# This is the CI step (CI adds --no-report so it leaves no artifacts).
.venv/bin/python -m tools.eval.runner --dataset golden --checks-only --mode score-logged

# Build a dataset version from the production log (needs Mongo).
.venv/bin/python -m tools.eval.extract --days 30 --out v1

# Score what production already logged — free, no tokens spent.
.venv/bin/python -m tools.eval.runner --dataset v1 --mode score-logged

# Re-run the model under test, then score. This is the prompt/model gate.
.venv/bin/python -m tools.eval.runner --dataset v1

.venv/bin/python -m tools.eval.runner --dataset v1 --holdout
.venv/bin/python -m tools.eval.runner --dataset v1 --set-baseline v1
```

### Two run modes, and the distinction matters

- `--mode generate` (default) calls `_llm_explain_branch` itself for each case, so it measures the **current code** — that is what makes it a regression gate rather than a history report.
It is also the only mode that observes `target_field` at all, so score-logged reports `target_field_check: n/a` rather than pretending.
It sees the value **after** production has already nulled an out-of-branch choice, so it can report `missing` but never `invented`: a hallucinated target and an absent one are indistinguishable from outside `_llm_explain_branch`.
Telling them apart is a **follow-up** that needs production to expose a `target_field_coerced` flag on its result; until then the harness deliberately does not claim to measure target-field hallucination.
- `--mode score-logged` scores `logged_llm` straight from the case. Costs nothing and retro-scores a dataset.

`--checks-only` is a hard promise of zero network calls, so it forces score-logged; asking for `--mode generate` alongside it is an error rather than a silent downgrade.

**Generate mode runs under a fresh, private explanation cache**, and it has to.
The L2 key is `sha256(deterministic_description + field_values)` - it carries neither the prompt nor the model, so the same case before and after a prompt edit is one indistinguishable key.
Each generate run therefore opens a unique `__qp_eval__<uuid>` org namespace (truthy, because `cache._ns` raises on a falsy org since the `_global` namespace was retired) and clears the in-process L1 `_llm_cache` once.
Without both, a run would replay the previous run's answers, spend no tokens, report no change, and bake stale numbers into a `--set-baseline`.
The per-run namespaces are TTL-bounded, so they expire on their own.
`--mode score-logged` and `--checks-only` make no model calls and are untouched by this.

**Model choice is not a knob.** `config.MODEL_UNDER_TEST` is a report *label* for the model `_llm_explain_branch` hardcodes; there is deliberately no `--model` override, because one would emit a report (and a `--set-baseline` record) naming a model the run never called.
Real model experimentation is a **follow-up** requiring `_llm_explain_branch` to accept a model parameter, and is not supported today.

## Dataset

`dataset/v{N}/` is immutable: `cases.jsonl` (80%) + `holdout.jsonl` (20%) + `manifest.json`.
Prompt and model iteration reads only `cases.jsonl`; a widening gap between the two is the leakage alarm.
The split is a seeded shuffle so re-extraction can't drift a case across it.

Each case stores the rule's **formula**, so the dataset keeps working after the org edits the rule.

**Privacy.** Values arrive already branch-scoped (the writer only ever collects fields the branch references — off-branch fields are absent, not merely masked), extraction re-applies `privacy.mask_record` with the branch allowlist, and `org_id` / `salesforce_user_id` / `record_id` are dropped.
`dataset.assert_clean` enforces that on **both** write and read.
Extracted versions are gitignored like `sweep_results/`; only the synthetic `golden/` set and aggregate reports are committed.

**The replay capsule.** `llm_fallback_events` rows carry `eval_capsule` (`_prior`, `_field_types`, `is_new`, branch-scoped and masked exactly like `field_values`).
Without it a `PRIORVALUE` / `ISCHANGED` row cannot be replayed at all — and those are among the most common reasons the describer is rejected, so the largest stratum would also be the least replayable.
Rows logged before the capsule shipped get a narrow derived prior and are tagged `capsule: "reconstructed"`; their verdicts are reported in a separate column and **never blended into the headline number**, because their priors are a guess.

A case that does not reproduce its own fire is a **dataset defect**, not a model failure: it is dropped at extraction and reported as `fix_error` if one slips through.

## Reports and the gate

Timestamped `eval_results/{stamp}.json` + `.md` (gitignored).
The Markdown leads with the gate table, then a "Failures to fix" work queue.

`baselines/v{N}.json` is committed and every run diffs against it.
A metric fails when it breaches its **absolute** gate, or when it drifts past its **tolerance** from the baseline even though the absolute gate still holds.
`--set-baseline` updates it, deliberately and reviewably.
The runner exits non-zero on a gate breach or a checker self-check mismatch — same convention as `tools/sweep/runner.py`.

## The golden set and the CI gate

`dataset/golden/` is ~40 hand-built, PII-free cases with both known-good and deliberately bad `logged_llm` outputs, and each one **pins what the checkers must conclude** (`expect`).
That is what the CI step asserts: not that the model is good, but that **the checkers still work**.
Its quality metrics are informational (`gates_apply: false` in its manifest) — a fixture full of deliberately bad explanations makes a meaningless model gate.

See `dataset/golden/README.md`.

## When to run the full dataset

Before merging any change to: the prompt in `_llm_explain_branch`, the model id, `_adequacy_reason`, `_INADEQUATE_FUNCS`, `describer.py`, or `_fix_for_condition`.

## Layout

```
tools/eval/
  config.py     pinned model + gate thresholds + paths
  extract.py    llm_fallback_events -> dataset/vN/   (the only piece needing Mongo)
  dataset.py    Case schema, immutable versions, holdout split, privacy assertion
  engine.py     rebuild record + branch AST from a case (READ-ONLY on the AST)
  checks/       C1-C4
  differ.py     per-case rollup, run metrics, baseline comparison, self-check
  reporter.py   JSON + Markdown into eval_results/
  runner.py     CLI
  baselines/    committed per-dataset metric baselines
  dataset/golden/  committed hermetic checker fixture
```
