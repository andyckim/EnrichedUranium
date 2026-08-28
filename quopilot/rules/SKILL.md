---
name: validation-pipeline
description: Deep reference for the validation-rule request pipeline in quopilot/rules/validation.py — how a scraped Salesforce validation-error payload (or proactive health check) becomes a per-error explanation with fixes. Use when editing validation.py, the /api/explain or /api/quote-health endpoints, the eval/prior/health-prediction caches, record hydration, the false-negative/false-positive disagreement logging, or when debugging why a rule did or didn't fire.
---

# Validation request pipeline (`quopilot/rules/validation.py`)

This is the heart of the backend: it turns a content-script payload (the fields a rep can see on a Salesforce page, plus the error toast text SF threw) into a structured, fix-annotated explanation — **without any Salesforce round-trip on the hot path** except the targeted hydration fetches noted below.

Two public entry points, both in `validation.py`, both called from `server/explain.py`:

| Function | Endpoint | Question it answers |
|---|---|---|
| `process_payload` | `POST /api/explain` | "SF just threw this error toast — which rule, why, how do I fix it?" |
| `process_health_payload` | `POST /api/quote-health` | "If I saved right now, what would fail? What's one edit away?" |

A third function, `report_save_completed`, is called from `POST /api/save-completed` and closes the false-positive feedback loop (see *Disagreement machinery*).

## Two-phase design: sync vs. request-time

Same pattern as `product.py` / `pricing.py`. **Sync** (`sync_validation_rules`, `sync_field_metadata`) hits Salesforce and writes the cache; **request-time** (`process_payload`, `process_health_payload`) reads cache only. Don't add SF round-trips to the request path without an explicit reason — the design assumes O(0) SF calls per `/api/explain`. The deliberate exceptions are the persisted-state hydration (`_attach_persisted_state`), `$`-globals hydration (`attach_globals`), and the cascade module — all three fetch state that genuinely can't be derived from the page payload.

### What sync populates (the cache facets this pipeline reads)

`sync_validation_rules(object_type, org_id)`:
- Fetches rules from the Tooling API (default) or a GitHub SFDX repo (`VALIDATION_RULE_SOURCE=github`).
- For **each** rule, parses the formula AST once at sync time and attaches three index lists to the rule dict:
  - `prior_fields` = `extract_prior_value_fields(ast)` — fields inside PRIORVALUE/ISCHANGED.
  - `formula_fields` = `extract_fields(ast)` — every field the formula references.
  - `global_refs` = `extract_global_refs(ast)` — **every** `$`-reference as a dotted path (`"Setup.Bypass__c.X"`, `"Profile.Name"`, `"Permission.Foo"`), JSON-clean. Unsupported families are included on purpose: this list is what `_partition_unevaluatable_rules` reads to drop the rule from evaluation (see *Partial coverage* below), not just what hydration fetches.
  - A parse failure degrades gracefully: all three become `[]` (the rule still caches).
- `cache.store_validation_rules` derives the per-object `prior_field_index`, `formula_field_index`, and `rule_message_index` from those.

`sync_field_metadata(object_type, org_id)`: one Describe call → two maps, stored together:
- `field_metadata`: label → API name.
- `field_types`: API name → Describe `type` (drives type-aware NULLVALUE).

`_get_cached_rules` / `_get_cached_label_map` lazily sync on a cache miss, so a cold object type self-heals on first request. They now return `(data, outcome)` (`SYNC_HIT`/`SYNC_OK`/`SYNC_FAILED`) so the caller can tell a genuine empty from a could-not-sync — see the fail-loud contract below.

## Request flow (process_payload)

