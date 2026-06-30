---
name: formula-engine
description: Deep reference for the hand-written Salesforce formula engine in quopilot/rules/formula/ — tokenizer → parser → evaluator → describer → branch/LLM loop, plus the three-valued logic and the SF/CPQ semantic quirks (null handling, percent scaling, change detection, date math) the evaluator must mirror exactly. Use when adding or fixing a formula function, debugging why the evaluator disagrees with Salesforce, touching describe/fix output, the LLM fallback + L1/L2 cache, or the rule-fetch path.
---

# Formula engine (`quopilot/rules/formula/`)

A self-contained re-implementation of Salesforce's validation-rule formula language: lex → parse → evaluate → describe, with an LLM rewrite fallback for explanations the deterministic describer can't phrase well. No dependency on any Salesforce library. The whole product depends on this engine matching SF's evaluation **exactly** — almost every bug is a place where a quirk below diverges from SF, and `tools/sweep` + `tools/replay` exist to hunt those divergences.

This package was split from a single `formula.py`; `__init__.py` re-exports the flat public API verbatim (using `name as name` so ruff treats them as explicit re-exports), so `from quopilot.rules.formula import evaluate, parse_formula, …` still works. **New public symbols must be added to `__init__.py` in that alias form** or callers can't import them and ruff flags the re-import as unused.

## Submodule map (data flows top to bottom)

| Module | Role | Key exports |
|---|---|---|
| `tokenizer.py` | Lexer. String → `Token` list. | `tokenize`, `Token`, `_unescape_string` |
| `ast.py` | Node classes + AST walkers. | `Literal`, `FieldRef`, `GlobalRef`, `FuncCall`, `BinOp`, `UnaryOp`; `extract_fields`, `extract_global_refs`, `extract_prior_value_fields`, `flatten_and`, `flatten_or` |
| `parser.py` | Precedence-climbing parser. Tokens → AST. | `Parser`, `parse_formula` |
| `evaluator.py` | Evaluate AST against a record dict. **Where SF quirks live.** | `evaluate`, `_to_num`, `_try_to_num`, `_try_to_date`, `_values_equivalent`, `_TEXT_TYPES` |
| `describer.py` | AST → plain English + one-line fix suggestion. | `describe_formula`, `describe_rule`, `_fix_for_condition`, `_humanize_field` |
| `llm.py` | Per-branch fire-detect/describe/fix loop + Haiku fallback + L1/L2 cache. | `describe_triggered_branches`, `_llm_explain_branch`, `_is_adequate`, `_llm_cache` |
| `branches.py` | Top-level "evaluate every rule, shape for renderer". | `get_validation_error_details`, `get_at_risk_details`, `explain_validation_errors` |
| `github.py` | Fetch rule definitions (Tooling API / GitHub XML). Sync-path only. | `fetch_validation_rules_tooling`, `fetch_validation_rules`, `parse_github_url` |

`branches.py` / `get_validation_error_details` is the boundary the **request pipeline** (`quopilot/rules/SKILL.md`) calls into. This skill covers everything *below* that call.

## Pipeline within the engine

```
formula string
  └─ tokenize()              → [Token]            (tokenizer.py)
  └─ parse_formula()         → AST                (parser.py: Parser.parse → or_expr → … → primary)
  └─ evaluate(node, record)  → value | None       (evaluator.py, 3VL)
  └─ describe_formula(node)  → "plain english"    (describer.py)
  └─ _fix_for_condition(node)→ "Do X"             (describer.py)
```

`describe_triggered_branches` (llm.py) orchestrates the per-rule loop: `flatten_or(ast)` → for each branch `evaluate` to see if it fired → `describe_formula` + per-condition `_fix_for_condition` → if `_is_adequate` is False, rewrite via Haiku.

### CLI

`python -m quopilot.rules.formula <record_json_file> <github_repo_url>` runs the whole thing against a sample record (`examples/record.json`). Handy for eyeballing describe output.

## Tokenizer

