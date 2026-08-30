# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What Quopilot is

Quopilot is the Flask **backend** for a Chrome extension that helps Salesforce CPQ sales reps understand and fix errors they hit in the Salesforce UI.
When a rep saves a Quote and Salesforce throws a cryptic validation-rule or CPQ product/pricing-rule error toast, the extension scrapes the page and POSTs it here; the backend identifies *which* rule fired, *why*, and *how to fix it*, in plain English.
Two things make this non-trivial and are the core of the codebase:

1. **We re-implement Salesforce's formula engine** (`rules/formula/`) so we can evaluate validation-rule formulas ourselves, offline, without asking Salesforce. This is what lets us answer "why did this fire?" and "what would fire if you saved right now?" (proactive health check) with zero Salesforce round-trips on the hot path.
2. **We mirror Salesforce/CPQ's evaluation quirks** - SF null semantics, CPQ before-trigger cascades, label-vs-API-name storage - because the whole product value is predicting exactly what SF will do. Most bugs are a place where our evaluator diverges from SF; most of the tooling (`tools/`) exists to find those divergences.

Unresolvable errors escalate to Jira. Explanations the deterministic engine can't phrase well fall back to an LLM (Anthropic), which can later be promoted back to deterministic via user thumbs feedback.

## Stack

- **Python 3.12**, **Flask 3** (app-factory + blueprints). Dev server: `python -m quopilot` (port 5001, debug). Prod: **gunicorn** against `quopilot.wsgi:app` (Docker + Fly.io; see `docs/deploy.md`, `fly.toml`).
- **MongoDB** (`pymongo`) - users, org credentials, subscriptions, escalations, append-only event/feedback/disagreement logs, and optionally rule cache.
- **Redis** (optional) - shared multi-worker cache, tenant-namespaced.
- **Anthropic** (`anthropic`) - Haiku 4.5 for per-branch explanation fallback; Sonnet 4.6 in the offline triage tool.
- **Salesforce** - Tooling API (rule metadata), REST API (record state / Describe), OAuth2 PKCE (end-user login) + per-org refresh-token exchange (the retired JWT Bearer global fallback is gone; a real org is required).
- **Jira Cloud** - escalation tickets. **Prometheus/Grafana** (`prometheus-client`, `docker-compose.yml`) - metrics.
- **MCP** (`mcp`) - the per-rule replay tool exposes an MCP server (`.mcp.json`) so an LLM session can drive convergence testing.
- Tooling: **ruff** (lint) + **mypy** (type-check), wired into CI (`.github/workflows/tests.yml`). No autoformatter - match surrounding style.

## Repo layout

```
quopilot/
  __main__.py        Dev entry point (python -m quopilot): ensure_*_indexes, then create_app().run()
  wsgi.py            Prod entry point (gunicorn quopilot.wsgi:app)
  config.py          ALL env/.env config; _require() exits if a required var is missing
  metrics.py         Prometheus Counters/Histograms
  sanitize.py        Request-boundary input sanitizers (salesforce_id, object_type, text, oauth_token)
  subscription.py    Org subscription state (14-day trial / active) - gates the explain endpoints
  jira.py            Jira ticket creation + escalation status
  reseed.py          Ops CLI (python -m quopilot.reseed): re-seed each active org's namespace under its own identity
  server/            Flask app factory + one blueprint per domain
    __init__.py        create_app() + blueprint registration (PNA-vs-CORS order matters - see below)
    deps.py            Cross-cutting request helpers: _resolve_org_id, _check_subscription, warmup
    explain.py         /api/explain, /quote-health, /explain-product-error, /explain-pricing
    sync.py            /api/sync-{validation,product,pricing}-rules, /api/resync
    feedback.py        /api/report-error, /save-completed, /feedback, /escalations
    auth.py            /api/auth/{login,callback,me} (OAuth PKCE)
    webhooks.py        /api/webhook/rule-change (cache invalidation; WEBHOOK_SECRET)
    admin.py           /api/admin/* JSON (activate-org, cache-clear, dashboard aggregations)
    admin_dashboard.py /admin/dashboard (server-rendered HTML)
    _admin_guard.py    is_admin gate for the dashboard endpoints
    system.py          /metrics (Prometheus scrape)
  rules/
    validation.py      Validation-rule sync + the /api/explain & /quote-health pipelines
    product.py         CPQ product-rule sync + toast matching
    pricing.py         CPQ pricing-rule trace explainer (V1 deterministic)
    cascades.py        CPQ before-trigger sibling-mutation simulation
    globals_hydrator.py Request-time hydration of $User / $Setup / $Profile ($-references)
    watcher.py         Background poller for ValidationRule LastModifiedDate changes
    formula/           Hand-written SF formula engine (was a single formula.py; now a package)
      tokenizer.py ast.py parser.py evaluator.py describer.py branches.py llm.py github.py
  salesforce/
    api.py             Record fetch + Lightning URL parsing; API_VERSION
    auth.py            Per-org refresh-token exchange + per-org token cache (get_org_auth)
    oauth.py           OAuth PKCE + per-org refresh-token storage
  storage/
    cache.py           Pluggable cache (memory / mongodb / redis) - the load_*/store_* dispatch
    db.py              Mongo connection + collection accessors
    events.py          Append-only error-event log (drives admin dashboard); fire-and-forget
    feedback.py        Append-only thumbs log (drives LLM→deterministic promotion)
    disagreements.py   Append-only SF/quopilot disagreement log (false_negative/false_positive)
tools/                 Offline test/diagnostic harnesses (NOT shipped in the request path)
  sweep/               Formula conformance: our evaluator vs SF formula fields
  replay/              Per-rule convergence: real SF saves as oracle (+ MCP server)
  triage/              Auto-investigate logged disagreements (LLM-assisted, diagnosis only)
  eval/                Score the LLM describer fallback against our own rule engine (deterministic layer only)
tests/                 unittest suite (formula, pricing, globals, feature flags, oauth, disagreements, redis cache fallback)
```

The `README.md` predates the `server/` and `formula/` package splits and still describes them as single files - trust this file and the code over the README.

## Terminology

- **Rule** - a Salesforce **ValidationRule** (formula → error message). The thing we evaluate. CPQ adds **product rules** and **pricing rules** (separate managed-package objects, separate endpoints).
- **Branch** - one triggering path through a rule's formula (an OR-arm / AND-clause). Explanations are per-branch; feedback and event aggregation key on `(rule_name, branch_index)`.
- **Oracle** - ground truth for tests. Salesforce itself: a formula field (sweep) or a real record save (replay) tells us what SF actually computes.
- **Cascade** - a CPQ before-trigger side effect on a *sibling* record (e.g. unsetting the old primary Quote) that makes an error look unexplainable until simulated.
- **Hydration** - fetching record state we can't get from the page payload (persisted prior values for PRIORVALUE/ISCHANGED, off-layout fields, $User/$Setup globals) and attaching it under underscore-prefixed keys.
- **Disagreement** - a case where our evaluator and SF differ. **false_negative**: SF errored, we found nothing (dangerous - silent miss). **false_positive**: we predicted failure at health-check, the save succeeded (noisy).
- **Residue** - rule branches the heuristic record generator can't construct; handed to an LLM session to solve.
- **Org / tenant** - a Salesforce org, isolated by `organization_id`. A real `org_id` is now strictly required everywhere: the old `org_id=None` → `_global` fallback (single-org service-JWT mode) has been retired; a falsy `org_id` raises at the cache boundary and at `get_org_auth`.

## Companion repos

This is the Quopilot **backend** (Flask). It pairs with `../DepletedUranium`, the Chrome extension that scrapes Salesforce Lightning pages and calls these endpoints. Many backend changes (response shape, new error fields, new `cause` tags, new `source` tags) require corresponding renderer updates in `DepletedUranium/src/content/overlay-renderer.js` and styles in `DepletedUranium/src/styles/overlay.css`. When in doubt, grep both repos.

## Commands

```bash
# Run the server (Flask, debug mode, port 5001)
.venv/bin/python -m quopilot

# Install dev tooling (ruff + mypy)
.venv/bin/pip install -e ".[dev]"

# Lint + type-check (same as CI)
.venv/bin/ruff check .
.venv/bin/mypy quopilot/

# Run all tests. The `-t .` matters: it imports modules as `tests.<name>` so
# tests/__init__.py runs and seeds the placeholder env config.py requires.
# A bare `discover tests` sets top_level_dir=tests, skips that, and every test
# errors with "Required environment variable SF_CLIENT_ID is not set".
.venv/bin/python -m unittest discover -s tests -t . -v

# Run a single test file / class / method
.venv/bin/python -m unittest tests.test_formula -v
.venv/bin/python -m unittest tests.test_formula.NullSemanticsTests
.venv/bin/python -m unittest tests.test_formula.TypeAwareNullValueTests.test_both_branches_fire_in_same_record
.venv/bin/python -m unittest tests.test_pricing -v

# LLM-explanation eval, hermetic golden subset (CI runs this after mypy, with
# --no-report added). No network, no credentials, sub-second. It asserts the
# CHECKERS still work — see tools/eval/README.md.
.venv/bin/python -m tools.eval.runner --dataset golden --checks-only --mode score-logged

# Force-resync from Salesforce (bypasses TTL). sync-validation-rules also
# refreshes field_metadata + field_types in the same call.
curl -X POST 'http://localhost:5001/api/sync-validation-rules?objectType=SBQQ__Quote__c'
curl -X POST 'http://localhost:5001/api/sync-product-rules'
curl -X POST 'http://localhost:5001/api/sync-pricing-rules'

# The rep-facing counterpart: resync THIS org's validation rules + field
# metadata. Takes no arguments (org comes from the token) and is rate-limited to
# once per RULE_POLL_INTERVAL per org.
curl -X POST -H "Authorization: Bearer $SESSION_TOKEN" \
  http://localhost:5001/api/resync

# Wipe the in-process eval/prior caches (diagnostic; does NOT clear
# field_metadata/field_types/validation_rules in Redis or Mongo).
# Auth: Authorization: Bearer $WEBHOOK_SECRET.
curl -X POST -H "Authorization: Bearer $WEBHOOK_SECRET" \
  http://localhost:5001/api/admin/cache-clear

# Operational: warm each active org's cache namespace (dry-run by default;
# --apply to act). Syncs each org under its OWN identity. See the
# fail-loud/false-negative gotcha below.
.venv/bin/python -m quopilot.reseed          # dry-run: list target orgs
.venv/bin/python -m quopilot.reseed --apply  # actually sync each org's namespace

# Observability
docker compose up -d   # Prometheus on :9090, Grafana on :3000
```