```
process_payload(payload, org_id, salesforce_user_id)
  ├─ _load_eval_context(...)             → (ctx, rules, degraded_result)
  │     ├─ _get_cached_rules             (rules FIRST — the lazy sync populates the field indexes)
  │     ├─ _prepare_evaluation_context(payload, org_id)  → EvalContext
  │     │     ├─ _get_cached_label_map         (label→API, lazy-syncs on miss)
  │     │     ├─ cache.load_field_types        (API→type; stashed on record['_field_types'])
  │     │     ├─ payload_to_record             (label-keyed record + Id + attributes)
  │     │     ├─ mirror label keys → API-name keys
  │     │     ├─ _attach_persisted_state       (record['_prior'] + off-layout hydration)  [SF GET]
  │     │     └─ attach_globals                ($User/$Setup/$Profile → record['_globals'])  [SF GET]
  │     │                                      (returns {unsupported, failed_families} → ctx.globals_status)
  │     ├─ _degraded_reason              (fail-loud gate: short-circuits to a degraded marker)
  │     └─ _partition_unevaluatable_rules  (drops rules with unresolvable $-globals → ctx.unevaluatable_rules)
  ├─ _load_or_evaluate_errors(ctx, evaluatable_rules, error_messages, org_id)  → (errors, rules)
  │     ├─ eval-cache lookup (_get_cached_eval)
  │     ├─ message-index lookup (cache.load_rules_by_messages, re-partitioned) → else the evaluatable set
  │     ├─ get_validation_error_details  (THE evaluation — formula/branches.py)
  │     ├─ fill field['label'] from api_to_label
  │     └─ cache non-empty result (_set_cached_eval)
  ├─ evaluate_cascades                   (sibling-mutation errors; NEVER cached)
  ├─ _filter_errors_by_message           (narrow to SF-reported text; full-set fallback)
  ├─ _log_evaluator_disagreement_diagnostic  (only if SF errored but we found nothing)
  ├─ _mark_unfixable_errors              (tag errors that depend on hydrated/off-layout fields)
  ├─ explain_validation_errors           (human-readable string; explain_duration metric)
  ├─ per-error: rule_triggers metric + record_error_event  (admin dashboard)
  └─ unmatched fallback                  (SF text but no rule matched → unmatched:true error)
returns {'evaluation_status': 'ok', 'explanation': str, 'errors': [...]}
```

`process_payload` short-circuits a falsy `org_id` to a `degraded` marker before anything else. The rest of the **fail-loud "could not evaluate" gate** (see below) lives inside `_load_eval_context`, which loads the rules first, then builds the context, then decides degraded — so an empty org namespace returns a `degraded` marker instead of a silent empty `errors`.

### EvalContext (`@dataclass`)

Built once by `_prepare_evaluation_context` and threaded through every helper so nothing re-derives label maps / the hydrated record / the `is_new` flag:

```
object_type, record_id, record, label_map (label→API), api_to_label (API→label), is_new
```

`is_new = (record_id is None)`. New records skip persisted-state hydration entirely.

### payload_to_record + label mirroring

