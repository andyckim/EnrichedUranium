# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Companion repos

This is the Quopilot **backend** (Flask). It pairs with `../DepletedUranium`, the Chrome extension that scrapes Salesforce Lightning pages and calls these endpoints. Many backend changes (response shape, new error fields, new `cause` tags) require corresponding renderer updates in `DepletedUranium/src/content/overlay-renderer.js` and styles in `DepletedUranium/src/styles/overlay.css`. When in doubt, grep both repos.

## Commands

```bash
# Run the server (Flask, debug mode, port 5001)
.venv/bin/python -m quopilot

# Run all tests
.venv/bin/python -m unittest discover tests -v

# Run a single test file / class / method
.venv/bin/python -m unittest tests.test_formula -v
.venv/bin/python -m unittest tests.test_formula.TestEvaluator
.venv/bin/python -m unittest tests.test_formula.TestEvaluator.test_ischanged

# Force-resync rules from Salesforce (bypasses TTL)
curl -X POST 'http://localhost:5001/api/sync-validation-rules?objectType=SBQQ__Quote__c'
curl -X POST 'http://localhost:5001/api/sync-product-rules'

# Wipe the L1 + per-org caches (diagnostic; full re-sync on next request)
curl -X POST http://localhost:5001/api/admin/cache-clear

# Observability
docker compose up -d   # Prometheus on :9090, Grafana on :3000
```

There is no linter or formatter wired up — match the surrounding style.

## Architecture

### Two-phase: sync vs. request-time

Sync (rules/validation.py, rules/product.py) hits Salesforce via the Tooling/REST APIs and writes to `storage/cache.py`. Request-time code (process_payload, process_health_payload) reads only from cache. **Don't add Salesforce round-trips to the hot path** without an explicit reason — the design assumes O(0) SF calls per `/api/explain`. Exceptions: `_attach_persisted_state` and the cascade module both fetch persisted record state because PRIORVALUE/ISCHANGED and CPQ side effects can't be derived from the page payload.

### Request pipeline (rules/validation.py)

`process_payload` is the explain endpoint; `process_health_payload` is the proactive health-check. Both share `_prepare_evaluation_context` (loads label map, builds record from payload, mirrors label-keyed entries onto API names, hydrates persisted state). The explain pipeline runs:

```
prepare ctx → _load_or_evaluate_errors → evaluate_cascades → _filter_errors_by_message
            → _log_evaluator_disagreement_diagnostic (only on SF/eval disagreement)
            → _mark_unfixable_errors → render explanation → unmatched fallback
```