There is **no autoformatter**; match the surrounding style. CI runs `ruff check .` then `mypy quopilot/` then the hermetic eval golden subset then the unittest suite (`.github/workflows/tests.yml`) - run all four locally before pushing. Ruff is intentionally conservative today (`select = ["F", "I"]`: pyflakes + import sort only).

For the offline conformance/convergence harnesses (`tools/sweep`, `tools/replay`, `tools/triage`) see **End-to-end & conformance testing** below; for `tools/eval` see **LLM explanation eval** below.

## Architecture

### Two-phase: sync vs. request-time

Sync (rules/validation.py, rules/product.py, rules/pricing.py) hits Salesforce via the Tooling/REST APIs and writes to `storage/cache.py`. Request-time code (process_payload, process_health_payload, process_pricing_payload) reads only from cache. **Don't add Salesforce round-trips to the hot path** without an explicit reason — the design assumes O(0) SF calls per `/api/explain`. Exceptions: `_attach_persisted_state` and the cascade module both fetch persisted record state because PRIORVALUE/ISCHANGED and CPQ side effects can't be derived from the page payload.

### Endpoints (server/ blueprints)

`server.py` is now a package: `server/__init__.py:create_app()` registers one thin blueprint per domain (explain, sync, feedback, auth, webhooks, admin, admin_dashboard, system). Blueprints handle routing/sanitization/auth only and delegate all logic to `rules/`, `storage/`, `salesforce/`, `jira.py`, `subscription.py`. The product surface is `POST /api/explain` (+ `quote-health`, `explain-product-error`, `explain-pricing`); the rest are sync, feedback/escalation, OAuth, webhook, admin-dashboard, and `/metrics`.

**The HTTP layer has its own deep-dive skill** — see `quopilot/server/SKILL.md` (the app factory + CORS/Private-Network-Access ordering trap, the cross-cutting request helpers in `deps.py` — `_resolve_org_id` / `_check_subscription` / lazy warmup, the four auth models, the full route table with per-endpoint contracts, the OAuth sandbox-vs-prod endpoint-pinning invariant, and feature-flag 404 gating). Read it before adding/changing an endpoint or touching auth, org resolution, or warmup.

#### `POST /api/resync` - user-initiated "resync now" (rate-limited)

The manual escape hatch for the **rule-freshness gap**: ValidationRule is metadata, so an admin editing a rule in the Setup UI produces no push event.
The cache is otherwise refreshed only by TTL expiry, `/api/webhook/rule-change`, or the background watcher - which **does not run by default** (`start_watcher()` is commented out in `__main__.py`).
A rep who just had an admin fix a rule can force the refresh instead of waiting out the TTL.
Lives in `server/sync.py` alongside the ops `sync-*` routes; the DepletedUranium button is a separate PR implementing this contract.

- **Auth: the standard bearer gate only** - any logged-in user, **no admin flag** and no subscription gate. The org is the caller's own verified `g.org_id`.
- **No client input at all.** Any request body is ignored, so there is nothing to sanitize and no way to aim it at another tenant. `OPTIONS` → 204.
- **Scope: validation rules + field metadata only.** Both facets are synced for every object type in the **union** of `cache.get_cached_object_types(org_id)` and `config.SYNC_OBJECT_TYPES` (sorted, so `synced_objects` is deterministic). A union rather than a "cached else default" fallback because an empty cached set does **not** imply a cold org: that call reads the `field_metadata` facet, which also comes back empty once `CACHE_TTL` (default 3600s) expires it and on a worker degraded to its empty in-process backend during a Redis outage - so `or` would silently narrow an org whose rules live on `SBQQ__QuoteLine__c` down to `["Account"]` and still report `synced`, which is exactly the silent-partial-refresh this endpoint's fail-loud rule forbids. Product/pricing rules stay on their own ops endpoints.
- **Rate limit: once per `RULE_POLL_INTERVAL` seconds, per org.** The two are deliberately the same knob - a manual resync exists to close the window before the next scheduled poll, so "you may resync again once a poll would have run anyway" is the natural limit. `RULE_POLL_INTERVAL=0` means *watcher disabled*, NOT *no rate limit*: a non-positive/unparseable value falls back to 300s rather than leaving the endpoint unlimited.

Responses - every one carries `next_available_in` (seconds until the next resync is allowed) so the extension can render a countdown / disabled button:

| Status | Body |
|---|---|
| 200 | `{"status": "synced", "synced_objects": [...], "next_available_in": <window>}` |
| 429 | `{"status": "rate_limited", "next_available_in": <seconds remaining>}` |
| 200 | `{"status": "sync_failed", "synced_objects": [...], "failed_objects": [...], "next_available_in": <window> if anything synced, else <= 30}` |