- Two-char operators (`&&`, `||`, `<=`, `>=`, `!=`, `<>`, `==`) are matched before single-char ones.
- Strings: both `"` and `'`. `_unescape_string` resolves `\"`, `\'`, `\\` — **without it, escaped quotes survive into the literal value** and CONTAINS/comparisons silently diverge from SF. Unknown escapes (`\n` etc., which SF formulas don't use) are left as-is.
- Identifiers: `TRUE`/`FALSE` → `BOOL`, `NULL` → `NULL`, else `IDENT`. Case-insensitive for keywords; function names are uppercased at parse time.
- **`$`-references** (`$Setup.Bypass__c.X`, `$User.ProfileId`) lex to a single `GLOBAL_REF` token carrying the **tuple of path segments**. They resolve against `record['_globals']` at eval time — **never** against the record dict, never SOQL'd as a record field. This separation is load-bearing (see GlobalRef below).

## Parser

Precedence-climbing, lowest → highest: `||` → `&&` → `=`/`==`/`!=`/`<>` → `< > <= >=` → `+ - &` → `* /` → `^` → unary `! -` → primary. `^` is right-associative (`pow_expr` recurses right); the rest are left-associative. `<>`→`!=` and `==`→`=` are normalized at parse time so the evaluator only sees `=`/`!=`. Function names are uppercased here, so the evaluator/describer can switch on canonical names.

## AST walkers (drive hydration planning)

Computed once at **sync time** and cached on each rule (see `validation.sync_validation_rules`):
- `extract_fields` — every `FieldRef` API name. **Excludes `GlobalRef`** deliberately: globals don't live on the record and must not enter the prior/formula field indexes, or hydration would try to SOQL-fetch them as record fields.
- `extract_global_refs` — every `GlobalRef` path tuple; drives `globals_hydrator`'s index.
- `extract_prior_value_fields` — fields inside `PRIORVALUE`/`ISCHANGED`; drives `_prior` hydration.
- `flatten_or` / `flatten_and` — split OR-branches / AND-conditions. `flatten_or` also unwraps `OR(...)` FuncCalls; `flatten_and` also unwraps `AND(...)` **and** `IF(cond, TRUE, FALSE)` (treated as its condition).

## Evaluator — this is where SF compatibility lives

`evaluate(node, record, is_new=True)` returns the Python value, **or `None` for SF "blank"**. Everything else flows from two ideas: three-valued logic, and tolerating DOM-scraped value shapes.

### Three-valued (Kleene) logic

NOT/AND/OR are 3VL so propagated nulls (especially unresolved `$`-references) behave like SF:
- `_3vl_not(None) = None`
- `_3vl_and`: **False dominates** (`F & null = F`); otherwise null contagion (`null & T = null`).
- `_3vl_or`: **True dominates** (`T | null = T`); otherwise null contagion (`null | F = null`).
- `_3vl_all` / `_3vl_any` are the variadic `AND()` / `OR()` forms.

Why it matters: bypass-wrapped rules like `AND($Setup.Bypass__c.X = false, <violation>)` must end up `None`/non-firing when the global can't be resolved, not crash or false-fire.

### Value coercion helpers (the DOM-shape tolerance)

The browser extension scrapes **rendered** values (`"$1,234.56"`, `"55.00%"`, `"(123)"`, `"5/20/2026"`), while REST/persisted state is raw typed. The helpers reconcile them:
- `_try_to_num` — parse to number or **`None` if unparseable**. Strips currency prefixes (`$ € £ ¥ ₹ ₩ A$ …`), `%` suffix, thousands commas, accounting parens `(123)`→`-123`. Bool → 1/0.
- `_to_num` — `_try_to_num` but **0 on failure**. Use only where a blank should compute as zero.
- **The None-vs-0 distinction is load-bearing.** Comparison/arithmetic uses `_try_to_num` so a genuine blank propagates (SF `BlankAsBlank`: blank operand → comparison False, arithmetic → null), while a real `"$0.00"` still computes. `_to_num`'s coerce-to-0 would make blank and zero indistinguishable and mis-fire change detection.
- `_try_to_date` — native date/datetime, ISO (`2026-01-15T10:30:00Z`), and US display (`5/20/2026`). Numbers never parse as dates and vice versa, so comparison operators try numeric first, then date, without collision.
- `_values_equivalent` — tolerant `==` for `ISCHANGED`: collapses null/`""` to one "blank" state and compares numerically when both parse, so `"$0.00"` vs `0.0` isn't a spurious change.

### Operator notes

- `=` treats `None == "" → True` (and vice versa) for text. `!=` is plain `!=`.
- `<` `>` `<=` `>=` `+ - * / ^`: numeric via `_try_to_num`; if either is `None`, comparisons fall back to a **date** path (only `< > <= >=`), else comparison→`False`, arithmetic→`None`. `/` by zero → `0`. `&` is string concat (`None`→`""`).
- `FieldRef` read applies **percent scaling**: a field whose `_field_types[name] == 'percent'` is divided by 100 at the single read point (a 55% field is `0.55` in formula context). Verified empirically (`TAN(RenewalUpliftRate)` fires at 110 → 1.1, not at 1.1).
- `GlobalRef` → `_resolve_global(record['_globals'], path)`, walking the nested dict; any missing segment → `None` (the "no $Setup record exists" semantics) which must propagate through 3VL.

### The null-semantics quirks (each has a regression test)

These four are **interdependent** — changing one in isolation tends to break another:
1. `NULLVALUE` vs `BLANKVALUE`: NULLVALUE substitutes only on strict `None`; BLANKVALUE on `None` **or** `""`.
2. `NULLVALUE` is a **no-op on TEXT-typed fields** (SF: "text fields are never null; use BLANKVALUE"). Detected when the arg is a `FieldRef` and `record['_field_types'][api] ∈ _TEXT_TYPES`; returns the value as-is (empty text reads `""`).
3. `ISNULL` on a TEXT field is **always False** (use `ISBLANK` for text). Conflating ISNULL/ISBLANK made blank text report as null and disagreed with SF.
4. `RPAD`/`LPAD`/`REVERSE` **propagate `None`** (empty text → blank-out), so `REVERSE(LPAD(RPAD(text, 20, "."), 30, "*")) == ""` isn't silently truthy when text is null.

**Do NOT blanket-coerce text-typed `None` to `""` at ingress.** It looks like a simplification but breaks #4's null-propagation chain. Type-awareness lives narrowly in the NULLVALUE/ISNULL handlers via `_field_types`, not at the record boundary.

`_TEXT_TYPES` is defined here in `evaluator.py` and **duplicated** (not imported) in `validation.py` to avoid a cyclic import — keep the two definitions in sync. It's the single source of truth for "which Describe `type` values SF treats as text."

### Change detection

- `ISCHANGED(field)`: returns `False` unless the arg is a `FieldRef` **and** `record` has `_prior`. Then `not _values_equivalent(_prior[name], record[name])`. So a cold-cache request with no `_prior` makes every ISCHANGED silently `False` — this is the cold-cache trap documented in the request-pipeline skill.
- `PRIORVALUE(field)`: `_prior[name]`, falling back to the current value when no prior was hydrated.

### Adding / changing a function

The big `if/elif` on `node.name` in `evaluate` is the function table; `raise ValueError(f"Unknown function: {n}")` is the catch-all (sweep reports these as a **gap**, not a disagreement). When you add one:
1. Implement it in `evaluator.py` matching SF's blank/null behavior (look at `MAX`/`MIN`/`ADDMONTHS` for the blank-propagation and edge-case patterns — e.g. `ADDMONTHS` promotes last-day-of-month and clips non-existent days; `WEEKDAY` is SF Sun=1..Sat=7).
2. Add a `describe_formula` arm and (if it can appear as a triggering condition) a `_fix_for_condition` arm in `describer.py`.
3. If it should force an LLM rewrite, add it to `_INADEQUATE_FUNCS` / `_LEAKED_TERMS` in `llm.py`.
4. Add a regression test in `tests/test_formula.py`; ideally also a `_spec` in `tools/sweep/matrix.py` so the conformance sweep covers it against real SF.

## Describer + fix generation

`describe_formula` walks the AST into prose; `describe_rule` wraps it as "This rule triggers when …". `_fix_for_condition` produces the one-line "do X" suggestion per triggered condition, with **field-type-aware phrasing**: boolean `= TRUE` → "Uncheck X (currently checked)", comparison ops invert to an actionable direction ("Decrease X to Y or less"), ISBLANK → "Fill in X", NOT(ISBLANK) → "Clear X", CASE/REGEX get special handling. `_humanize_field` turns `Foo_Bar__c` → "Foo Bar" when no label map is supplied. `_regex_to_plain_english` converts common patterns/charsets and a few full-pattern shorthands (email, phone, ZIP) into English; unknown patterns degrade to "the pattern …".

These are heuristics tuned to the rule shapes seen in the wild — when output reads awkwardly for a new shape, prefer extending the describer over reaching for the LLM, since deterministic output is cacheable and stable.

## LLM fallback (llm.py)

`describe_triggered_branches` is the real per-rule entry the renderer consumes. Per fired branch it returns:

```
{ index, description, fixes: [...], fields: [{api_name, fix}], source: 'deterministic'|'llm' }
```

- **`index`** is the 1-based position in `flatten_or(ast)` — the **stable identity** admins aggregate on ("branch X of rule Y"). `description` is a display snapshot, **never** an identifier (LLM output is nondeterministic). Editing a rule's formula and reordering branches legitimately changes the index.
- **`fields`** pairs each fix with the field whose value should change; the renderer keys clickable-fix behavior off `field.suggestion === fixes[j]` exact-match, so this pairing must be the single source of truth (one AST walk, one `_fix_for_condition` per condition).
- **`source`** gates the thumbs-feedback UI — only `'llm'` branches get feedback, because deterministic output isn't subject to model drift.

`_is_adequate` rejects deterministic output (→ trigger LLM) when the branch uses an `_INADEQUATE_FUNCS` member, AST depth > 2, the description leaks a `_LEAKED_TERMS` token (`PRIORVALUE`, `__c`, …), or there are multiple conditions but no fix. `_llm_explain_branch` then calls **Claude Haiku 4.5** via `client.messages.parse` with a Pydantic `_ExplainResult` (typed `description` / `fix` / `target_field`). The LLM's `target_field` is **validated against the branch's real fields** and dropped if hallucinated (fallback: first referenced field) — never trust raw LLM output for control flow.

Cache layering:
- **L1** — `_llm_cache` dict, in-process, FIFO-capped at `_LLM_CACHE_MAX` (512). Keyed by SHA-256 of `description + field_values`.
- **L2** — `cache.load_llm_explanation` / `store_llm_explanation`, namespaced per `org_id`, survives restarts, shared across workers. Memory backend has no L2 (L1 suffices).
- L1 → L2 → Haiku. Both write on success; both are best-effort on the L2 side (a Redis/Mongo blip just costs one extra Haiku call). Both are evicted/overridden when `/api/feedback` promotes an explanation to deterministic.

Requires `ANTHROPIC_API_KEY`; absent it, `_llm_explain_branch` returns `None` and the deterministic (possibly weak) description stands.

## Rule fetch (github.py) — sync path only

- `fetch_validation_rules_tooling` is the default. **Two-step**: a list query (`SELECT Id, ValidationName, ErrorMessage FROM ValidationRule WHERE EntityDefinition.QualifiedApiName = '<obj>' AND Active = true`) then a per-rule detail GET, because the `Metadata.errorConditionFormula` field can't be bulk-queried. It logs and counts detail-fetch failures vs missing-formula skips, and escalates to ERROR if it listed rules but produced zero cacheable ones.
- `fetch_validation_rules` (GitHub XML) is the `VALIDATION_RULE_SOURCE=github` alternative: walks `objects/<obj>/validationRules/*.validationRule-meta.xml`, keeps only `active=true` rules. Returns `{name, formula, error_message}` — the same shape, so the rest of the engine is source-agnostic.

## Testing this engine

- **Unit:** `tests/test_formula.py` (run `.venv/bin/python -m unittest tests.test_formula -v`). The null-semantics quirks live under `NullSemanticsTests` / `TypeAwareNullValueTests`.
- **Conformance vs real SF:** `tools/sweep` compares the evaluator against SF formula fields (no save needed). Verdicts: agree / disagree (candidate bug, auto-appended as a failing test) / gap (function unimplemented) / sf_error. Cannot cover PRIORVALUE/ISCHANGED/ISNEW (formula fields have no prior context) or Apex.
- **Composed rules vs real saves:** `tools/replay` saves a record to a throwaway Quote and diffs the fired-rule set; reaches function composition, multi-field, and change-detection branches the sweep can't. See the project `CLAUDE.md` → *End-to-end & conformance testing*.

When a sweep/replay run surfaces a disagreement, the fix is almost always a narrow change in `evaluator.py` (a `_to_num`/`_try_to_num`/`_values_equivalent` edge case, or a per-function blank-handling arm) plus a regression test — not a change in the rule-specific calling code.

## Gotchas

- **`GlobalRef` is not a record field.** Don't add it to `extract_fields`, don't hydrate it from the record, don't SOQL it. It resolves only from `record['_globals']`.
- **`None` means SF-blank, not "error."** Returning `0`/`""` where SF returns blank silently breaks 3VL and `BlankAsBlank` propagation downstream.
- **Branch `index` is the contract, `description` is not.** Anything that persists or aggregates a branch must key on the integer index.
- **`_TEXT_TYPES` is duplicated in `validation.py`** to dodge a cyclic import — update both.
- **The four null-semantics fixes are interdependent.** Re-read the evaluator module docstring before touching NULLVALUE / ISNULL / RPAD-LPAD-REVERSE.
- **`__init__.py` re-exports gate the public API.** A new symbol that isn't re-exported there (in `x as x` form) is effectively private and ruff-unfriendly.
