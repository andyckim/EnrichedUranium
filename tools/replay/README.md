# Per-rule replay

Convergence testing for **composed** validation rules — the gaps the conformance
sweep (`tools/sweep`) can't reach: function composition, multi-field conditions,
and change detection (PRIORVALUE/ISCHANGED).

## How it works

For each rule, generate a record that exercises a branch, **save it to
Salesforce** (the oracle), run the same record through quopilot in-process, and
diff the fired-rule sets. The save-based oracle is always ground truth — saving
a Quote evaluates every active rule at once and returns the fired set.

Three generators feed the same oracle:
- **heuristic** (`record_gen.py`) — solves tractable branch shapes
  deterministically (Phase 2).
- **hand-written** (`cases.py`) — Phase 1 validation cases.
- **LLM** (via the MCP server) — solves the hard residue the heuristic can't
  (Phase 3): nested functions, multi-field, REGEX, math.

Change-detection branches use a two-save dance: a clean baseline persists the
prior state, then the observed save trips ISCHANGED/PRIORVALUE.

## Test bed

Throwaway records in the testtest dev org (`QATEST-REPLAY-*`):
Account, Opportunity, and a Quote whose IDs live in `config.py`.
`CLEAN_BASELINE` is a field set that fires no rule (every run resets to it).
Note: CPQ auto-marks the sole quote on an Opp as primary, so the baseline
carries `Primary=True` — which is also the natural prior for the
Primary-uncheck change-detection case.

## Run

```bash
# Phase 1: hand-written validation cases
.venv/bin/python -m tools.replay.runner

# Phase 2: auto-generate + test a record per branch; lists the LLM residue
.venv/bin/python -m tools.replay.runner --generate

# Phase 3 primitives (also what the MCP server exposes):
.venv/bin/python -m tools.replay.check residue
.venv/bin/python -m tools.replay.check branch Comprehensive_Quote_Stress_Test 5
.venv/bin/python -m tools.replay.check record --after '{"SBQQ__BillingCity__c": null}'
.venv/bin/python -m tools.replay.check record \
    --after '{"SBQQ__Primary__c": false}'      # change detection (baseline prior = True)
```

## Phase 3: LLM-driven residue solving via MCP

The heuristic generator hands off branches it can't construct (nested funcs,
multi-field, REGEX) as "residue". An LLM session solves those: read a residue
branch, reason out a triggering record, verify against the real oracle.

The MCP server (`mcp_server.py`) exposes four tools:
- `list_residue()` — the work list (branches + descriptions + reasons).
- `get_branch(rule, index)` — one branch's description.
- `check_record(after, before?)` — run both oracles + diff. **SF side is a real
  save = ground truth.**
- `graduate_proposal(...)` — propose a regression test (human review, no write).

Register with Claude Code (already in `.mcp.json`):
```json
{ "mcpServers": { "quopilot-replay": {
    "command": ".venv/bin/python",
    "args": ["-m", "tools.replay.mcp_server"] } } }
```

Then in a session: "List the residue. For each branch, construct a record that
triggers it, check_record it, and report any disagreement."

### Guardrails

- The LLM never *is* the oracle. Every proposed record round-trips through a real
  SF save; the LLM's prediction is a hypothesis, confirmed only by `check_record`.
- Findings are human-gated: `graduate_proposal` returns a paste-ready test for
  review, never writing to `tests/`.

## Out of scope

- Rules on objects other than `SBQQ__Quote__c` (extend `config.OBJECT_TYPE`).
- ISNEW()-gated branches (replay always uses an existing record).
