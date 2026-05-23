# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Companion repos

This is the Quopilot **backend** (Flask). It pairs with `../DepletedUranium`, the Chrome extension that scrapes Salesforce Lightning pages and calls these endpoints. Many backend changes (response shape, new error fields, new `cause` tags, new `source` tags) require corresponding renderer updates in `DepletedUranium/src/content/overlay-renderer.js` and styles in `DepletedUranium/src/styles/overlay.css`. When in doubt, grep both repos.

## Commands

```bash
# Run the server (Flask, debug mode, port 5001)
.venv/bin/python -m quopilot

# Run all tests
.venv/bin/python -m unittest discover tests -v

# Run a single test file / class / method
.venv/bin/python -m unittest tests.test_formula -v
.venv/bin/python -m unittest tests.test_formula.NullSemanticsTests
.venv/bin/python -m unittest tests.test_formula.TypeAwareNullValueTests.test_both_branches_fire_in_same_record
.venv/bin/python -m unittest tests.test_pricing -v

# Force-resync from Salesforce (bypasses TTL). sync-validation-rules also
# refreshes field_metadata + field_types in the same call.
curl -X POST 'http://localhost:5001/api/sync-validation-rules?objectType=SBQQ__Quote__c'
curl -X POST 'http://localhost:5001/api/sync-product-rules'
curl -X POST 'http://localhost:5001/api/sync-pricing-rules'

# Wipe the in-process eval/prior caches (diagnostic; does NOT clear
# field_metadata/field_types/validation_rules in Redis or Mongo).
# Auth: Authorization: Bearer $WEBHOOK_SECRET.
curl -X POST -H "Authorization: Bearer $WEBHOOK_SECRET" \
  http://localhost:5001/api/admin/cache-clear

# Observability
docker compose up -d   # Prometheus on :9090, Grafana on :3000
```

There is no linter or formatter wired up — match the surrounding style.

## Architecture

### Two-phase: sync vs. request-time

Sync (rules/validation.py, rules/product.py, rules/pricing.py) hits Salesforce via the Tooling/REST APIs and writes to `storage/cache.py`. Request-time code (process_payload, process_health_payload, process_pricing_payload) reads only from cache. **Don't add Salesforce round-trips to the hot path** without an explicit reason — the design assumes O(0) SF calls per `/api/explain`. Exceptions: `_attach_persisted_state` and the cascade module both fetch persisted record state because PRIORVALUE/ISCHANGED and CPQ side effects can't be derived from the page payload.

### Endpoints (server.py)

| Route | Handler | Purpose |
|---|---|---|
| `POST /api/explain` | `process_payload` | Explain SF validation error toast (extension scrapes the message + fields) |
| `POST /api/quote-health` | `process_health_payload` | Proactive health check (rule failing now? rule one-edit-away?) |
| `POST /api/explain-product-error` | `process_product_payload` | Match CPQ product-rule toast to its rule |
| `POST /api/explain-pricing` | `process_pricing_payload` | Per-line pricing-rule trace (V1, deterministic) |
| `POST /api/sync-validation-rules` | refreshes rules + field_metadata + field_types |
| `POST /api/sync-product-rules` | refreshes CPQ product rules |
| `POST /api/sync-pricing-rules` | refreshes CPQ pricing rules + conditions + actions |
| `POST /api/feedback` | thumbs-up/down on an explanation (used to promote LLM → deterministic) |
| `POST /api/admin/cache-clear` | flush in-process `_eval_cache` + `_prior_cache` (auth: `WEBHOOK_SECRET`) |

### Request pipeline (rules/validation.py)

`process_payload` is the explain endpoint; `process_health_payload` is the proactive health-check. Both share `_prepare_evaluation_context` (loads label map + field_types, builds record from payload, mirrors label-keyed entries onto API names, stashes `_field_types` on the record for type-aware NULLVALUE, hydrates persisted state). The explain pipeline runs:

```
prepare ctx → _load_or_evaluate_errors → evaluate_cascades → _filter_errors_by_message
            → _log_evaluator_disagreement_diagnostic (only on SF/eval disagreement)
            → _mark_unfixable_errors → render explanation → unmatched fallback
```