`payload_to_record` keys the record by field **label** first (that's what the page scrape carries), and converts the picklist placeholder `"--None--"` to `None`. `_prepare_evaluation_context` then mirrors each label-keyed entry onto its API-name key via the cached label map. **Don't assume API-name keys exist before that mirror happens.** The record also gets:
- `attributes.type` = object type (the evaluator reads object type from here).
- `Id` = record_id.
- `_field_types` = the cached field_types map (for type-aware NULLVALUE).
- `_prior`, `_hydrated_fields`, `_globals` = hydration metadata (see below).

## Hydration: `_attach_persisted_state`

A single Salesforce REST GET that serves two purposes from the same persisted record state:

1. **Change detection** — fields in `prior_field_index` → `record['_prior'][field]`, the input for PRIORVALUE/ISCHANGED.
2. **Off-layout blind spot** — fields in `formula_field_index` that are missing from the scraped payload → written directly onto `record[field]`, and listed in `record['_hydrated_fields']`. Without this, a rule that depends on a field not on the rep's page layout silently evaluates to `False`.

No-op when `record_id is None`, or when no rule needs anything from SF. The fetch goes through `_fetch_persisted_values`, which is cached per `(org_id, object_type, record_id, sorted(fields))` for `_PRIOR_CACHE_TTL` (30 s) so a health-check → save burst doesn't hammer SF. Fetch failures log at WARNING and return `{}` (the request continues, degraded).

`_mark_unfixable_errors` then tags any error whose fields intersect `_hydrated_fields` with `unfixable: True` + `hidden_fields: [...]` — those errors can be *explained* but not fixed inline (the rep can't change a field they can't see). It is **idempotent**: it re-tags/un-tags against the current request's `_hydrated_fields`, so a cached error from a request under a different page layout gets corrected.

### Off-pipeline hydration boundaries (referenced here, owned elsewhere)

- `attach_globals` (`rules/globals_hydrator.py`) resolves `$User` (any single field — a dotted `$User.Manager.Email` is relationship traversal and is classified unsupported instead, because that SOQL *succeeds* and returns a nested record, i.e. a silent `None` nothing else would report), `$Setup` and `$Profile.{Id,Name}` (`Id` costs no query — it is the `ProfileId` `$User` already resolved) into `record['_globals']`, and **returns** `{'unsupported': [...], 'failed_families': [...]}` (never raises). No-op when the global-ref index is empty. Paths it can't resolve leave the value `None` as before, but they are now reported rather than silent — the pipeline excludes the rules that reference them and degrades. See *Partial coverage* below and `SUPPORTED_GLOBALS` in AGENTS.md.
  - **Pass the verified `sf_user_id`.** `$User`/`$Profile` resolve the **requesting rep**, not the org's credential holder (one refresh token per org, last OAuth wins — reading UserInfo's `user_id`/`profile_id` as "the running user" makes `$Profile.Name != "System Administrator"` answer for the wrong person, in the silent-false-negative direction). `_load_eval_context` threads `salesforce_user_id` → `_prepare_evaluation_context` → `attach_globals(..., sf_user_id=...)`, and the same value goes into `evaluate_cascades(..., sf_user_id=...)`. Omitting it falls back to the credential holder with a WARN — correct only off the request path (`tools/replay`).
- `evaluate_cascades` (`rules/cascades.py`) simulates CPQ before-trigger sibling mutations (e.g. unsetting the old primary Quote) and returns extra errors tagged with `cause` / `affected_record_id` / `affected_record_name`. **Never raises** — failures log WARN and return `[]`, so a cascade bug can never block the main path. Takes `sf_user_id` so the sibling hydrates under the same rep as the main record.

## The evaluation call (boundary into formula/)

> The formula engine itself (tokenizer → parser → evaluator → describer → branch/LLM loop, plus every SF semantic quirk) has its own skill: **`quopilot/rules/formula/SKILL.md`**. This section only covers the boundary the pipeline crosses; read the formula skill when the question is "why did the *formula* evaluate to this value?".

`get_validation_error_details(record, rules, is_new, label_map=api_to_label, org_id)` in `formula/branches.py` is the single evaluation entry point. Per rule it calls `describe_triggered_branches` (parse + per-branch evaluate + per-condition fix, one pass); an empty result means no branch fired. Each returned error dict:

```
{
  'rule':                rule name,
  'error_message':       rule's stored message text,
  'message':             newline-joined branch descriptions,
  'triggered_branches':  [{index, description, fixes, fields, source:'deterministic'|'llm'}, ...],
  'fields':              [{api_name, value, suggestion}, ...]   # suggestion === branch.fixes[j]
}
```

`field.suggestion` is paired with `branch.fixes[j]` by exact string match; the renderer keys clickable-fix behavior off that pairing. `get_at_risk_details` is the health-check-only counterpart: rules not firing but with exactly one unsatisfied AND-condition in some OR-branch.

## Caches (three, all in-process module-level dicts)

| Dict | Key | TTL | Purpose |
|---|---|---|---|
| `_eval_cache` | `(org_id, object_type, record_fingerprint)` | 60 s | Skip re-evaluation when health-check → save hit with the same fields |
| `_prior_cache` | `(org_id, object_type, record_id, sorted(fields))` | 30 s | Skip repeat persisted-value SF fetches |
| `_health_predictions` | `(org_id, record_id)` | 600 s | Last health-check `failing` list, for FP detection |

`/api/admin/cache-clear` (auth: `WEBHOOK_SECRET`) flushes `_eval_cache` + `_prior_cache` — diagnostic only; does **not** touch Redis/Mongo facets.