**Refreshing SOMETHING arms the FULL window; only a TOTAL failure gets the short one.**
The slot is claimed up front (so two workers can't both sync).
A resync that refreshed at least one object type - a clean success, and equally a **partial** refresh - simply keeps that already-armed full window.
Only a **total** failure, where nothing was refreshed at all, releases the slot and immediately **re-arms a short failure cooldown** instead - `_RESYNC_FAILURE_COOLDOWN` (30s), capped at the window.
That keeps both halves honest: a total failure is most likely transient (creds, network, an SF blip), so it must not lock the rep out for a full window, while an org that fails **deterministically** (revoked refresh token, missing FLS grant) still can't turn the button into an unthrottled Tooling-API hammer.
The partial case is deliberately NOT on the short cooldown: its usual shape is the org-without-CPQ one below, which fails the same way forever, so a permanent 30s cooldown would be a ~10x increase in Salesforce traffic for an org whose rules **did** refresh.
Mirroring the fail-loud spirit elsewhere in the codebase, a partial or failed refresh is still reported as `sync_failed`, never as `synced` - only the cooldown length differs.
An **empty** object set is a total failure too: nothing was refreshed, so it reports `sync_failed` with the short cooldown rather than a `synced` that did nothing.
Both `sync_failed` exits go through the single `_sync_failed_response` helper, which owns that cooldown choice, so the hard-failure and partial paths cannot drift in shape or in semantics.

**A per-object failure does NOT abort the resync.** Every object type in the set is attempted, and `failed_objects` names the ones that couldn't be refreshed.
This matters *because* the set is a union: it can now contain a deployment-wide `SYNC_OBJECT_TYPES` entry that a given org simply cannot query (CPQ not installed, the connected-app user lacking read on `Opportunity`), which under an abort-on-first-raise loop would make that org's resync a **permanent** `sync_failed`.
The `sorted()` ordering compounds it - with `SYNC_OBJECT_TYPES=Account,SBQQ__Quote__c,Opportunity` a failure on `Opportunity` would abort before `SBQQ__Quote__c`, so the object the rep pressed the button for is never refreshed even though it was perfectly syncable.
Same posture as `deps._do_warmup_sync`, which swallows a per-object failure at WARNING because one cold object's failure must not stop warming the others.
Any failure still yields `sync_failed`, so continuing past one costs no honesty - it keeps the full window rather than the short one precisely because this shape is permanent.
The short-cooldown re-arm (total failures only) is **best-effort**, so that response's `next_available_in` is an estimate rather than a guarantee: see the cooldown-store note below. If the cooldown store itself raises during the re-arm the endpoint stays **fail-open** and reports `next_available_in: 0` rather than 500ing.

**A resync also purges this org's entries from the in-process eval cache** (`validation.purge_org_eval_cache`, called from `server/sync.py`; the key layout lives with the cache itself so a second module can't drift into a silent no-op). The purge runs in a `finally` around the sync loop, so it also covers a resync that refreshed object A and then failed on object B - A's cached ruleset was already replaced, and purging after a failure costs nothing worse than one extra re-evaluation. `validation._eval_cache` is keyed `(org_id, object_type, record_fingerprint)` with a 60s TTL and **no rule-version component**, so without the purge the rep's very next action - re-saving the same unchanged quote - replays the pre-resync answer and the button looks broken. `_prior_cache` is deliberately left alone (it caches persisted SF field *values*, which a rule resync doesn't invalidate). The purge is **this worker only**: under gunicorn `--workers 2` the other worker's process-local Redis L1 (`_L1_TTL` 300s) still serves the pre-resync ruleset for up to 5 minutes. That residual is known and out of scope here - cross-worker invalidation (pub/sub or a rule-version marker) belongs to the freshness/watcher work.

**The cooldown marker is a shared store, and losing it is non-fatal.** `storage/cache.py:acquire_cooldown` / `release_cooldown` claim a per-org, TTL-bounded slot via Redis `SET <ns>:cooldown:resync <ts> NX EX <window>` - atomic, and namespaced per org exactly like every other cache key (`_ns` raises on a falsy org). It reuses the same `_try_redis` degrade-to-memory machinery as the rest of the cache, so a Redis outage downgrades a cross-worker limit to a per-worker one instead of failing the request; `release_cooldown` attempts **both** stores, because Redis may have recovered between the acquire and the release. The Redis half of that release is **best-effort**: the delete also goes through `_try_redis`, which skips Redis entirely while it is marked down (the 30s re-probe window) and swallows a failed delete - so a marker written to a healthy Redis and released during an outage (plausible, since the same outage is what failed the sync) survives its full TTL. The in-process marker is always cleared and re-armed, but a total failure's `next_available_in` is therefore a best-effort estimate: a prompt retry can still come back 429 with a longer wait than advertised. On top of that the endpoint **fails open** if the rate-limit store raises at all: an extra SF sync is a far better outcome than a 500 on the button that exists to unblock people. The two fail-open paths advertise different countdowns, and deliberately so: when the **acquire** raises, no marker was armed but the success response still reports the **full window** (conservative - the extension over-throttles itself rather than hammering Salesforce on every press), whereas `next_available_in: 0` is specifically the case where the post-failure cooldown **re-arm** could not be written.

**Seam for the watcher PR:** when the background rule-change watcher is eventually enabled, a scheduled poll should also arm/reset this same marker (`acquire_cooldown("resync", org_id, window)`), so "the cooldown resets after every scheduled poll" holds literally. Today the marker is set by a manual resync only - the full window whenever at least one object type was refreshed, a short failure cooldown when none was.

### Request pipeline (rules/validation.py)

`process_payload` is the `/api/explain` endpoint; `process_health_payload` is the proactive `/api/quote-health` check; `report_save_completed` (`/api/save-completed`) closes the false-positive feedback loop. Both eval endpoints share the `_load_eval_context` prologue - load the rules FIRST (so the lazy sync populates the field indexes), then build the evaluation context via `_prepare_evaluation_context` (label map + field_types, payload→record with label→API mirroring, persisted-state + `$`-globals hydration), then decide degraded - and then resolve errors three-tier (eval cache → message-index → full scan), merge cascades, filter by SF text, log disagreements, mark unfixable, render, and emit metrics/events.

**This pipeline has its own deep-dive skill** — see `quopilot/rules/SKILL.md` (full call graph, the three in-process caches, hydration/unfixable tagging, the FN/FP disagreement machinery, the `_record_fingerprint` skip-set rules, and the cold-cache ordering trap). Read it before editing `validation.py`, the explain/health endpoints, or the eval/prior/health caches.

#### `/api/quote-health` streaming contract (frozen — the extension implements against this)

`POST /api/quote-health` supports an **opt-in NDJSON streaming mode** that surfaces its work live. This is the frozen wire contract; the DepletedUranium extension consumes it in a separate PR.

- **Opt-in is per-request via the `Accept` header** — there is NO config flag. `quote_health()` sets `wants_stream = "application/x-ndjson" in (request.headers.get("Accept") or "")`. When false (the default for every existing client), the endpoint returns today's single-JSON response **byte-for-byte unchanged** (`jsonify(process_health_payload(...))`, same try/except → 500). Backward compatibility is guaranteed.
- **Format:** newline-delimited JSON, `Content-Type: application/x-ndjson`, chunked (no `Content-Length`), UTF-8, one complete JSON object per `\n`-terminated line. The streamed `Response` carries `X-Accel-Buffering: no` + `Cache-Control: no-cache` (and the usual CORS/PNA headers). All the shared gates (feature-flag 404, JSON presence, sanitization, `_resolve_org_id`, `_check_subscription`, `_resolve_sf_user_id`, and the `before_request` auth gate) apply to both modes — a no-org / no-bearer request still 401s, a disabled feature still 404s.
- **Events** (discriminated by an `"event"` key):
  - `{"event":"phase","phase":"syncing"}` — 0 or 1 per request, emitted **IFF a real Salesforce rule/metadata sync will run** (a cold or stale namespace). Never on a warm request. Decided by the pure cache-read predicate `_health_will_sync` (reads the cache only; the actual sync still happens exactly once, inside `_load_health_context`).
  - `{"event":"phase","phase":"evaluating"}` — 0 or 1, emitted before evaluation. Absent on every short-circuit path (no objectType, no org, degraded-before-eval).
  - `{"event":"result", ...}` — **EXACTLY 1, always the LAST line.** It is the dict `process_health_payload` / `_degraded_health_result` returns, with an added `"event":"result"` key; `evaluation_status` / `status` / `failing` / `at_risk` / `degraded_reason` / `object_type` / `unchecked_rules` keep today's exact shape and meaning. The `result` event minus its `event` key **equals** `process_health_payload(...)` for the same input (streaming and non-streaming share the same eval helpers — `_load_health_context` + `_evaluate_health` — so they can never diverge).
- **Valid sequences:** warm → `evaluating, result`; cold + sync-ok → `syncing, evaluating, result`; cold + sync-fail/empty → `syncing, result` (degraded, no `evaluating`); no-objectType / no-org → `result` only.
- **Fail-loud invariant:** every request ends with **exactly one** `result`. A degraded/error outcome is a `result` with `evaluation_status:"degraded"`, never a silent all-clear. The generator (`stream_health_payload`) wraps its whole body so an unexpected exception still yields a terminal degraded `result` (reason `sync_failed`) rather than a mid-stream 500 once bytes are on the wire.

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

Every public function **requires** a real `org_id` (no default); this becomes a Redis key prefix or Mongo filter. A falsy `org_id` **raises** at the boundary (`_ns`) - the `_global` fallback (single-org service-JWT mode) has been retired, so no request can silently read the wrong (or an empty) namespace. When you add a new cache key, follow the same pattern: namespace, L1 in front (Redis only), explicit eviction in the corresponding `store_*` call.

Public cache facets:
- `validation_rules`, `rule_message_index`, `prior_field_index`, `formula_field_index` — populated by `sync_validation_rules`
- `field_metadata` (label → API name) + `field_types` (API name → Describe type) — populated by `sync_field_metadata`, both fetched in the same Describe call
- `product_rules`, `pricing_rules`
- `llm_explanation` — L2 behind formula.py's in-process `_llm_cache` (L1). Keyed by rule + branch + redacted record shape, namespaced per org.
- `explanation_feedback` — append-only (storage/feedback.py); drives the "promote LLM to deterministic" workflow.
- `cooldown:<name>` (`acquire_cooldown` / `release_cooldown`) - **not** a value cache and deliberately outside the convention above: a per-org, TTL-bounded rate-limit marker claimed atomically (`SET ... NX EX`), so it has **no L1** (an L1 would break the atomic claim across workers) and no `store_*` eviction. Sole user today is `POST /api/resync` - see its contract above.

### Per-rule field indexes

At sync time, every rule's formula AST is parsed and two index sets are computed and cached alongside the rules:
- `prior_field_index` — fields used in PRIORVALUE/ISCHANGED (drives `_prior` hydration)
- `formula_field_index` — every field referenced by any rule's formula (drives off-layout hydration)

Request-time hydration (`_attach_persisted_state`) fetches the union of these sets via REST and attaches them to the record. Errors that depend on a hydrated (off-layout) field are tagged `unfixable: true` because the user can't change a field they can't see.

### CPQ cascade simulation (rules/cascades.py)

CPQ's managed-package before-triggers mutate sibling records on quote save. The most important case: setting `SBQQ__Primary__c = true` causes CPQ to set Primary=false on the existing primary sibling, and a validation rule with `PRIORVALUE/ISCHANGED(Primary)` fires on *that* sibling. Our per-record evaluator never sees the sibling, so the error looks unexplainable.

`evaluate_cascades` simulates the side effect: query for the sibling primary, hydrate its `formula_field_index ∪ prior_field_index`, set Primary=false + `_prior['SBQQ__Primary__c']=true`, and run the same evaluator against it. Errors are tagged with `cause`, `affected_record_id`, `affected_record_name` so the renderer surfaces them as side effects, not direct errors. This module never raises — failures log at WARNING and return `[]`.

When the SF page scraper hands us the Opportunity's display name instead of its Id, `_resolve_opportunity_id` REST-fallback fetches the canonical Id.

### Formula evaluator (rules/formula/ package)

`rules/formula` was split from a single `formula.py` into a package; `formula/__init__.py` re-exports the old public API verbatim (using the `name as name` alias form so ruff treats them as explicit re-exports), so existing `from quopilot.rules.formula import …` imports still work. Submodule map: `tokenizer.py` (lexer + GLOBAL_REF) → `ast.py` (node classes + extract_/flatten_ walkers) → `parser.py` (precedence-climbing) → `evaluator.py` (`_TEXT_TYPES`, 3VL helpers, `evaluate`, `_to_num`, `_values_equivalent`) → `describer.py` (`describe_*`, `_fix_for_condition`) → `branches.py` (`get_validation_error_details`, `get_at_risk_details`) → `llm.py` (Haiku fallback + L1 cache) → `github.py` (Tooling/GitHub rule fetch).

**The engine has its own deep-dive skill** — see `quopilot/rules/formula/SKILL.md` (3VL logic, the value-coercion helpers, the interdependent null-semantics quirks, percent scaling, change detection, the describe/fix heuristics, the LLM fallback + L1/L2 cache, and how to add a function). Read it before touching the evaluator, describer, or LLM fallback. The summary below is the orientation; the skill is the detail.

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
- **L1** — `_llm_cache` in `formula/llm.py`, in-process dict, never evicted. Skips the network call when the same (rule, branch, redacted record) is re-asked within the process lifetime.
- **L2** — `cache.load_llm_explanation` / `store_llm_explanation`, namespaced per `org_id`. Survives process restarts and is shared across workers.

L1 lookups first; on miss, L2; on miss, Anthropic API. Both layers are evicted/overridden when the explanation is promoted to deterministic via `/api/feedback`.

**Known issue**: the LLM rewrites `branch.fixes` but `get_validation_error_details` builds `field.suggestion` independently from `_fix_for_condition`, so LLM-produced fixes don't currently match a field for clickable application in the renderer. The renderer falls through to text-only paragraph rendering for those.

### Multi-tenant flow

A user OAuths via `/api/auth/login` → `/api/auth/callback`; the refresh token is Fernet-encrypted at rest (`salesforce/token_crypto.py`, `v1:`-prefixed) and upserted into MongoDB keyed by `organization_id` (along with the login URL it was issued from — a sandbox token only re-exchanges against test.salesforce.com). Encryption happens in `_store_org_credentials`; decryption in `load_org_credentials` (so `auth.py` only ever sees plaintext). The key is `SF_TOKEN_ENC_KEY` (required in prod; comma-separated for MultiFernet rotation, newest first). Decryption is **strict/fail-closed**: a stored token without the `v1:` prefix, or a wrong/missing key against `v1:` ciphertext, raises rather than handing an unusable token to SF — there is no legacy-plaintext passthrough. Subsequent requests carry a **bearer session token** (see *Request authentication* below); the verified `org` claim resolves org → refresh token → fresh access token (cached ~1h55m in `salesforce/auth.py`; `get_org_auth` requires a real org). All cache keys are namespaced per org and a real `org_id` is mandatory (the `_global` fallback is retired). The org resolution, the subscription gate, and the lazy cold-cache warmup all live in `server/deps.py` and are documented in **`quopilot/server/SKILL.md`** — pass the resolved `org_id` into every cache and Salesforce call.

### Request authentication (session tokens)

Requests authenticate with a **server-issued, server-verified HS256 JWT session token** carried in `Authorization: Bearer <token>`, not the (spoofable) `X-Salesforce-Id` header.
The token is minted at `/api/auth/callback` - the only point where the server holds a Salesforce-verified identity - from the verified `(salesforce_id, organization_id)` and delivered to the extension in the callback's `postMessage` payload (`salesforce/session_token.py`, `server/auth.py`).
It is **stateless**: the HMAC key derives from `FLASK_SECRET_KEY` via a domain-separated HKDF (distinct from the OAuth-state-cookie key), so any gunicorn worker can verify a token any other minted - there is **no per-worker/shared-memory state in the auth path** (same invariant as the PKCE cookie).
Claims are `{sub: sf_user_id, org: organization_id, iat, exp, v}`; the token codec carries `org_id=None` / `sf_user_id=None` faithfully (it's a pure serializer), but the auth gate **rejects both**: a null-`org` token with 401 `no_org` (a real org is mandatory downstream) and a null-`sub` token with 401 `no_user` (`$User`/`$Profile` resolve the requesting rep off that claim, and `globals_hydrator` reads a falsy `sf_user_id` as "off the request path" and falls back to the org's credential holder - on a request that is someone else's identity, served under `evaluation_status: "ok"`). TTL is `SESSION_TTL_SECONDS` (12h default). `v` is a **dormant** forward-compat revocation epoch - v1 uses soft revocation only (short TTL + client drops token), no per-request Mongo epoch check.
A `before_request` gate in `create_app()` (`server/__init__.py:_authenticate`) verifies the bearer on every `/api/*` route (except the bootstrap allowlist: `/api/auth/{login,callback,refresh}`, the three `WEBHOOK_SECRET` routes, `/metrics`) and sets `g.sf_user_id`/`g.org_id`. `deps._resolve_org_id`/`_resolve_sf_user_id` now just return `g.org_id`/`g.sf_user_id`, so **every endpoint that routes through them is re-secured at once** - the identity is the token, not a client header. `/api/auth/me`, the `/api/admin/*` JSON routes (via `_require_admin(g.sf_user_id)`), and `/api/escalations` (IDOR closed - reads `g.sf_user_id`, no `?salesforce_id`) all read from `g`.
**Auth is token-only.** This is the first production release, so there are no legacy clients to keep compatible: the gate requires a valid bearer and 401s otherwise - there is **no** `X-Salesforce-Id` fallback, no `DUAL_ACCEPT`, and no transitional `/api/auth/token` upgrade endpoint (all removed). `POST /api/auth/refresh` reissues from a still-valid token (sliding window; expired → re-login). `/admin/dashboard` (server-rendered HTML, not under `/api/`) and its `/api/admin/*` data endpoints have a **deferred** auth story: the dashboard page still drives the data endpoints with the legacy header, which no longer authenticates, so the dashboard is non-functional until a first-party admin-login follow-up - it is **internal-only and must be network/edge-restricted** meanwhile (see `docs/deploy.md`). The `/api/admin/*` endpoints themselves stay correctly gated by the token gate + `is_admin`.

### CORS / Private Network Access

The CPQ Quote Line Editor lives in a `*.vf.force.com` Visualforce iframe (a *public* origin under Chrome's PNA policy), so the dev server's preflight must return `Access-Control-Allow-Private-Network: true`. There's a registration-order trap (our handler vs flask_cors's default `false`) in `server/__init__.py:create_app()` — the detail and the rest of the HTTP layer live in **`quopilot/server/SKILL.md`**.
CORS is locked to a **config-driven allowlist** (`config.CORS_ALLOWED_ORIGINS`): anchored regexes for `*.lightning.force.com` / `*.vf.force.com` / `*.visualforce.com` plus the pinned `chrome-extension://<id>` from `CORS_EXTENSION_ORIGIN` (dev-id default, swapped at deploy) - no `origins: "*"`. Because auth is **bearer, not cookies**, `Access-Control-Allow-Credentials` is intentionally left unset (`supports_credentials=False`); `allow_headers` is `Content-Type` + `Authorization` (auth is token-only, so `X-Salesforce-Id` is gone). The PNA `after_request` handler and its registration order are unchanged.

### $-reference hydration (rules/globals_hydrator.py)

**`SUPPORTED_GLOBALS` is the single source of truth for coverage, and it is FIELD-granular, not family-level.**
`{"User": None, "Setup": None, "Profile": frozenset({"Id", "Name"})}` - `None` means "every field of this family resolves" (there is a dynamic resolver behind it), a frozenset means the family is only partially supported and lists exactly which fields work.
The pure `unsupported_global_paths(dotted_paths)` reads it and returns the subset we cannot resolve: family-level for an unknown family, field-level inside a partially-supported one.
Field granularity is load-bearing - a family-level allowlist would call `$Profile.UserLicenseId` "supported" because `$Profile` is in the map, hand the evaluator a null, and reintroduce the exact silent miss this contract closes.
`None` means every **single field** of the family resolves, not every path shape: `_SINGLE_FIELD_FAMILIES` (`{"User"}`) additionally rejects a **dotted** field segment, because `$User` covers arbitrary fields via SOQL but not relationship traversal. `SELECT Manager.Email FROM User WHERE Id = '…'` is valid SOQL and Salesforce answers 200 with a **nested** `{"Manager": {"Email": …}}` record, so the flat `records[0].get("Manager.Email")` is `None` with `ok=True` - the one unresolvable path the fetch layer cannot report, hence a silent null unless the classifier excludes it. `$Setup` is deliberately not in that set (its paths are legitimately `$Setup.<Type>.<Field>`).

At sync time a per-object `global_ref_index` is built; `_prepare_evaluation_context` hydrates `record['_globals']` from it, parallel to `_attach_persisted_state`, and does nothing when the index is empty (fast path).
Hydration dispatches on the **supported** paths only, so an org referencing only unsupported paths makes **zero** Salesforce calls (and can't be mislabeled `globals_unavailable` by a fetch nothing needed).

**Identity: `$User` / `$Profile` resolve the REQUESTING REP, never the org's credential holder.**
`org_credentials` stores exactly ONE refresh token per `organization_id` (last OAuth wins), so `/services/oauth2/userinfo` describes whoever most recently logged in to that org.
Reading its `user_id` / `profile_id` / `user_type` claims as "the running user" hands every rep in the org someone else's identity - and if that someone is an admin, `$Profile.Name != "System Administrator"` resolves `False` for **everyone** and the rule fires for **no one**: a silent false negative, the exact direction this contract exists to kill.
So `attach_globals(record, org_id, object_type, sf_user_id=...)` takes the **verified** `g.sf_user_id`, threaded `_load_eval_context` → `_prepare_evaluation_context` → `attach_globals`, and into `cascades.evaluate_cascades(..., sf_user_id=...)` so the simulated sibling resolves the **same** rep (a bypass must not apply on one path and not the other).
UserInfo is still called, but **only** for `organization_id` - org-scoped and identity-independent - cached per **org** (`org_default`) and amortized across every rep.
Omitting `sf_user_id` falls back to the credential holder with a **WARN**; that is correct only off the request path (`tools/replay/verify_bypass.py`, which authenticates AS that user) and must never happen on a request.

- **`$User.<any field>`** (a single field - **not** a relationship path; see `_SINGLE_FIELD_FAMILIES` above) - **one** SOQL against `User` scoped to the requesting rep, per rep per token cycle: `Id`, `ProfileId`, `UserType` (`_BASE_USER_FIELDS`, the inputs the `$Setup` user/profile tiers and `$Profile` need) plus every other referenced field (`Email`, `ManagerId`, a custom field) folded into the **same** `SELECT`. A field first referenced later - a second object type's rules - is merged into the same cache entry by `_extend_user_fields`, so it costs at most one extra round-trip per token cycle. `OrganizationId` is not a `User` field; it comes from the per-org UserInfo cache, and only when the `$Setup` org-default tier actually needs it.
- **`$Setup.X__c.Field`** - three-tier SOQL on a hierarchical custom setting (user → profile → org-default, first non-null per field wins). A path that isn't 3 segments can't be caught by `unsupported_global_paths` (`Setup` maps to `None`, so every arity reads as supported), so `_hydrate_setup` reports `ok=False` for it rather than skipping it under a clean status - the other paths of the same request still resolve.
- **`$Profile.{Id, Name}`** - `Id` is free (it IS the `ProfileId` `$User` resolves), and free means **no call**: `_hydrate_profile` is entered only when `Name` is actually referenced, so an org referencing only `$Profile.Id` issues zero `Profile` queries and cannot be degraded `globals_unavailable` by an unreadable `Profile` object (which would also have served `None` for a value already in hand). `Name` is one SOQL against `Profile`, cached per `(org_id, profile_id)`; when that query fails, `Name` is `None` + `failed_families` names `Profile`, but `Id` is still answered correctly.
- **`$Permission` / `$CustomMetadata` are deliberately NOT implemented** and neither is the open set (`$Organization`, `$Label`, `$System`, `$Api`, `$Site`, `$RecordType`, ...). They fail loud instead - see the partial-coverage contract below. Whoever implements `$Permission` must resolve an **unassigned** custom permission to `False`, not `None`, or the null-poisoning bug comes straight back (same lesson as the `$Setup` checkbox).

**Unset-field semantics are type-aware (matching SF):** an unset `$Setup` **Checkbox / boolean-typed** field (no row at any tier) resolves to `False`, not `None` - SF stores an unset hierarchy checkbox as `false`, so a bypass gate `NOT($Setup.Bypass__c.Bypass_Validation__c)` with no Bypass row correctly evaluates `NOT(False) = True` and the rule **fires** (this closed a confirmed false negative where the old blanket-`None` null-poisoned the enclosing `AND` and the rule silently never fired). Every **other** unset type (text, number, currency, percent, date, ...) still stays `None`. The per-field Describe type is fetched once per `(org_id, setting_type)` and cached (`setup_field_types`, 300s TTL) via `_load_setting_field_types`, so there is no per-request Describe round-trip on the hot path.

**Failure mode is REPORTED, not silent** (this reversed the old "silent by design" note). `attach_globals` now returns `{'unsupported': [...], 'failed_families': [...]}` instead of `None` - it still never raises (one wrapper around the whole body; an unexpected exception reports `failed_families: ["unknown"]`).
A failed UserInfo/SOQL/Profile call still resolves the path to `None` and 3VL still propagates the null, but the family is named in `failed_families` and the response degrades with `globals_unavailable`.
The Describe case is narrowed rather than blanket-reported: only a field that actually resolved to `None` **while the Describe was unavailable** counts as a failure, because that is precisely when we can't tell an unset Checkbox from a genuine null. A field that came back null from a **successful** query is a real null and is not a failure - conflating the two is what made a transient SOQL error look like an intentional bypass.

Caches are in-process per worker: `user_globals` (per **org+sf_user_id**, ~1h55m TTL - the key MUST carry the rep, sharing one entry across reps IS the identity bug above), `org_default` (per org, ~1h55m - the org's own 18-char Id from UserInfo), `profile` (per org+profile_id, ~1h55m - keyed by profile rather than by rep on purpose, since two reps on the same profile should share it), `setup_values` and `setup_field_types` (per org+setting_type, 300s).
A failed base `$User` fetch is **never** written to `user_globals` - caching it would pin `ProfileId: None` for the full ~2h token cycle.

**`setup_values` is scoped on TWO dimensions - OWNER and FIELD - and both are load-bearing.** Get either wrong and the failure looks identical: a silent `None`, or a wrong `False` for a boolean whose row actually exists, under `evaluation_status: "ok"` because the fetch itself *succeeded*.

- **OWNER.** The key carries the three `SetupOwnerId`s (`(org_id, setting_type, (user_id, profile_id, org_default_id))`). Once `$User` resolves the **requesting rep**, those ids differ per rep, so an org-scoped key serves rep A's rows to rep B: `_resolve_tier` looks up B's own ids, finds nothing in A's rows, and falls through to the org default - a rep with a user-level `Bypass__c` row loses their bypass (false positive), and the mirror (org default `true`, the rep's own row `false`) is a silent false negative. This is exactly why the org-scoped key was sound *before* the identity fix and is not after: `user_id`/`profile_id` used to be the credential holder's, hence constant per org. `org_default_id` is in the key too - it is constant per org while UserInfo is healthy, but it is `None` when that fetch failed, and an entry queried **without** the org tier must not later be served as though it had one. The negative-cache key carries the same owners, so one rep's failure can't suppress another rep's fetch.
- **FIELD.** The entry records WHICH fields its rows were projected from, and a request for a field outside that set is a MISS. The key can't be per-field (that fragments one query per field), but serving rows that never carried the requested column reads the same way as a missing owner row. Reachable because hydration is driven by the per-**object-type** `global_ref_index`, so `SBQQ__Quote__c` and `SBQQ__QuoteLine__c` can reference different fields of the same `Bypass__c` setting inside one 300s window. The re-fetch asks for the **union**, so the field set only grows and the entry converges.

`setup_field_types` stays keyed `(org_id, setting_type)`: a Describe is object metadata, genuinely identity-independent.

**A failed fetch is negative-cached for 60s (`_negative_cache`, `_recently_failed` / `_record_failure`), covering all four fetchers** (UserInfo, `$User` SOQL, `$Profile`, `$Setup` rows + Describe).
A permanently-broken `$`-ref is realistic - a field the connected app lacks FLS on, a field that doesn't exist on `User` in that org - and it fails identically forever, so without a backoff it re-issues its `timeout=15` SOQL on **every** request, twice per `/api/explain` since `cascades.py` hydrates the sibling too. (A relationship-style path is **not** one of these: it succeeds and returns a nested record, which is why it is classified `unsupported` up front rather than left to fail.)
The backoff suppresses the **round-trip only**: the caller still gets `ok=False` and the response still degrades with `globals_unavailable`. 60s, not permanent, so a transient failure self-heals.

#### Partial coverage: `unsupported_global_ref` / `globals_unavailable` (fail loud, keep the findings)

`validation._partition_unevaluatable_rules(rules) -> (evaluatable, skipped)` is pure, runs per rule off each rule's sync-time `global_refs`, and is wired into the shared `_load_eval_context` prologue so both eval endpoints get it. **Only the evaluatable partition is passed into evaluation** (and the message-index shortcut inside `_load_or_evaluate_errors` is re-partitioned rather than trusted, since it's a separate cache facet; `cascades.py` inlines the same filter to avoid importing `validation` back into a module it imports).

**Excluding the rules is the load-bearing half, not the marker.** An unresolved `$`-path evaluates to `None` and 3VL then produces BOTH failure modes: `AND(NOT($Permission.X), Discount > 50)` collapses to `None` so the rule silently never fires (a green quote that should be red), while `$Profile.Name != "System Administrator"` collapses to a **definite `True`** so the rule fires for everyone, including the admins SF would exempt. An unevaluatable rule must produce **neither a fire nor a pass**.

Two new `degraded_reason` codes, and they must stay distinct (same argument that split `llm_status` into `failed` vs `no_api_key` - collapsing them makes the retry advice wrong):
- `unsupported_global_ref` - a rule references a `$`-path we never built. Permanent; the honest answer is "this rule wasn't checked".
- `globals_unavailable` - a **supported** family failed to hydrate. Transient; the honest answer is "retry". It **dominates** when both apply, for the same reason `sync_failed` dominates in `_degraded_reason`: the rules we DID evaluate saw nulls they shouldn't have, so the answer itself is untrustworthy. `unchecked_rules` is attached either way, so naming the retryable reason costs no information.

**These two are PARTIAL degradation and behave differently from the other four.** `_degraded_explain_result` / `_degraded_health_result` force `errors: []` / `failing: []` because there "degraded" means nothing was evaluated. Here the namespace loaded and most rules **were** evaluated, so `_apply_partial_degradation` stamps the markers onto the **normal** result dict and **keeps every error it did find** - discarding real findings to signal partial coverage would be a net trust loss, and the markers stay purely additive for a renderer that doesn't read them yet. Health additionally never reads `green`: `status` becomes `'red'` if anything is failing, else `'unknown'`.
`unchecked_rules` carries rule **names only** - org metadata already emitted in `error_events`; the `$`-paths and every field value stay out.
The `/api/quote-health` **streaming** contract is unaffected: both paths run the same `_load_health_context` / `_evaluate_health` (the markers are applied inside `_evaluate_health`), so they ride on the single terminal `result` event with **no new phase event**.
Companion renderer (`../DepletedUranium/src/content/overlay-renderer.js`) must learn to handle a `degraded` response that nonetheless carries errors, and render `unchecked_rules` as "N rule(s) couldn't be checked" - it rides with the pending `evaluation_status` renderer PR and does **not** block the backend.

**Cascades hydrate too.** `cascades.evaluate_cascades` calls `attach_globals(simulated, org_id, object_type, sf_user_id=...)` on the synthesized sibling before evaluating it - without it every `$`-reference on that path resolved to `None`, including the fully-supported families, so a bypass-wrapped rule could never be reported as a cascade. The `sf_user_id` is the **same** rep the main record hydrated under (both call sites in `validation.py` have it in scope): the sibling is evaluated by the same `$`-gated rules, so a different identity would let a bypass apply on one path and not the other. Cascades stay best-effort: the status is deliberately **not** propagated, so a hydration problem on the sibling can't flip the main response's markers.

**The FN diagnostic skips a deliberate exclusion.** `process_payload`'s `_log_evaluator_disagreement_diagnostic` call is gated on `_partial_degraded_reason(ctx) != unsupported_global_ref`. `disagreements` is a backlog of **engine** bugs (`tools/triage` drains it as such) and a `false_negative` there means "SF errored, we found nothing, and nobody knew"; a rule we deliberately declined to evaluate is neither silent (the response says `unsupported_global_ref` and names it in `unchecked_rules`) nor a bug. `globals_unavailable` is deliberately **not** suppressed - a hydration failure IS a real evaluator-side miss worth triaging - and it dominates in `_partial_degraded_reason`, so a request hitting both still logs. Every other case, including the empty-namespace fail-loud path, still logs.

### Subscription gating (subscription.py)

Every org gets a 14-day trial (`ensure_trial`, created at OAuth callback). `is_active` allows `status == "active"` or an unexpired trial; `_check_subscription` in `server/deps.py` returns a 403 `subscription_inactive` early-out used by the explain endpoints. `activate_org` (sales-led, via `/api/admin/activate-org`) flips an org to a full subscription. State lives in the `org_subscriptions` Mongo collection.

### Observability + append-only logs

Four fire-and-forget Mongo logs feed the admin dashboard, the disagreement-investigation workflow, and the formula-engine improvement backlog. All four use a small `ThreadPoolExecutor` so writes never block the request hot path; exceptions are logged at WARNING and swallowed; all are TTL-purged via a `timestamp` index.

- **`storage/events.py`** - every error returned by `/api/explain` and `/api/explain-product-error` (`{org_id, rule_name, object_type, kind, salesforce_user_id, record_id, error_message, timestamp}`). TTL 90d. Drives `/api/admin/top-rules|top-users|rule-timeseries|top-branches|branch-timeseries`.
Each entry in `branches[]` now also carries `source` (`'deterministic'|'llm'`, unknown values normalized to `None`), captured at the response site in `validation.py` so it survives the eval cache; `top_branches` exposes `llm_count`/`fallback_rate` from it - the EXACT per-`(rule, branch)` LLM-fallback rate, complementing the `llm_fallback_events` "why" log (which can miss eval-cache-hit re-evaluations). Rate only: the reason/description stays in that richer log.
- **`storage/feedback.py`** - thumbs on LLM-rendered branches, keyed `(org_id, rule_name, branch_index, salesforce_user_id)`. TTL 90d. Drives the LLM→deterministic promotion.
- **`storage/disagreements.py`** - SF/quopilot divergences. `false_negative` written from `validation._log_evaluator_disagreement_diagnostic`; `false_positive` written from `/api/save-completed` against the last health-check prediction. TTL 30d (debugging artifacts, not records). Consumed by `tools/triage`. The persisted `record_state` is redacted by `_redact_record` (always drops `_`-prefixed metadata + `attributes`, truncates kept strings to 200 chars) per `config.DISAGREEMENT_FIELD_REDACTION` (default `"rule-fields"` = redact-on): `"rule-fields"` keeps only the values of fields the involved rules reference (the caller passes that union as `allowlist_fields`; FN computes it from the candidate rules' parsed formulas, FP from `cache.load_formula_field_index ∪ load_prior_field_index`) and masks every other field to a name+shape token via the shared pure helper `quopilot/privacy.py:mask_record`; a comma-separated API-name list is a static allowlist; `"off"` is legacy truncate-only. `mask_record` also has a `denylist_patterns` mode reserved for the upcoming Jira/LLM egress redaction.
- **`storage/llm_fallbacks.py`** (`llm_fallback_events`) - where the DETERMINISTIC formula describer fell short, so the team can iterate on the engine.
Written from `describe_triggered_branches` (`rules/formula/llm.py`), one row per occurrence (**no dedup**, so a straight count reflects real LLM traffic and cost). TTL 90d (`config.LLM_FALLBACK_RETENTION_SECONDS`).

  **The trigger is "determinism was judged inadequate" (`_adequacy_reason(...) is not None`), NOT "the LLM succeeded".**
This is load-bearing - keying off `source == 'llm'` would hide the worst cases (no API key, Anthropic error, unparseable response), where the user sees weak deterministic text and we learn nothing. Don't regress it to an `if llm:` trigger.

  `_is_adequate` is now a thin boolean wrapper over `_adequacy_reason(description, branch_node, fixes) -> (reason, reason_detail, unsupported_functions)`, which returns the FIRST failing criterion in the original order.
Reason taxonomy: `unsupported_function` (branch uses an `_INADEQUATE_FUNCS` member - ISCHANGED/PRIORVALUE/NULLVALUE/the math family) | `too_deep` (AST depth > 2) | `leaked_term` (raw technical vocabulary such as `__c` survived into the text) | `missing_fix` (multi-condition branch, no actionable fix).
The scalar `feature` field carries the single most-salient construct (the primary function, or the leaked term; null for the shape-based reasons) so `GROUP BY feature` ranks what to teach the describer next.

  Doc: `{org_id, rule_name, branch_index, object_type, reason, reason_detail, unsupported_functions, feature, rejected_description, llm_status, llm_description, llm_fix, field_values, eval_capsule, salesforce_user_id, record_id, timestamp}`.
`rejected_description` is snapshotted BEFORE the LLM overwrites `description`. `llm_status` splits a `None` LLM result into `failed` (a key is configured, so the call really broke) vs `no_api_key` (feature simply off) - collapsing them would make the failure rate dishonest.
Identity (`rule_name`/`object_type`/`salesforce_user_id`/`record_id`) is threaded down from `validation.py` through `get_validation_error_details` -> `describe_triggered_branches` as keyword args defaulting to `None`, so the offline `tools/` harnesses and `cascades.py` are unaffected.

  **Privacy - tighter than `disagreements`:** only the values of the fields THIS branch references (`extract_fields(branch_node)`) are ever *collected*, then allowlist-masked via `config.LLM_FALLBACK_FIELD_REDACTION` (same three modes as `DISAGREEMENT_FIELD_REDACTION`).
The branch-scope narrowing is structural, not a masking mode: even with `"off"`, off-branch scraped fields (customer name/email/address, unrelated custom fields) are absent from the doc entirely, not merely redacted.
The text fields describe the RULE, not the customer, and are truncated to 500 chars.

  **`eval_capsule` (schema_version 1) is the replay half of the row.** `field_values` alone cannot reproduce the evaluation: `_redact_fields` drops every underscore-prefixed key, so `_prior` (the entire basis of ISCHANGED/PRIORVALUE) and `_field_types` (which gate the type-aware NULLVALUE/ISNULL and percent-scaling paths) never reached the doc, and `is_new` was never recorded at all - and PRIORVALUE/ISCHANGED are among the most common `unsupported_function` values, so the LARGEST stratum of this log was also the least replayable.
`{is_new, prior, field_types, schema_version}`: `prior` is narrowed to the branch's fields and passes through the **same** mask as `field_values` (the shared `_mask` helper - keep them from drifting, or the capsule becomes a way to read around the configured redaction), and `field_types` carries Describe **schema** names (`"Currency"`, `"Percent"`), not customer data.
`is_new` is threaded down from `describe_triggered_branches`. Same fire-and-forget writer, same TTL, same call-site try/except. Consumed by `tools/eval` (below).

  The write is wrapped in its own `try/except` at the call site (same discipline as cascades): an observability failure must never alter or block the branch list returned to the user.
`ensure_llm_fallback_indexes()` is wired into BOTH `__main__.py` and `wsgi.py`.

  **Read surface - the "Where determinism is weak" backlog.** Three read-only aggregations in `storage/llm_fallbacks.py` (all org-scoped + `days`-windowed, mirroring `events.py:top_branches`) turn the raw log into a ranked engine backlog, exposed as three admin endpoints that copy the `admin_top_branches` shape (`GET`+`OPTIONS`, `OPTIONS`→204, `_require_admin(g.sf_user_id)`, `?days=`) and render as a dashboard panel on `/admin/dashboard`:
  - `top_fallback_branches` → `GET /api/admin/top-fallback-branches` - groups by `(rule_name, branch_index)`, the same stable identity contract as `events.top_branches` (never by description - LLM rewrites vary run to run). Returns `count`, `unique_users`, `last_seen`, a `reasons` distribution with exact per-reason counts plus the dominant `top_reason`, and the display-only `rejected_description` / `llm_status` / `llm_description` samples. THIS is the primary view: each row is a branch the describer keeps failing on, with the rejected text and a sample LLM rewrite to aim the deterministic fix at. The pipeline groups twice - by `(rule, branch, reason)` for exact counts, then by `(rule, branch)` to roll up - and `$reduce`/`$setUnion`s the per-reason user sets back into one set for `unique_users`; the `reasons` array is ranked in Python rather than with `$sortArray` to stay portable across Mongo versions.
  - `top_fallback_reasons` → `GET /api/admin/top-fallback-reasons` - groups by `reason`; ranks the CATEGORIES of weakness (is the backlog mostly `unsupported_function`, or mostly `too_deep`?).
  - `top_fallback_features` → `GET /api/admin/top-fallback-features` - `$unwind`s `unsupported_functions` (the full matched set, not the scalar `feature`, so a branch using both PRIORVALUE and ISCHANGED counts toward both) and groups by function. The most directly actionable list - "PRIORVALUE 120, ISCHANGED 90" reads as the backlog in priority order. Rows whose reason isn't function-related drop out at the `$unwind` by design; they belong in `top_fallback_reasons`.

  **The dashboard's Rate column is optional and must degrade silently.** The panel ranks on raw fallback VOLUME from `llm_fallback_events`, which is fully sufficient on its own. It additionally joins `error_events.top_branches` by `(rule_name, branch_index)` to show a per-branch fallback RATE - but only when those rows actually carry a numeric `fallback_rate` field (added separately on the `error_events` side). When the field is absent the join map comes back empty, the Rate column is hidden entirely, and the panel still renders - a missing rate must never error or blank the table. The `top-branches` fetch is independently try/caught for the same reason.

`metrics.py` defines the Prometheus counters/histograms (`quopilot_rule_triggers_total`, `quopilot_escalations_total`, `quopilot_explain_duration_seconds`, `quopilot_sync_duration_seconds`); `/metrics` exposes them.

### Jira escalation field scoping (privacy)

A Jira ticket body persists at **Atlassian indefinitely** (outside every Quopilot TTL), so `jira.py:_build_description`'s "Field Values at Time of Error" table ships **only the fired rule's referenced field values** and drops every other scraped field (customer name, addresses, contact email, unrelated custom fields) entirely - not even as a name.
Rationale: CPQ validation errors fire on the rep's **unsaved, in-progress page edits**, so the triggering values live only in the scraped page data at that moment - they are NOT in the saved SF record and a triager can't recover them by opening the record - yet the rest of the scraped bulk is pure PII with no triage value.
The fired rule's referenced fields are resolved from cache exactly like the disagreement path: `cache.load_validation_rules(object_type, org_id)` → match by name → `parse_formula` → `extract_fields ∪ extract_prior_value_fields` (`jira.py:_resolve_rule_field_apis`), then reconciled against the scraped `{label, value}` pairs via the cached label→API map (`cache.load_field_metadata`) in the pure `_filter_fields_by_allowlist`.
`create_jira_ticket` now takes `object_type` (threaded from the `/api/report-error` payload via `server/feedback.py`); `record_id`, `rule`, and the SF `error_message` are always kept.
**Privacy-safe fallback**: when the rule's fields can't be resolved (no `object_type`, rule/formula not cached, unparseable formula) or none of them were scraped, the table is **omitted entirely** (record_id + rule + error only) and logged - never a fallback to shipping all scraped fields.
Note the companion extension (`DepletedUranium`) must include `objectType` in the `/api/report-error` body for the table to populate; until it does, the backend fails safe by omitting the table.

### Rule-change watcher (rules/watcher.py)

ValidationRule is metadata and can't fire Flows/Outbound Messaging, so cache freshness relies on polling: a background thread queries the Tooling API for `LastModifiedDate` changes per org every `RULE_POLL_INTERVAL` seconds (default 300; `0` disables), intersects changed objects with what's cached, and re-syncs only those. **Currently not started** - `start_watcher()` is commented out in `__main__.py`; cache freshness in practice comes from the `/api/webhook/rule-change` endpoint, TTL expiry, and manual sync - including the rep-facing `POST /api/resync`, whose rate-limit window is this same `RULE_POLL_INTERVAL`. **When the watcher is enabled, a scheduled poll should also arm/reset the `resync` cooldown marker** (`cache.acquire_cooldown("resync", org_id, window)`) so the two stay coupled rather than letting a poll and a manual resync double-sync the same org.

### End-to-end & conformance testing

The product's correctness *is* "does our evaluator match Salesforce?", so the real end-to-end tests live in `tools/` and use **Salesforce itself as the oracle**. They need a dev org (and `sf` CLI / network), are gitignored in their results dirs, and are not part of the unittest suite or CI. Three layers, each covering what the others can't:

- **`tools/sweep`** - *formula conformance.* A throwaway `QATest__c` object carries one formula field per function under test; SF evaluates them, we evaluate the same formula in-process, and disagreements are reported (and optionally auto-appended as failing-first regression tests to `tests/test_formula.py`). Oracle = SF formula fields, no save/rule-install needed. Verdicts: agree / disagree (candidate bug) / gap (function unimplemented) / sf_error (bad test spec). `.venv/bin/python -m tools.sweep.runner --org devhub` (use `--dry-run` for a harness-only smoke test).
  - **Cannot cover**: PRIORVALUE / ISCHANGED / ISNEW (formula fields have no prior-value context) or Apex.
- **`tools/replay`** - *composed-rule convergence.* For each real ValidationRule, generate a record that exercises a branch, **save it to a throwaway Quote in the dev org** (the save evaluates all active rules and returns the fired set = ground truth), run the same record through quopilot in-process, and diff. Change-detection branches use a two-save dance (clean baseline persists the prior, the observed save trips ISCHANGED/PRIORVALUE). Hard branches the heuristic can't construct ("residue") are handed to an LLM session via the **MCP server** (`.mcp.json`, `tools/replay/mcp_server.py`). `.venv/bin/python -m tools.replay.runner [--generate]`.
  - **Cannot cover**: objects other than `SBQQ__Quote__c` (without extending `config.OBJECT_TYPE`), and ISNEW()-gated branches (replay always uses an existing record).
- **`tools/triage`** - *diagnose logged disagreements.* Drains the untriaged backlog in `storage/disagreements`: re-evaluates quopilot (auto-closes if a fix already landed), guards change-detection cases that can't be reproduced from a redacted record, pattern-matches known bug classes (`patterns.py`), and only then escalates to an LLM (Sonnet 4.6) for a proposed root cause + fix. **Diagnosis only** - never writes tests or re-saves to SF. `.venv/bin/python -m tools.triage.runner`.

### LLM explanation eval (`tools/eval/`)

A **fourth** offline harness, but with a different oracle: not Salesforce, **our own rule engine**.
The most important question about an LLM explanation - *"if the rep does what the fix says, does the rule stop firing?"* - is a programmatic assertion, because we can apply the proposed field change to the record and re-evaluate.
So is *"did it invent a field?"*, *"did it leak `__c`?"* and *"is it shaped like a why plus a fix?"*.
That deterministic layer carries ~90% of the signal at zero marginal cost, and it is **all that is built**.

**Four checks** (`checks/`), all in-process - no SF, no Mongo, no Anthropic:
`fix_verify.py` (C1: parse the fix into a field edit, apply, re-evaluate), `grounded.py` (C2: invented field / invented value), `lint.py` (C3: formula vocabulary, Salesforce Ids, PII patterns), `shape.py` (C4: why + imperative fix, length bounds, no markdown).

- **C1 has three tiers.** Tier A is an anchored grammar over `describer._fix_for_condition`'s **closed** set of sentence shapes (the LLM prompt feeds that text in, so LLM fixes frequently echo it). **Tier B (LLM structured extraction) is deliberately NOT built** - it needs an Anthropic call, which would break the `--checks-only` zero-network promise that lets the golden subset gate CI; `parse_fix` is the seam. **Tier C = `fix_unparseable`, its own bucket**, excluded from `fix_verified_rate`'s denominator - never a silent pass and never a fail, the same discipline `tools/sweep` applies to GAP/SF_ERROR. Folding it either way would let a phrasing regression launder itself into a correctness number.
- **The oracle is self-referential and the docs say so.** The engine that decided the rule fired is the engine that decides the fix resolves it. A **failed** verification is unambiguously bad; a **passed** one is "consistent with our model of Salesforce". Cross-checking a `fix_verified` sample through `tools/replay` (real dev-org save) is the mitigation and stays manual.
- **`engine.py` is READ-ONLY on the AST** (`parse_formula` is `lru_cache`-shared process-wide). Fixes land on a `copy.deepcopy` of the **record**; `_prior` is deliberately left alone, because an ISCHANGED-driven branch being hard to fix is a real property worth measuring.

**Dataset.** `extract.py` turns `llm_fallback_events` into an immutable `dataset/v{N}/` (`cases.jsonl` 80% + `holdout.jsonl` 20% + `manifest.json`; seeded shuffle so a case can't drift across the split). The rule's **formula is stored in the case**, so a dataset survives the org editing the rule. Privacy: values arrive already branch-scoped, extraction narrows to branch fields then re-applies `privacy.mask_record`, and `org_id`/`salesforce_user_id`/`record_id` are dropped - `dataset.assert_clean` enforces that on **write and read**. Extracted versions are **gitignored** (`.gitignore` ignores `tools/eval/dataset/*` and re-includes only `golden/`), so a new version is private by default. Rows predating `eval_capsule` get a narrow derived prior, are tagged `capsule: "reconstructed"`, and their verdicts are reported **separately, never blended into the headline**. A case that doesn't reproduce its own fire is a **dataset defect**, dropped at extraction.

**The golden CI gate.** `dataset/golden/` is ~40 committed synthetic PII-free cases, each with an `expect` block pinning what the checkers must conclude. `python -m tools.eval.runner --dataset golden --checks-only --mode score-logged` runs in CI **after `mypy`** - sub-second, no network, no credentials. It asserts **the checkers still work**, not that the model is good: its quality metrics are informational (`gates_apply: false` in the manifest), since a fixture full of deliberately bad explanations makes a meaningless model gate. `expect.deterministic_fix_op` re-runs `_fix_for_condition` on the case's own branch and asserts Tier A still parses its output - that is the coupling that makes a `describer.py` change explain itself (verified: breaking the `Uncheck` branch, or the lint's `__c` rule, turns the run red).

**Run modes.** `--mode generate` (default) calls `_llm_explain_branch` itself, so it measures the *current* code; it is also the only mode that observes `target_field` at all, so score-logged honestly reports `n/a`.
It sees that value only **after** production has nulled an out-of-branch choice, so it can report `missing` but never `invented` - a hallucinated target and an absent one are indistinguishable from outside `_llm_explain_branch`, and telling them apart is a follow-up needing production to expose a `target_field_coerced` flag.
`--mode score-logged` scores `logged_llm` for free. `--checks-only` **errors** rather than silently downgrading a `generate` request.
Model choice is **not a knob**: `config.MODEL_UNDER_TEST` is a report label for the model `_llm_explain_branch` hardcodes, and there is deliberately no `--model` override because one would name a model the run never called; swapping models is a follow-up needing `_llm_explain_branch` to accept a model parameter.
Generate mode opens each run under a **fresh** `__qp_eval__<uuid>` org namespace and clears the in-process L1 `_llm_cache` once - the L2 key is `sha256(description + field_values)` and carries neither prompt nor model, so a stable namespace would replay the previous run's answers and silently turn the regression gate into a history report. The per-run namespaces are TTL-bounded.

**Not built (separate follow-on units, nothing here depends on them):** the **LLM judge** for clarity/understandability (pairwise, stronger model, gated on a measured judge-vs-human kappa threshold - there is deliberately no `judge/` directory), and **online scoring** (`llm_eval_scores` collection, `/api/admin/explanation-quality`, the "Explanation quality" dashboard panel).

Note `tools/eval/dataset.py` (module) and `tools/eval/dataset/` (data dir) share a name. That resolves correctly today - a real module wins over a namespace package - but do **not** add an `__init__.py` under `dataset/`.

**What the in-repo unittest suite (`tests/`) covers**: the formula engine's known SF quirks, pricing traces, `$`-globals hydration, feature-flag gating, OAuth login-env wiring, the encrypted OAuth state-cookie round-trip (`tests/test_oauth_state_cookie.py`), disagreement logging, the Redis degrade-to-memory fallback (`tests/test_cache_redis_fallback.py`), the fail-loud `evaluation_status` degraded contract (`tests/test_failloud_degraded.py`), the unsupported-`$`-global partial-coverage contract (`tests/test_unsupported_globals.py`: the pure coverage classifier + rule partition, the anti-false-positive and anti-false-negative pins, `globals_unavailable` vs `unsupported_global_ref`, the no-`$`-refs no-regression gate, the streaming twin, and cascade sibling hydration), the operational reseed sweep (`tests/test_reseed_purge.py`), the `/api/resync` contract + its per-org cooldown (`tests/test_resync.py`), and the strict real-`org_id` requirement (`tests/test_org_required.py`: `_ns`/`get_org_auth` raise on a falsy org, service-JWT/`_global` tooling gone), and the eval harness (`tests/test_eval_harness.py`: every golden case replays from its capsule, 35 hand-labeled fix sentences that C1 must agree with, the zero-network promise, and the non-zero exit on a regression) - all hermetic, no SF/network. **What it cannot**: actual Salesforce divergence (that's the `tools/` oracles' job) and the live extension↔backend↔SF round trip (manual, against a real org + the DepletedUranium extension).

## Conventions

- Use `cache.load_*` / `cache.store_*` rather than backend-specific calls. The dispatch lives in cache.py.
- Hydration metadata on the record dict is underscore-prefixed (`_prior`, `_hydrated_fields`, `_field_types`). Treat these as request-scope only — they should never round-trip to Salesforce. Add new metadata keys to `_record_fingerprint`'s skip set if they shouldn't change cache identity.
- Cascade detection failures log WARN and return `[]` — never let a cascade bug block the main evaluation path.
- `payload_to_record` keys fields by their *label* first, then mirrors to API names via the cached label map. Don't assume API-name keys are present before that mirror happens.
- The `error_message` field on each error in the response is the rule's stored message text; the SF-reported text drift fallback in `_filter_errors_by_message` deliberately returns the full set rather than empty when the filter would drop everything (text drift between SF response and our cache is recoverable; "couldn't identify" is not).
- `_TEXT_TYPES` lives in `formula/evaluator.py` (used by the type-aware NULLVALUE branch). If you extend it — adding a new Describe `type` value that SF treats as text — that single definition is the source of truth; the evaluator looks it up against `record['_field_types'][api]`.
- Sanitize untrusted input at the request boundary via `quopilot.sanitize` (`salesforce_id`, `object_type`, `text`, `oauth_token`); blueprints call these before passing values into cache keys or SOQL.
- New `rules/formula` public symbols must be re-exported from `formula/__init__.py` using the `name as name` alias form (ruff flags a plain re-import as unused).
- Append-only logs (`storage/events|feedback|disagreements`) must stay fire-and-forget: swallow exceptions at WARNING, never block the request path. Match the existing `ThreadPoolExecutor` pattern.
- New endpoints behind a not-yet-shipped surface should be feature-flagged in `config.py` and return **404** when disabled (see `QUOTE_HEALTH_ENABLED` / `PRODUCT_RULES_ENABLED` / `PRICING_RULES_ENABLED`).

## Gotchas & past misunderstandings

Recorded so they aren't repeated:

- **`server.py` and `rules/formula.py` are no longer single files.** They are the `server/` (blueprints) and `rules/formula/` packages. The `README.md` and older docs/commit messages still say `formula.py` / `server.py`; trust the package layout. `formula/__init__.py` preserves the flat import path, so `from quopilot.rules.formula import evaluate` still works.
- **A linter/type-checker *is* wired up now.** Earlier notes said "no linter." It's ruff + mypy + the hermetic eval golden subset + a unittest job in CI - run them all before pushing, not just the tests.
- **`tools/` is not application code and not in the request path.** It's offline oracle test tooling; don't import from it in `quopilot/`. It stays out of CI (it needs a live dev org / Mongo / an Anthropic key) with **one deliberate carve-out**: the hermetic `tools/eval` golden subset, which is synthetic, network-free and credential-free (see *LLM explanation eval*).
- **The rule-change watcher does not run by default** (`start_watcher()` is commented out in `__main__.py`). Don't assume caches self-refresh on rule edits via polling - they refresh via webhook, TTL, or manual sync.
- **The cold-cache ordering trap is closed - keep the invariant** (see *Request pipeline*): if rules aren't loaded before `_prepare_evaluation_context`, `_attach_persisted_state` / `attach_globals` return early and every PRIORVALUE/ISCHANGED rule silently evaluates False (and `$`-globals go unhydrated) on the first cold request - a silent partial miss under `evaluation_status: "ok"`. Both eval endpoints now share the `_load_eval_context` prologue (`process_payload` and, via `_load_health_context`, `/api/quote-health`), which loads rules FIRST, then builds the context, then decides degraded. Never build the context before loading rules; route new ordering through `_load_eval_context` instead of open-coding it. Regression cover: `tests/test_failloud_degraded.ColdCacheOrderingHydratesTests`.
- **Backend response-shape changes usually need a renderer change in the companion extension** (`../DepletedUranium`). New `cause`/`source` tags, error fields, or `skipped_rules` shapes are silently dropped if the overlay renderer doesn't handle them - grep both repos.
- **A real `org_id` is strictly required - `org_id=None` is no longer valid anywhere (PR3, supersedes the earlier "`org_id=None` is a real, valid value / `_global` namespace" note).** The single-org service-JWT mode and the `_global` namespace have been **removed**: `cache._ns` **raises** on a falsy `org_id` (instead of returning `_global`), `salesforce/auth.py:get_org_auth` **raises** on a falsy `org_id` (the org-less global-JWT fallback and `get_cached_auth`/`authenticate`/`authenticate_jwt_bearer` are gone), and the public `cache.load_*`/`store_*` functions no longer default `org_id` (it's a required arg). The only place `org_id=None` still round-trips is the session-token codec (a pure serializer); the auth gate rejects that null-org token with 401 `no_org` before it reaches any cache/SF call. The `SF_USERNAME`/`SF_PRIVATE_KEY_FILE`/`SF_ACCESS_TOKEN`/`SF_INSTANCE_URL` config and the `quopilot.purge_global` CLI were removed with the mode; the app boots without them. `quopilot.reseed` stays (warm an org's cache under its real namespace).
- **Fail loud, never silent: the `evaluation_status` response contract + the empty-namespace false-negative fix.** The confirmed production false negative was a cache-namespace mismatch: when a request's org namespace is empty (cold org that can't sync, or a Redis-outage worker degraded to an empty in-memory cache; the historical cross-namespace `_global` seed-orphan cause is now structurally impossible - PR3 removed the namespace), `_get_cached_rules` / `_get_cached_label_map` return empty and the pipeline used to return a silent `errors: []` = "all clear". Three guards now make that impossible, and they are load-bearing - don't regress them:
  1. **Auth gate rejects a null-`org` token** (`server/__init__.py:_authenticate` → 401 `{"error":"no_org"}`). A real Salesforce login always carries an `organization_id`, so a null-org token is the source of the `_global` mismatch, not a real user. The bootstrap allowlist is untouched.
  2. **Request-time eval requires a truthy `org_id`** (`validation.process_payload`/`process_health_payload`, `product.process_product_error`, `pricing.process_pricing_payload`): a falsy org returns the degraded result. Since PR3 the cache boundary (`cache._ns`) also **raises** on a falsy org, so this guard converts that programming-error case into a graceful degraded result rather than a 500 (there is no longer any `_global` drawer to fall into). Defense-in-depth (unreachable after guard 1).
  3. **`/api/explain` and `/api/quote-health` carry `evaluation_status: "ok" | "degraded"`.** `"degraded"` means *could-not-evaluate*, NOT "all clear"; it adds a machine-readable `degraded_reason` (`no_org` | `no_rules_synced` | `unresolved_fields` | `sync_failed` | `unsupported_global_ref` | `globals_unavailable`) + `object_type`, and marker-only (never customer field values/secrets). The last two are **partial** degradation and keep the errors they did find - see *$-reference hydration*. `ok`-path shape (`errors`/`explanation`, `status`/`failing`/`at_risk`) is unchanged. The companion extension (`DepletedUranium`) renders a "couldn't fully check - retry/reconnect" notice off this marker (follow-up PR). The degraded path also emits the internal false-negative diagnostic (`_log_evaluator_disagreement_diagnostic` → `disagreements`), broadened to fire on the empty-rules case regardless of whether SF error messages were supplied.
  - **Request-time rule/metadata loads are authoritative and failure-propagating (PR2, shipped).** `_get_cached_rules`/`_get_cached_label_map` go through `validation._lazy_sync_load`, which returns `(data, outcome)` with `outcome ∈ {SYNC_HIT, SYNC_OK, SYNC_FAILED}`: on a cache miss it syncs synchronously, and a sync that *raised* (missing/undecryptable creds, Describe/Tooling error, network) is caught and reported as `SYNC_FAILED` instead of escaping as a 500. `_degraded_reason(rules, label_map, rules_sync, meta_sync)` maps **any** `SYNC_FAILED` to `sync_failed` (could-not-sync dominates), so a cold org whose sync *succeeds* self-heals on the first request (rule fires) while one whose sync *fails* returns `degraded`/`sync_failed` - never a silent `errors: []`, never a 500. `SYNC_OK` with an empty rule set + a present label map is now a *trustworthy* "genuinely 0 rules" → `ok`, which is the crisp distinction PR1 could not make. Fall-back to the PR1 label-map heuristic only when no sync failed (empty label map ⇒ `no_rules_synced`/`unresolved_fields`). Don't regress the `(data, outcome)` tuple contract or let a sync exception escape the lazy-load wrapper.
  - **Warmup is a non-authoritative pre-warmer.** `server/deps.py:_do_warmup_sync`/`_ensure_org_warmup` is fire-and-forget latency optimization ONLY; it warms both facets (rules + field metadata) but the request path never waits on the background thread and re-syncs authoritatively itself, so a slow/failed warmup can neither block a request nor mask a request-time could-not-sync. It swallows failures at WARNING and continues past one cold object's failure.
  - **Operational tooling (dry-run-safe).** `python -m quopilot.reseed [--apply]` sweeps active orgs from `org_credentials` (`salesforce/oauth.py:list_org_ids`) and syncs each org's `SYNC_OBJECT_TYPES` namespace under its OWN identity (dry-run lists targets; one org's failure is logged and never aborts the sweep). The former `quopilot.purge_global` companion is **gone** - PR3 removed the `_global` namespace, so there is nothing left to purge.
  - **Degraded heuristic + its (now-narrowed) limitation:** the field-metadata **label map is the load-success proxy** - a successful Describe sync always returns fields, so an *empty* label map with no reported sync failure means the namespace never loaded. Rules empty + label map empty → `no_rules_synced`; rules present + label map empty → `unresolved_fields`; **label map present → `ok` even with zero rules** (a genuinely-0-rules object is a true clean pass). We deliberately do NOT scan each formula field for `None` (legitimately-null fields would false-alarm). This was PR2 of a now-complete 3-PR series (PR1 = fail-loud markers; PR2 = authoritative request-time sync; PR3 = retire the `_global` namespace / single-org service-JWT mode - all shipped).
- **Redis is a degrade-to-memory cache, not a source of truth - losing it is non-fatal.** Every Redis op in `storage/cache.py` is routed through `_try_redis`: on any redis failure (connection/timeout) the public function falls through to the in-memory backend, which lazy-syncs from Salesforce and is TTL-bounded. The outage is logged once and Redis is re-probed at most every `_REDIS_RETRY_INTERVAL` (a `_redis_healthy` flag, not a circuit-breaker lib). The client is built with bounded `socket_connect_timeout`/`socket_timeout` (`_REDIS_SOCKET_CONNECT_TIMEOUT`/`_REDIS_SOCKET_TIMEOUT`, overridable via `config`) so a black-holed/partitioned host fails fast into the memory fallback instead of hanging the request thread for the OS TCP timeout. Recovery is only marked when an op actually contacts Redis (a `_redis_contact` thread-local), so L1 hits during an outage don't falsely flap it back to healthy. Don't add code paths that let a redis exception escape `cache.py` to the request - that reintroduces the 500-on-Redis-loss SPOF. Note the 5-min L1 (validation rules / field metadata only) can mask an outage on a warm worker; product/pricing/LLM caches have no L1.
- **`config.py` fails closed in production - an insecure posture aborts the boot.** After all vars are defined, `production_posture_errors(...)` (a pure, unit-tested checker) runs at import time and `sys.exit(1)`s if `IS_PRODUCTION` with the dev-default `FLASK_SECRET_KEY` literal or a non-Secure OAuth cookie, or if `FLY_APP_NAME` is set but `QUOPILOT_ENV` is not `production` (the prod posture silently no-ops). Import-time means it covers every entry point (`wsgi.py`, `__main__.py`, gunicorn preload) with no per-entry wiring. It only fires in prod/on-Fly, so local dev and the hermetic suite never trip it - the suite must never set `QUOPILOT_ENV=production`. Datastore-TLS (`MONGO_URI`/`REDIS_URL`) checks are deliberately out of scope here (separate P1 item).
- **OAuth PKCE state is a stateless, encrypted cookie - never reintroduce in-process request state.** The app runs under gunicorn `--workers 2` (Dockerfile) with no shared memory, so the worker handling `/api/auth/callback` is usually not the one that handled `/api/auth/login`. PKCE state (`state`, `code_verifier`, `login_url`) travels in a short-lived (10 min) encrypted cookie set on `/login` and read+cleared on `/callback` (`salesforce/oauth.py:encode_oauth_state`/`decode_oauth_state`, `server/auth.py`). The cookie is Fernet-encrypted (not just signed) because the `code_verifier` must stay confidential; the key is derived from `config.FLASK_SECRET_KEY`. The returned `?state` must equal the cookie's `state` (CSRF binding). `FLASK_SECRET_KEY` is required in production (gated on `QUOPILOT_ENV=production`, set in `fly.toml`) and has a dev-only default. A previous in-process `_pending_verifiers` dict caused ~50% login failures in prod - do not bring back any per-process dict for cross-request OAuth/session state.
- **Collection retention is TTL-index-driven; windows are config knobs, and `org_credentials` is deliberately a two-step rollout.** The three previously-unbounded collections have retention windows in `config.py` (`ESCALATION_RETENTION_SECONDS` = 180d on `escalations.created_at`, `USER_RETENTION_SECONDS` = 24mo on `users.last_login` inactivity, `ORG_CREDENTIALS_RETENTION_SECONDS` = 180d inactivity). `ensure_escalation_indexes` (`jira.py`) and `ensure_users_indexes` (`salesforce/oauth.py`) create those TTL indexes and are wired into BOTH `__main__.py` and `wsgi.py` (index-ensure is duplicated across the two entry points - update both). **`org_credentials` has NO TTL index yet, on purpose**: those rows hold live encrypted refresh tokens, so a TTL that purges an active org's token would silently break its API access. Step 1 (shipped) added the `last_used_at` field - written best-effort/non-blocking on every successful refresh-token exchange (`salesforce/auth.py:_record_credential_use`, a Mongo blip there must never fail the exchange) and backfilled to `updated_at` at store time. The TTL-on-`last_used_at` index is a follow-up, gated on confirming `last_used_at` lands in production first - don't add it until then.
- **`parse_formula` is memoized (`lru_cache`, maxsize 4096) - the AST it returns is SHARED process-wide and every consumer MUST treat it as immutable.** Never assign to a node attribute or mutate `node.args`/child lists in place; a mutation would leak across requests, rules and orgs. The evaluator, describer, branch flatteners, `ast.py` walkers and `llm.py` are all read-only today (audited) - keep them that way, and copy locally if a future path really needs to rewrite a node. Regression cover: `tests/test_parse_cache.py`.