`_load_or_evaluate_errors` is three-tier: eval cache → message-index lookup → full scan. Empty results are NOT cached — a single bad evaluation would otherwise poison the cache for the full TTL. Cascade results are NOT cached either (sibling state changes asynchronously and isn't part of the record fingerprint).

### Cache layering (storage/cache.py)

Three backends behind one interface, selected via `CACHE_BACKEND`:
- **memory** — in-process dicts, no persistence
- **mongodb** — survives restarts, persisted documents
- **redis** — shared across workers, with an **in-process L1 (5 min TTL)** sitting in front; the L1 is evicted explicitly on `store_*` calls so syncs propagate without waiting for TTL

Every public function takes `org_id=None`; this becomes a Redis key prefix or Mongo filter. `org_id=None` resolves to the `_global` namespace (single-org / pre-auth fallback). When you add a new cache key, follow the same pattern: namespace, L1 in front (Redis only), explicit eviction in the corresponding `store_*` call.

### Per-rule field indexes

At sync time, every rule's formula AST is parsed and two index sets are computed and cached alongside the rules:
- `prior_field_index` — fields used in PRIORVALUE/ISCHANGED (drives `_prior` hydration)
- `formula_field_index` — every field referenced by any rule's formula (drives off-layout hydration)

Request-time hydration (`_attach_persisted_state`) fetches the union of these sets via REST and attaches them to the record. Errors that depend on a hydrated (off-layout) field are tagged `unfixable: true` because the user can't change a field they can't see.

### CPQ cascade simulation (rules/cascades.py)

CPQ's managed-package before-triggers mutate sibling records on quote save. The most important case: setting `SBQQ__Primary__c = true` causes CPQ to set Primary=false on the existing primary sibling, and a validation rule with `PRIORVALUE/ISCHANGED(Primary)` fires on *that* sibling. Our per-record evaluator never sees the sibling, so the error looks unexplainable.

`evaluate_cascades` simulates the side effect: query for the sibling primary, hydrate its `formula_field_index ∪ prior_field_index`, set Primary=false + `_prior['SBQQ__Primary__c']=true`, and run the same evaluator against it. Errors are tagged with `cause`, `affected_record_id`, `affected_record_name` so the renderer surfaces them as side effects, not direct errors. This module never raises — failures log at WARNING and return `[]`.

When the SF page scraper hands us the Opportunity's display name instead of its Id, `_resolve_opportunity_id` REST-fallback fetches the canonical Id.

### Formula evaluator (rules/formula.py)

Tokenizer → AST parser → evaluator → describer, all hand-written, no dependency on Salesforce libs. The evaluator handles SF type quirks (`_to_num` parses `"$0.00"`, `"55.00%"`, accounting parens; `_values_equivalent` does numeric-tolerant `==` for ISCHANGED). When tests fail because of a value-shape edge case, the fix usually belongs in `_to_num` or `_values_equivalent`, not in the rule-specific code.

`describe_triggered_branches` produces per-branch human-readable descriptions and fixes. When `_is_adequate` rejects the deterministic description, `_llm_explain_branch` calls Claude Haiku 4.5 via `client.messages.parse` (Pydantic-typed structured output) to produce a plain-English description + fix. **Known issue**: the LLM rewrites `branch.fixes` but `get_validation_error_details` builds `field.suggestion` independently from `_fix_for_condition`, so LLM-produced fixes don't currently match a field for clickable application in the renderer. The renderer falls through to text-only paragraph rendering for those.

### Multi-tenant flow

A user OAuths via `/api/auth/login` → `/api/auth/callback`; the refresh token is upserted into MongoDB keyed by `organization_id`. Subsequent requests use the `X-Salesforce-Id` header to resolve org → refresh token → fresh access token (cached ~1h55m). `_resolve_org_id` in server.py is the single place that maps header → org_id; pass that org_id into every cache and Salesforce call.

`_ensure_org_warmup` in server.py kicks off a background sync the first time an org is seen with cold cache, debounced via `_warmup_in_progress`. Wired into both `/api/auth/callback` (immediately after login) and `/api/auth/me` (covers reload/restart cases).

### Eval cache fingerprint

The `_record_fingerprint` (rules/validation.py) skips `attributes`, `Id`, and `_hydrated_fields` so the same record evaluated under different layouts hits the same cache key. Hydrated values are part of the fingerprint (they affect evaluation). When you add a new "request-meta" key on the record dict, decide whether it changes evaluation; if not, add it to the skip set.

## Conventions

- Use `cache.load_*` / `cache.store_*` rather than backend-specific calls. The dispatch lives in cache.py.
- Hydration metadata on the record dict is underscore-prefixed (`_prior`, `_hydrated_fields`). Treat these as request-scope only — they should never round-trip to Salesforce.
- Cascade detection failures log WARN and return `[]` — never let a cascade bug block the main evaluation path.
- `payload_to_record` keys fields by their *label* first, then mirrors to API names via the cached label map. Don't assume API-name keys are present before that mirror happens.
- The `error_message` field on each error in the response is the rule's stored message text; the SF-reported text drift fallback in `_filter_errors_by_message` deliberately returns the full set rather than empty when the filter would drop everything (text drift between SF response and our cache is recoverable; "couldn't identify" is not).