There is a **second** writer: `purge_org_eval_cache(org_id)` — defined here beside `_get_cached_eval`/`_set_cached_eval` so the key layout is written down once, and called from `server/sync.py` — drops the caller org's `_eval_cache` entries on `POST /api/resync` (org-scoped — keys whose first tuple element matches — and eval-cache only; `_prior_cache` is deliberately left alone, since it caches persisted SF field *values*, which a rule resync doesn't invalidate). It runs in a `finally` around the sync loop, so a **partial or failed** resync purges too: a resync that refreshed object A before failing on object B has already replaced A's cached ruleset, and purging after a failure costs nothing worse than one extra re-evaluation. A purge failure never turns a real refresh into an error response, nor masks the sync failure it is unwinding from. Without it the rep's next save replays the pre-resync answer, because the key carries no rule-version component. It iterates an atomic `list(_eval_cache)` snapshot: the dict is written concurrently by request threads (gunicorn `--threads 4`), and iterating it live would raise mid-purge. The purge is process-local, so under multiple workers the other workers' Redis L1 can still serve the pre-resync ruleset for up to `_L1_TTL` (300 s) — closing that cross-worker gap is left to the future freshness/watcher work.

### Eval-cache rules to preserve

- **Empty results are NOT cached.** A transient hydration miss or formula bug would otherwise poison the cache for the full TTL — `_set_cached_eval` is only called `if rules and errors`.
- **Cascade results are NEVER cached.** Sibling state changes asynchronously and isn't part of the record fingerprint; cascades are appended *after* the cache write so the cache holds only direct errors.
- **Stale-shape invalidation:** a cached entry lacking the `error_message` field (pre-dates that field) is treated as a miss and re-evaluated, so it doesn't get dropped by the downstream message-text filter.

### `_record_fingerprint`

MD5 over the record's items, **skipping** `attributes`, `Id`, `_hydrated_fields`, `_field_types`. So the same record evaluated under different layouts (or with metadata stashed) hits the same cache key. **Hydrated values ARE part of the fingerprint** (they change evaluation). When you add a new request-meta key to the record dict, decide whether it changes evaluation; if not, add it to the skip set, or you'll fragment the cache.

## Three-tier error resolution (`_load_or_evaluate_errors`)

1. **Eval cache** (`_get_cached_eval`) — fingerprint hit → return cached errors, `rules=None`.
2. **Message-index** (`cache.load_rules_by_messages`) — load only the 1–2 rules whose stored `error_message` matches the SF-reported text. Cheap and precise.
3. **Full scan** (`_get_cached_rules`) — every rule for the object type. The fallback when SF text drifted from our cache, or no message was scraped (always the case on the health-check path).