`_load_or_evaluate_errors` is three-tier: eval cache → message-index lookup → full scan. Empty results are NOT cached — a single bad evaluation would otherwise poison the cache for the full TTL. Cascade results are NOT cached either (sibling state changes asynchronously and isn't part of the record fingerprint).

**Known ordering trap**: `_attach_persisted_state` reads `prior_field_index` and `formula_field_index` to decide which fields to REST-fetch. Those indexes are populated by `sync_validation_rules`. If rules haven't been synced yet (cold cache, first request post-restart), `_attach_persisted_state` returns early and `record['_prior']` is never set — every PRIORVALUE/ISCHANGED-dependent rule silently evaluates False. Callers must ensure rules are synced before `_prepare_evaluation_context` runs (today: `_get_cached_rules` runs after; the hoist into prep is pending).

### Pricing rule explainer (rules/pricing.py)

V1 deterministic explainer that mirrors the validation-rule pipeline for CPQ pricing rules. `sync_pricing_rules` fetches `SBQQ__PriceRule__c` + `SBQQ__PriceCondition__c` + `SBQQ__PriceAction__c` via SOQL and caches them by org. `process_pricing_payload` evaluates conditions + applies actions against each line in the payload, returning per-line mutation traces shaped as `{lines: [{line_id, product, field_traces: {api: [{rule, rule_id, from, to, because, action_description}]}, skipped_rules}]}`.

Two quirks worth knowing:
- **CPQ stores labels, not API names**, in `SBQQ__PriceCondition__c.SBQQ__Field__c`. `_resolve_field_to_api` does the inverse lookup against the cached Describe label→API map. Picklist-style aliases that don't appear as field labels (e.g., "Discount (%)" → `SBQQ__Discount__c`) live in the hardcoded `_PRICING_FIELD_ALIASES` table.
- **Unsupported rule types are skipped, not failed.** Lookup queries, Summary Variables, and custom condition logic are flagged via `_rule_unsupported_reason` and surfaced as `skipped_rules` on each line, so the renderer can fall back to an LLM explanation later.

### Cache layering (storage/cache.py)

Three backends behind one interface, selected via `CACHE_BACKEND`:
- **memory** — in-process dicts, no persistence
- **mongodb** — survives restarts, persisted documents
- **redis** — shared across workers, with an **in-process L1 (5 min TTL)** sitting in front; the L1 is evicted explicitly on `store_*` calls so syncs propagate without waiting for TTL

Every public function takes `org_id=None`; this becomes a Redis key prefix or Mongo filter. `org_id=None` resolves to the `_global` namespace (single-org / pre-auth fallback). When you add a new cache key, follow the same pattern: namespace, L1 in front (Redis only), explicit eviction in the corresponding `store_*` call.

Public cache facets:
- `validation_rules`, `rule_message_index`, `prior_field_index`, `formula_field_index` — populated by `sync_validation_rules`
- `field_metadata` (label → API name) + `field_types` (API name → Describe type) — populated by `sync_field_metadata`, both fetched in the same Describe call
- `product_rules`, `pricing_rules`
- `llm_explanation` — L2 behind formula.py's in-process `_llm_cache` (L1). Keyed by rule + branch + redacted record shape, namespaced per org.
- `explanation_feedback` — append-only (storage/feedback.py); drives the "promote LLM to deterministic" workflow.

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

#### SF null-semantics quirks the evaluator handles

Salesforce's formula engine treats text-typed and numeric-typed nulls differently. The evaluator matches SF behavior with four narrow fixes (each has a regression test in `tests/test_formula.NullSemanticsTests` and `TypeAwareNullValueTests`):

1. **`NULLVALUE` is split from `BLANKVALUE`**: NULLVALUE substitutes only on strict `None`; BLANKVALUE substitutes on `None` or `""`.
2. **`NULLVALUE` is type-aware for text**: when the arg is a `FieldRef` and `record['_field_types'][api]` is in `_TEXT_TYPES`, NULLVALUE is a no-op — matches SF docs ("text fields are never null, NULLVALUE doesn't work for text — use BLANKVALUE").
3. **RPAD/LPAD/REVERSE propagate `None`**: SF text functions return null when input is null. Without this, validation rules like `REVERSE(LPAD(RPAD(text_field, 20, "."), 30, "*")) == ""` silently never fire.
4. **`=` / `==` treats `None == ""` as true** for text equality.

These four fixes are interdependent. Notably, we do NOT blanket-coerce text-typed Nones to `""` at ingress — doing so breaks the RPAD/LPAD/REVERSE null-propagation path. Type-awareness lives in the NULLVALUE handler instead.

#### LLM fallback + L1/L2 cache

`describe_triggered_branches` produces per-branch human-readable descriptions and fixes. When `_is_adequate` rejects the deterministic description, `_llm_explain_branch` calls Claude Haiku 4.5 via `client.messages.parse` (Pydantic-typed structured output) to produce a plain-English description + fix. Branches carry a `source: 'deterministic' | 'llm'` tag so the renderer can gate the thumbs feedback UI on LLM-rewritten output only.

Caching layout:
- **L1** — `_llm_cache` in `formula.py`, in-process dict, never evicted. Skips the network call when the same (rule, branch, redacted record) is re-asked within the process lifetime.
- **L2** — `cache.load_llm_explanation` / `store_llm_explanation`, namespaced per `org_id`. Survives process restarts and is shared across workers.

L1 lookups first; on miss, L2; on miss, Anthropic API. Both layers are evicted/overridden when the explanation is promoted to deterministic via `/api/feedback`.

**Known issue**: the LLM rewrites `branch.fixes` but `get_validation_error_details` builds `field.suggestion` independently from `_fix_for_condition`, so LLM-produced fixes don't currently match a field for clickable application in the renderer. The renderer falls through to text-only paragraph rendering for those.

### Multi-tenant flow

A user OAuths via `/api/auth/login` → `/api/auth/callback`; the refresh token is upserted into MongoDB keyed by `organization_id`. Subsequent requests use the `X-Salesforce-Id` header to resolve org → refresh token → fresh access token (cached ~1h55m). `_resolve_org_id` in server.py is the single place that maps header → org_id; pass that org_id into every cache and Salesforce call.

`_ensure_org_warmup` in server.py kicks off a background sync the first time an org is seen with cold cache, debounced via `_warmup_in_progress`. Wired into both `/api/auth/callback` (immediately after login) and `/api/auth/me` (covers reload/restart cases). It only re-syncs object types whose validation-rule cache is empty — adding a new cache facet (e.g., `field_types`) without that gate means existing warm orgs won't pick it up until manual `/api/sync-validation-rules`.

### Eval cache fingerprint

The `_record_fingerprint` (rules/validation.py) skips `attributes`, `Id`, `_hydrated_fields`, and `_field_types` so the same record evaluated under different layouts (or with metadata stashed) hits the same cache key. Hydrated values are part of the fingerprint (they affect evaluation). When you add a new "request-meta" key on the record dict, decide whether it changes evaluation; if not, add it to the skip set.

### CORS / Private Network Access

The CPQ Quote Line Editor lives in a `*.vf.force.com` Visualforce iframe — a *public* origin under Chrome's Private Network Access (PNA) policy. Requests to `localhost:5001` from that iframe are blocked unless the server's preflight response includes `Access-Control-Allow-Private-Network: true`. The `@app.after_request` handler in server.py sets this header. **Registration order matters**: Flask runs `after_request` handlers in reverse-registration order, and `flask_cors`'s own handler writes `Access-Control-Allow-Private-Network: false` by default. Our handler must be registered BEFORE `CORS(app)` so it runs LAST and overwrites flask_cors's value.

## Conventions

- Use `cache.load_*` / `cache.store_*` rather than backend-specific calls. The dispatch lives in cache.py.
- Hydration metadata on the record dict is underscore-prefixed (`_prior`, `_hydrated_fields`, `_field_types`). Treat these as request-scope only — they should never round-trip to Salesforce. Add new metadata keys to `_record_fingerprint`'s skip set if they shouldn't change cache identity.
- Cascade detection failures log WARN and return `[]` — never let a cascade bug block the main evaluation path.
- `payload_to_record` keys fields by their *label* first, then mirrors to API names via the cached label map. Don't assume API-name keys are present before that mirror happens.
- The `error_message` field on each error in the response is the rule's stored message text; the SF-reported text drift fallback in `_filter_errors_by_message` deliberately returns the full set rather than empty when the filter would drop everything (text drift between SF response and our cache is recoverable; "couldn't identify" is not).
- `_TEXT_TYPES` lives in `formula.py` (used by the type-aware NULLVALUE branch). If you extend it — adding a new Describe `type` value that SF treats as text — that single definition is the source of truth; the evaluator looks it up against `record['_field_types'][api]`.