Returns `(errors, rules)`; `rules is None` on a cache hit (we didn't load a rule list). The caller computes `rule_count = len(rules) if rules is not None else len(errors)` for the "all N rules passed" messaging.

## SF-text filtering (`_filter_errors_by_message`)

Narrows the error set to those whose `error_message` is in the SF-reported `errorMessages`. **Key invariant:** if the filter would empty everything, it returns the *full* set with a WARNING instead — text drift between SF's live response and our cached message is recoverable, but dropping the user into "couldn't identify your error" is not. Runs *after* cascade merge so an SF text that matches only a cascade rule narrows to that cascade.

## Fail-loud "could not evaluate" contract (`evaluation_status`)

A request must **never** silently return "no validation errors" when the backend couldn't actually evaluate the quote. The confirmed production false negative was a cache-namespace mismatch: an empty org namespace (cold org, `_global`-orphaned seed, or a Redis-outage worker degraded to an empty in-memory cache) made `_get_cached_rules` / `_get_cached_label_map` return empty, and the pipeline returned a silent `errors: []` = "all clear". Both eval endpoints now carry an `evaluation_status`:

- `"ok"` — rules + field metadata loaded and were evaluated; an empty error/`failing` list is a genuine clean pass. The `ok`-path shape (`explanation`/`errors`; `status`/`failing`/`at_risk`) is otherwise unchanged.
- `"degraded"` — could-not-evaluate. Adds a machine-readable `degraded_reason` + `object_type`, `explanation`/`errors: []` (or `status: 'unknown'`, `failing: []`, `at_risk: []` for health). Marker-only — **never** customer field values or secrets. The companion extension renders a "couldn't fully check - retry/reconnect" notice off this marker (renderer change is a follow-up PR).

  Two of the six reasons are **partial** degradation and behave differently — they keep the errors they did find. See *Partial coverage* below.

Three guards produce `degraded`, all in `process_payload`/`process_health_payload` (mirrored in `product.process_product_error` / `pricing.process_pricing_payload`, which return `degraded`+`no_org` only):

1. **Falsy `org_id` → `no_org`.** Request-time eval refuses a `_global` read; unreachable once the auth gate rejects null-org tokens (`server/__init__.py`), kept as defense-in-depth.
2. **A request-time sync that FAILED → `sync_failed` (PR2).** `_get_cached_rules`/`_get_cached_label_map` are now authoritative: they go through `_lazy_sync_load`, which returns `(data, outcome)` with `outcome ∈ {SYNC_HIT, SYNC_OK, SYNC_FAILED}`. On a cache miss it syncs synchronously; a sync that *raises* (missing/undecryptable creds, Describe/Tooling error, network) is **caught** and reported as `SYNC_FAILED` rather than escaping as a 500. `_degraded_reason(rules, label_map, rules_sync, meta_sync)` maps **any** `SYNC_FAILED` to `sync_failed` (could-not-sync dominates). So a cold org whose sync *succeeds* self-heals on the first request; one whose sync *fails* returns `degraded`/`sync_failed` — never a 500, never a silent `errors: []`.
3. **Empty namespace with no sync failure → the PR1 label-map heuristic.** The **field-metadata label map is the load-success proxy** (a successful Describe always returns fields):
   - label map empty **and** rules empty → `no_rules_synced`
   - label map empty, rules present → `unresolved_fields`
   - label map present → `ok` even with **zero rules** — and this is now *trustworthy*: a `SYNC_OK` (sync completed, found nothing) + present label map is a genuine "0 rules on this object", the crisp distinction PR1 couldn't make.

   We deliberately do NOT scan formula fields for `None` (legitimately-null fields would false-alarm).

**Warmup is a non-authoritative pre-warmer** (`server/deps.py`): fire-and-forget latency optimization only. The request path never waits on it and re-syncs authoritatively itself, so a slow/failed warmup can neither block a request nor mask a request-time could-not-sync. **Ops:** `python -m quopilot.reseed [--apply]` re-seeds each active org's namespace under its own identity (dry-run-by-default). The old `quopilot.purge_global` companion is gone — PR3 retired the `_global` namespace, so there is nothing left to purge.

### Partial coverage: `unsupported_global_ref` / `globals_unavailable`

The three guards above are TOTAL failures: nothing was evaluated, and `_degraded_explain_result`/`_degraded_health_result` force `errors: []`/`failing: []`. Two more reasons are **partial** — the namespace loaded and most rules *were* evaluated:

4. **A rule references a `$`-global we can't resolve → `unsupported_global_ref`.** `_partition_unevaluatable_rules(rules)` (pure, per rule, off each rule's sync-time `global_refs`) runs inside `_load_eval_context`, and **only the evaluatable partition is evaluated**. That exclusion is the load-bearing part: an unresolved `$`-path is `None`, and 3VL then yields BOTH a silent no-fire (`AND(NOT($Permission.X), cond)` → `None`) and a wrong fire (`$Profile.Name != "…"` → definite `True`). An unevaluatable rule must produce neither.
5. **A supported `$`-family failed to hydrate → `globals_unavailable`** (from `ctx.globals_status['failed_families']`). Kept distinct because one is permanent and the other says "retry"; it **dominates** when both apply.

`_apply_partial_degradation` stamps `evaluation_status`/`degraded_reason`/`object_type`/`unchecked_rules` (rule **names** only) onto the **normal** result dict and keeps every error found — discarding real findings to signal partial coverage would be a net trust loss. Health's `status` becomes `'red'` if anything is failing, else `'unknown'`; never `'green'`. Applied inside `_evaluate_health`, so the streaming twin carries the markers on its single terminal `result` with no new phase event. Cover: `tests/test_unsupported_globals.py`.

The degraded path also emits the internal FN diagnostic (`_emit_degraded_diagnostic` → `_log_evaluator_disagreement_diagnostic`), so an empty namespace surfaces as an observable disagreement instead of a silent pass — see below.

## Disagreement machinery (correctness feedback loops)

The product's value is matching SF exactly, so both divergence directions are logged to `storage/disagreements` (append-only, fire-and-forget, 30-day TTL) and later drained by `tools/triage`.

### False negative — SF errored, we found nothing

When `error_messages and not errors and rules`, `_log_evaluator_disagreement_diagnostic` fires — **except** when `_partial_degraded_reason(ctx)` is `unsupported_global_ref`, i.e. the miss is a rule we deliberately declined to evaluate. That case is neither silent (the response carries `evaluation_status: degraded` + `unchecked_rules`) nor an engine bug, and `tools/triage` drains this collection *as* engine bugs. `globals_unavailable` is deliberately **not** suppressed (a hydration failure is a real evaluator-side miss) and it dominates in `_partial_degraded_reason`, so a request hitting both still logs. It also fires on the **degraded / could-not-evaluate path** (empty namespace, via `_emit_degraded_diagnostic`), where `error_messages` may be empty — broadened so an empty-namespace false negative is observable, not silent. It dumps per-branch eval results for the top candidate rules to the log **and** persists a `false_negative` row including a `branch_eval_trace` (so triage can replay the exact disagreement without re-running eval). Deduped per `(org, object, record, record_fingerprint, suffix)`, where `suffix = hash(first_message)` when SF supplied a message, else the literal `"no-sf-msg"` — so a could-not-evaluate org (health check / empty namespace, no SF message) doesn't write a fresh FN row on every request. This is the dangerous direction — a silent miss means the rep hits a save-time surprise we should have caught.

### False positive — we predicted failure, the save succeeded

`process_health_payload` stashes its `failing` prediction in `_health_predictions` (keyed `(org_id, record_id)`, only the most recent matters). When the extension later reports a clean save, `POST /api/save-completed` → `report_save_completed` does a **read-and-clear** `_pop_health_prediction`; if the popped prediction had any failing rules, it logs a `false_positive`. Read-and-clear so a second save-completed for the same record can't double-log. This is the noisy direction — warning about a rule that wouldn't fire erodes trust in the health indicator.

## Health check specifics (process_health_payload)

- Builds the same `EvalContext`, but **bypasses** `_load_or_evaluate_errors`: there's no SF `errorMessages`, so the message-index/full-scan split collapses to a full scan anyway, and it already holds `rules` for the at-risk pass. It does its own eval-cache check + `get_validation_error_details` call to avoid loading rules twice.
- Returns `{evaluation_status: 'ok', status: 'green'|'red', failing: [...], at_risk: [...]}`. `status` is `'red'` iff `failing`. (`'yellow'` appears in the docstring but the code only emits green/red.) On the fail-loud degraded path it returns `evaluation_status: 'degraded'` with `status: 'unknown'` (not the misleading `'green'`) plus `degraded_reason`/`object_type` — see *Fail-loud "could not evaluate" contract*.
- Cascade errors are appended **after** `_mark_unfixable_errors` so they keep their own `cause` tag instead of inheriting the user-record's hydration metadata.
- `at_risk` (from `get_at_risk_details`) is deliberately excluded from FP detection — being one edit away isn't a claim the save will fail.

## Metrics & events emitted by process_payload

- `sync_duration` (in the sync functions), `explain_duration` (histogram, around `explain_validation_errors`).
- `rule_triggers` counter incremented per triggered rule `(rule_name, object_type, org_id)`.
- `record_error_event` per error that has a `rule` (skips the unmatched fallback; no-ops when `org_id`/`salesforce_user_id` unresolved). Branch list is projected to `{index, description}` pairs; branch identity is the integer `index`.

## Gotchas & ordering traps

- **Cold-cache prior-state trap (closed; keep the invariant).** `_attach_persisted_state` reads `prior_field_index` / `formula_field_index`, and `attach_globals` reads `global_ref_index`, all populated by `sync_validation_rules` → `store_validation_rules`. If the context is built *before* the rules are loaded on a cold namespace, hydration returns early, `record['_prior']` / `record['_globals']` are never set, and **every PRIORVALUE/ISCHANGED rule silently evaluates False** while `$`-globals go unhydrated — a silent partial miss reporting `evaluation_status: "ok"`. Both eval endpoints now go through the shared prologue `_load_eval_context` (used by `process_payload` and, via `_load_health_context`, by the health path), which loads rules FIRST, then builds the context, then decides the degraded outcome. **Invariant: never build the evaluation context before the rules are loaded; use `_load_eval_context` rather than open-coding the order.** Regression cover: `tests/test_failloud_degraded.ColdCacheOrderingHydratesTests` (fails on the reversed order).
- **Don't blanket-coerce text-typed `None` to `""` at ingress.** It looks harmless but breaks RPAD/LPAD/REVERSE-style formulas that depend on null propagation through the function chain (e.g. the Bill To City branch of `Comprehensive_Quote_Stress_Test`). The text-no-null divergence is handled narrowly in the evaluator's type-aware NULLVALUE branch instead, using `record['_field_types']`.
- **Cascade errors must stay out of the eval cache.** They're appended after `_set_cached_eval`. If you move the cache write later, you'll cache sibling-state-dependent errors keyed by a fingerprint that doesn't include sibling state.
- **Underscore-prefixed record keys are request-scope only** (`_prior`, `_hydrated_fields`, `_field_types`, `_globals`). They must never round-trip back to Salesforce. New metadata keys that shouldn't change cache identity must be added to `_record_fingerprint`'s skip set.
- **A real `org_id` is mandatory (PR3)** — `org_id=None` is no longer valid anywhere. The `_global` namespace and single-org service-JWT mode are retired: `cache._ns` and `get_org_auth` **raise** on a falsy org, and the public `cache.load_*`/`store_*` functions require `org_id` (no default). Pass a real org straight through to every cache and SF call. **Fail-loud request guard (PR1):** `process_payload`/`process_health_payload` (and the product/pricing entry points) still short-circuit a falsy `org_id` to a `degraded` + `no_org` marker, turning that programming-error case into a graceful result rather than the raise the cache boundary would otherwise emit.
- **Response-shape changes usually need a renderer change** in the companion extension (`../DepletedUranium/src/content/overlay-renderer.js`). New error fields, `cause`/`source` tags, or `unfixable`/`hidden_fields` shapes are silently dropped if the overlay renderer doesn't handle them — grep both repos.

## Where to test

- Unit: `tests/test_formula.py` (evaluator quirks), `tests/test_disagreements.py` (FN/FP logging), `tests/test_failloud_degraded.py` (the `evaluation_status` fail-loud contract: no-org 401 gate, degraded-on-empty-namespace + FN emit, `no_org`/`no_rules_synced`/`unresolved_fields`/`sync_failed` reasons, the PR2 cold-org cases — sync-succeeds-self-heals-on-first-request vs. sync-fails-is-`degraded`/`sync_failed` + FN — and the genuine-zero-rules-stays-`ok` no-false-alarm case). `tests/test_reseed_purge.py` covers the reseed sweep (per-org identity, one org's failure doesn't abort) + `_global`-only purge (dry-run vs `--apply`). Run `.venv/bin/python -m unittest tests.test_formula -v`.
- Real SF divergence (what unit tests can't cover): `tools/sweep` (formula conformance vs SF formula fields) and `tools/replay` (per-rule convergence against real saves). See the project `CLAUDE.md` → *End-to-end & conformance testing*.
- Manual end-to-end (the live extension ↔ backend ↔ SF round trip) is the only thing that exercises the full scrape→explain→render loop; it is not automated.
