---
name: server-http
description: Deep reference for the Flask HTTP layer in quopilot/server/ — the app factory, blueprint registration, the cross-cutting request helpers (org resolution, subscription gate, lazy warmup), the four auth models, every endpoint's contract, and the CORS/Private-Network-Access ordering trap. Use when adding or changing an endpoint, touching auth/org-resolution/warmup, the OAuth login flow, webhooks, the admin dashboard, feature-flag gating, or request-boundary sanitization.
---

# Server / HTTP layer (`quopilot/server/`)

This package is **only the HTTP boundary**: routing, request parsing, input sanitization, auth/org resolution, response shaping. All business logic lives elsewhere (`rules/`, `storage/`, `salesforce/`, `jira.py`, `subscription.py`); blueprints are thin and delegate. When a handler starts doing real work inline, that work probably belongs in a module it calls.

`server.py` used to be a single file; it's now a package with one blueprint per domain. Entry: `create_app()` in `__init__.py`, run by `quopilot/__main__.py` (dev) or `quopilot.wsgi:app` (gunicorn/prod).

## App factory & blueprint registration (`__init__.py`)

`create_app()` builds the Flask app, installs the PNA after_request handler, configures CORS, then registers every blueprint:

```
explain, sync, feedback, auth, webhooks, admin, admin_dashboard, system
```

### The CORS / Private-Network-Access ordering trap (load-bearing)

The CPQ Quote Line Editor runs in a `*.vf.force.com` Visualforce iframe — a **public** origin under Chrome's Private Network Access policy. Its `fetch` to `localhost:5001` (the dev server, a loopback/private address) is blocked unless the preflight response carries `Access-Control-Allow-Private-Network: true`.

`_allow_private_network_access` sets that header. **Flask runs `after_request` handlers in reverse-registration order**, and `flask_cors`'s own handler writes the same header with `false` by default. So our handler must be registered **before** `CORS(app)` so it runs **last** and overwrites flask_cors's value. Reordering these two lines silently breaks the extension in the CPQ iframe. (Ref: developer.chrome.com/blog/private-network-access-preflight.)

CORS itself is scoped to `/api/*`, a **config-driven origin allowlist** (`config.CORS_ALLOWED_ORIGINS`: anchored `*.lightning.force.com` / `*.vf.force.com` / `*.visualforce.com` regexes + the pinned `chrome-extension://<id>` — **no `"*"`**), methods `GET/POST/OPTIONS`, allow-headers `Content-Type, Authorization`. Auth is bearer tokens (not cookies), so `supports_credentials` stays `False`.

## Request authentication (the before_request gate)

Every `/api/*` request authenticates with a **server-verified HS256 JWT session token** in `Authorization: Bearer <token>` — never the (spoofable) `X-Salesforce-Id` header. A `before_request` gate, `_authenticate` in `__init__.py`, verifies the bearer (`salesforce/session_token.verify_session_token`) and stashes the verified identity on `g.sf_user_id` / `g.org_id`; downstream helpers read `g`, so no endpoint can be spoofed by a client naming a different user than it authenticated as.

**Token-only** (this is the first prod release — no legacy clients): a request with no valid bearer gets **401**; there is no header fallback, no `DUAL_ACCEPT`, and no transitional `/api/auth/token` endpoint. The token is minted only at `/api/auth/callback` (the trust anchor — the one place with an SF-verified identity) and reissued (sliding window) at `/api/auth/refresh`.

The gate skips: `OPTIONS` preflight, any non-`/api/` path, and an explicit bootstrap allowlist — `/api/auth/{login,callback,refresh}` (self-validating or pre-identity) plus the three `WEBHOOK_SECRET` routes and `/metrics` (their own gate / edge-restricted).

**Null-`org` tokens are rejected → 401 `{"error":"no_org"}`.** After a token verifies and `g.org_id` is set, a null `org` claim is refused (fail-loud, PR1): a real Salesforce login always carries an `organization_id`, so a null-org token is exactly the historical source of the cache-namespace-mismatch false negative. Since PR3 a real `org_id` is mandatory everywhere — the `_global` fallback is retired and `cache._ns` **raises** on a falsy org — so a null-org token could never reach a namespaced read at all; the gate rejects it up front with a clean 401 rather than letting it raise downstream. The bootstrap allowlist already returned above, so this only gates the product/sync endpoints. (Downstream request-time eval keeps the same refusal as defense-in-depth — see `quopilot/rules/SKILL.md` → *Fail-loud "could not evaluate" contract*.)

**Null-`sub` tokens are rejected the same way → 401 `{"error":"no_user"}`,** immediately after the org check and for the same reason one level down. `$User` / `$Profile` now resolve the **requesting rep** off this claim, and `rules/globals_hydrator.py` reads a falsy `sf_user_id` as "we are off the request path" and falls back to the org's credential holder - on a request that means answering `$Profile.Name != "System Administrator"` for the wrong person, under `evaluation_status: "ok"` with only a WARN. The whole per-rep correctness guarantee rests on this claim being present, so the gate requires it rather than letting it degrade into someone else's identity. (The credential-holder fallback stays valid off the request path - `tools/replay/verify_bypass.py` authenticates *as* that user.)

## Cross-cutting request helpers (`deps.py`)

Every blueprint imports these instead of re-deriving them — funnel new shared request logic here.

- **`_resolve_org_id()`** — returns `g.org_id`, the `organization_id` from the verified session token (set by the auth gate). On `/api/*` routes it is always truthy: the gate 401s a null-`org` token before the handler runs (fail-loud, PR1), and a real org is now mandatory everywhere (PR3 retired `_global`; `cache._ns` raises on a falsy org). Pass the result into **every** downstream cache and Salesforce call. (No Mongo lookup anymore — the org travels in the token's `org` claim.)
- **`_resolve_sf_user_id()`** — returns `g.sf_user_id`, the verified SF user id from the token, used to attribute error events / feedback / escalations to a rep **and** to resolve `$User`/`$Profile` globals against that rep (`rules/globals_hydrator`). On `/api/*` routes it is always truthy: the gate 401s a null-`sub` token before the handler runs.
- **`_check_subscription(org_id)`** — the subscription gate. Returns a `(response, 403)` early-out tuple (`subscription_inactive`) when the org's subscription isn't active, else `None`. Used by the explain endpoints.
- **Warmup**: `_ensure_org_warmup(org_id)` spawns a background `_do_warmup_sync` (validation rules + field metadata for any cold `SYNC_OBJECT_TYPES`) the first time an org is seen with a cold cache. Deduped per-org via `_warmup_in_progress` (a `set` guarded by `_warmup_lock`) so a burst of concurrent `/api/auth/me` hits doesn't fan out into N parallel Tooling-API floods. The precheck uses the L1 cache and short-circuits when everything's warm. **The lock/set live in `deps.py` (not a blueprint) precisely because both `auth/callback` and `auth/me` trigger warmup and must share the same lock.** **Non-authoritative (PR2):** warmup is a latency optimization ONLY — the request path (`rules/validation._lazy_sync_load`) re-syncs synchronously and failure-propagatingly on its own, so a slow/failed warmup can neither block a request nor mask a request-time could-not-sync (it swallows failures at WARNING and continues past one object's failure). Note: it only re-syncs object types whose **validation-rule** cache is empty — adding a *new* cache facet (e.g. `field_types`) without that gate means already-warm orgs won't pick it up until a manual `/api/sync-validation-rules`.

## Auth models (by endpoint class)

The session-token gate (above) is the baseline for every `/api/*` route that isn't allowlisted; these are the *additional* per-class checks layered on top of it.

| Model | How | Used by |
|---|---|---|
| **Session token** (baseline) | `Authorization: Bearer <JWT>` → gate → `g.sf_user_id`/`g.org_id` | every `/api/*` except the bootstrap allowlist |
| **+ Subscription** | `_resolve_org_id` (= `g.org_id`) → `_check_subscription` | explain endpoints |
| **+ Admin flag** | `_require_admin(_resolve_sf_user_id())` → Mongo user `is_admin: true` (+ has org) | `/api/admin/*` dashboard data |
| **Shared secret** (bypasses the gate — allowlisted) | `Authorization: Bearer <WEBHOOK_SECRET>` | `/api/webhook/rule-change`, `/api/admin/activate-org`, `/api/admin/cache-clear` |
| **Pre-identity** (allowlisted) | — (OAuth code / self-validating token) | `/api/auth/{login,callback,refresh}`, `/metrics` |

`_admin_guard._require_admin` returns `(user, None)` on success or `(None, (response, status))` on failure (401 unauthenticated / 403 admin_only / 400 no_org) — same early-out shape as `_check_subscription`. It now takes the gate-verified `g.sf_user_id` (not a client-supplied `?sf_id`). Admin is a manual `is_admin` flag on the user doc today; deriving it from the SF "System Administrator" profile at OAuth time is the planned upgrade.

**Admin dashboard auth is DEFERRED.** The `/api/admin/*` data endpoints are correctly secured (gate + `is_admin`), but the server-rendered `/admin/dashboard` page (not under `/api/`, so not gated) still drives them with the legacy `X-Salesforce-Id` header — which no longer authenticates — so the dashboard is **non-functional** until a first-party admin-login follow-up. Until then it is **internal-only and must be network/edge-restricted** (see `docs/deploy.md`).

## Blueprints

### `explain.py` — `/api` (the product surface)
`/explain`, `/quote-health`, `/explain-product-error`, `/explain-pricing`. All: handle `OPTIONS` → `204`; parse JSON; sanitize `objectType`/`recordId` (or `errorMessage`); resolve org; subscription-gate; delegate to `rules/` (`process_payload`, `process_health_payload`, `process_product_error`, `process_pricing_payload`); 500 on exception with `log.exception`. `/quote-health`, `/explain-product-error`, `/explain-pricing` are **feature-flagged** (`QUOTE_HEALTH_ENABLED` / `PRODUCT_RULES_ENABLED` / `PRICING_RULES_ENABLED`) and return **404** (not 403) when disabled — a probing client sees "doesn't exist," not "forbidden." `/explain` is the only always-on, always-gated one. `/explain` and `/quote-health` responses carry a fail-loud `evaluation_status` (`ok` vs `degraded`, a could-not-evaluate marker that never masquerades as all-clear); the pipeline owns that contract. (The explain *pipeline* itself is documented in `quopilot/rules/SKILL.md`.)

### `sync.py` — `/api`
`/sync-validation-rules` (also refreshes field_metadata + field_types; optional `?objectType=`), `/sync-product-rules`, `/sync-pricing-rules`. **Public by design** (no subscription gate): an admin force-resyncs from curl/CLI, and lazy warmup covers the common case. Product/pricing are feature-flagged (404). Each resolves org and delegates to the matching `sync_*` function.

`/resync` is the **rep-facing** counterpart to those ops routes - same underlying validation-rule + field-metadata sync, but it takes **no client input** (org = the verified `g.org_id`; any body ignored), covers the **union** of the org's cached object set and `SYNC_OBJECT_TYPES` (a union, not a cold-org fallback: an empty cached set also means "`field_metadata` TTL-expired" or "Redis-degraded worker", and `or` would silently narrow a QuoteLine org to `["Account"]` while still reporting `synced`), and is **rate-limited to once per `RULE_POLL_INTERVAL` per org** via the shared `cache.acquire_cooldown`/`release_cooldown` marker. Bearer gate only - **no admin flag**. Returns `synced` / `rate_limited` (429) / `sync_failed`, each with `next_available_in`; a per-object failure does **not** abort the resync (every object type is attempted and `failed_objects` names what couldn't be refreshed - the union can contain a `SYNC_OBJECT_TYPES` default this org cannot query, which would otherwise make its resync a permanent `sync_failed`, and `sorted()` could abort before the object the rep pressed the button for), though any failure still yields `sync_failed`, never a plain `synced`, and an **empty** object set is a failure too rather than a `synced` that refreshed nothing); a resync that refreshed at least one object type - a success, and equally a **partial** refresh - keeps the FULL window already armed by the acquire, while only a **total** failure releases the slot and immediately re-arms a short cooldown instead (`_RESYNC_FAILURE_COOLDOWN` 30s, capped at the window), so only that response carries `next_available_in <= 30` - a total failure is likely transient and must not cost a full window, while the partial shape (an object type this org can never query) fails the same way forever and would otherwise sit on a permanent 30s cooldown, hammering the Tooling API for an org whose rules did refresh. Both `sync_failed` exits go through one `_sync_failed_response` helper that owns that cooldown choice, so they cannot drift. A rate-limit-store failure fails **open**, with two different countdowns: an **acquire** failure arms no marker but still advertises the full window (conservative - the extension over-throttles itself rather than hammering SF), while `next_available_in: 0` is specifically the case where the post-failure cooldown **re-arm** could not be written. The purge of this org's in-process eval-cache entries (`validation.purge_org_eval_cache`, so the key layout stays in one module) runs in a `finally` around the sync loop, so it also covers a partial/failed resync, and it is this worker only. That re-arm is best-effort - under a Redis outage the marker can survive its full TTL - so a total failure's `next_available_in` is an estimate, not a guarantee. Full contract in the project `CLAUDE.md` ("`POST /api/resync`").

### `feedback.py` — `/api`
- `/report-error` → `jira.create_jira_ticket` (escalate an unfixable error). The escalation is attributed to the **verified** `_resolve_sf_user_id()` (`g.sf_user_id`), never a client-supplied body `salesforce_id` — otherwise an authenticated caller could poison another user's escalations list (which is read by `salesforce_id`).
- `/save-completed` → `validation.report_save_completed` (the **false-positive** detector: correlates a clean save against the last health-check prediction; see the rules skill). Returns `{logged: bool, ...}`.
- `/feedback` → `storage/feedback.record_feedback` (thumbs on a branch). Validates `verdict ∈ VALID_VERDICTS`, `source ∈ VALID_SOURCES`, `branch_index` is `int`. **Branch identity is `(rule, branch_index)`** — same contract as error_events; never key on description. Returns `{recorded: False, reason: "no_org"}` with **200** (not an error) when no org resolves, to keep the extension UI silent on a secondary action.
- `/escalations` (GET) → `jira.get_user_escalations` for the verified `g.sf_user_id` only. The old `?salesforce_id=` query param is inert (IDOR closed cryptographically — you can't mint a token for another user).

### `auth.py` — `/api/auth`
OAuth 2.0 PKCE end-user login; delegates to `salesforce/oauth.py`.
- `/login` → `create_authorize_url(env=…)` and redirect. `?env=production` (default) or `?env=sandbox`. **The env choice round-trips through OAuth `state`** so the callback exchanges against the *same* Salesforce endpoint that issued the code (a sandbox refresh token can only be exchanged at test.salesforce.com — wrong endpoint → silent `invalid_grant`). Invalid env → 400.
- `/callback` → `exchange_code` → `upsert_user` (which calls `ensure_trial`), then `_ensure_org_warmup`, then returns an HTML page that `postMessage`s `{type:"sfx-login", user:{…}}` to `window.opener` and closes the popup. No JSON — this renders in the OAuth popup window.
- `/me` (GET) → user profile from Mongo by the gate-verified `g.sf_user_id` (+ `subscription_info`), and also triggers `_ensure_org_warmup` (covers reload/restart when the org is warm in Mongo but cold in cache). The gate 401s an unauthenticated caller before the handler runs; 404 if the user is unknown.
- `/refresh` (POST) → reissues a fresh session token to a caller presenting a still-valid one (sliding-window renewal). Self-validates the bearer, so it's allowlisted from the gate; an expired/absent/tampered token → 401 (a full re-login is then the extension's job).

Both `/callback` and `/me` call warmup so a freshly authenticated (or reloaded) org doesn't pay the cold-cache penalty on its first `/api/explain`.

### `webhooks.py` — `/api/webhook`
`/rule-change`: Salesforce **Flow** POSTs here when `SBQQ__ProductRule__c` records change (managed metadata can't fire triggers/flows, so **ValidationRule** changes go through the polling watcher instead — see `rules/watcher.py`). Auth: `WEBHOOK_SECRET` bearer. Spawns a **daemon thread** to run the sync and returns **202** immediately, so SF Flow gets a fast ACK and isn't blocked on a Tooling-API round-trip. Body: `{orgId, ruleType: "product"|"validation", objectType}`.

### `admin.py` — `/api/admin`
Two operational actions (WEBHOOK_SECRET bearer): `/activate-org` (sales-led `subscription.activate_org`), `/cache-clear` (flush the in-process `_eval_cache` + `_prior_cache` from `rules/validation.py`; diagnostic — does **not** touch Redis/Mongo facets). Six dashboard-data endpoints (admin-flag auth) reading `storage/events` + `storage/disagreements` aggregations: `/disagreements`, `/top-rules`, `/top-users`, `/rule-timeseries`, `/top-branches`, `/branch-timeseries`. All take `?days=` (default 30) and the timeseries/branch ones take `?rule=`/`?branch=`. **Aggregations group strictly by integer `branch_index`**, never description.

### `admin_dashboard.py` — `/admin/dashboard`
A server-rendered HTML dashboard (Chart.js via CDN). **Single-string template, no Jinja, no static folder** — ships self-contained. **Auth DEFERRED / not functional under token-only:** the page still gates via `?sf_id=` and its embedded JS still sends `X-Salesforce-Id` when calling the `/api/admin/*` JSON endpoints, but those endpoints now require a session token, so those fetches 401. Left in place as the starting point for a first-party admin-login follow-up; until then the route is **internal-only and must be network/edge-restricted** (see `docs/deploy.md`). Don't invest in the header path.

### `system.py` — (no prefix)
`/metrics`: Prometheus scrape (`prometheus_client.generate_latest`). Counters/histograms are defined in `quopilot/metrics.py` and incremented in the rules/sync code, not here.

## Full route table

| Method | Route | Blueprint | Auth | Delegates to |
|---|---|---|---|---|
| POST | `/api/explain` | explain | token+sub | `validation.process_payload` |
| POST | `/api/quote-health` | explain | token+sub, flag→404 | `validation.process_health_payload` |
| POST | `/api/explain-product-error` | explain | token+sub, flag→404 | `product.process_product_error` |
| POST | `/api/explain-pricing` | explain | token+sub, flag→404 | `pricing.process_pricing_payload` |
| POST | `/api/sync-validation-rules` | sync | token | `validation.sync_validation_rules` + `sync_field_metadata` |
| POST | `/api/resync` | sync | token, rate-limited/org | `validation.sync_validation_rules` + `sync_field_metadata` |
| POST | `/api/sync-product-rules` | sync | token, flag→404 | `product.sync_product_rules` |
| POST | `/api/sync-pricing-rules` | sync | token, flag→404 | `pricing.sync_pricing_rules` |
| POST | `/api/report-error` | feedback | token | `jira.create_jira_ticket` |
| POST | `/api/save-completed` | feedback | token | `validation.report_save_completed` |
| POST | `/api/feedback` | feedback | token (soft org) | `storage/feedback.record_feedback` |
| GET | `/api/escalations` | feedback | token | `jira.get_user_escalations` |
| GET | `/api/auth/login` | auth | none (allowlist) | `oauth.create_authorize_url` |
| GET | `/api/auth/callback` | auth | OAuth code (allowlist) | `oauth.exchange_code` + `upsert_user` |
| POST | `/api/auth/refresh` | auth | self-validating (allowlist) | `mint_session_token` |
| GET | `/api/auth/me` | auth | token | Mongo `users` |
| POST | `/api/webhook/rule-change` | webhooks | WEBHOOK_SECRET | `sync_*` (background) |
| POST | `/api/admin/activate-org` | admin | WEBHOOK_SECRET | `subscription.activate_org` |
| POST | `/api/admin/cache-clear` | admin | WEBHOOK_SECRET | clears `_eval_cache`/`_prior_cache` |
| GET | `/api/admin/disagreements` | admin | token+is_admin | `storage/db.get_disagreements` |
| GET | `/api/admin/top-rules` | admin | token+is_admin | `storage/events.top_rules` |
| GET | `/api/admin/top-users` | admin | token+is_admin | `storage/events.top_users` |
| GET | `/api/admin/rule-timeseries` | admin | token+is_admin | `storage/events.rule_timeseries` |
| GET | `/api/admin/top-branches` | admin | token+is_admin | `storage/events.top_branches` |
| GET | `/api/admin/branch-timeseries` | admin | token+is_admin | `storage/events.branch_timeseries` |
| GET | `/admin/dashboard` | admin_dashboard | DEFERRED (internal-only) | server-rendered HTML |
| GET | `/metrics` | system | none (edge-restricted) | `prometheus_client` |

## Conventions & gotchas

- **Every POST handler answers `OPTIONS` with `204` first.** CORS preflight for the extension's cross-origin POSTs depends on it; copy the pattern when adding a route.
- **Sanitize at the boundary.** Use `quopilot.sanitize` (`salesforce_id`, `object_type`, `text`, `oauth_token`) on anything from the request before it reaches a cache key, SOQL, or Mongo query. Handlers catch `ValueError` → 400.
- **Feature-flag new/unshipped surfaces** in `config.py` and return **404** when disabled (the `feature_disabled` pattern), so the surface looks absent rather than forbidden.
- **A real `org_id` is mandatory (PR3).** `org_id=None` is no longer valid: the `_global` fallback and single-org service-JWT mode are retired, so `cache._ns` and `get_org_auth` **raise** on a falsy org. The auth gate rejects a null-`org` token up front (401 `no_org`, fail-loud PR1), so a falsy org never reaches an `/api/*` handler. `/api/feedback` still degrades to a silent 200 when its org is missing.
- **Blueprints delegate; they don't compute.** Pricing/validation/jira/feedback logic lives in their modules. Keep error events and feedback writes fire-and-forget on the callee side (the handler returns without blocking on them).
- **OAuth endpoint pinning is a real invariant.** The login URL is captured at `create_authorize_url` (in `_pending_verifiers[state]`), reused for the token exchange, and persisted on the org's credentials doc so later refresh-token exchanges hit the same endpoint. Don't "simplify" by hardcoding `login.salesforce.com` — sandbox orgs will break.
- **The admin dashboard auth is deferred and the page is non-functional under token-only** — the `/api/admin/*` JSON endpoints are the security boundary (token gate + `is_admin`), and the `/admin/dashboard` page's legacy header-based fetches no longer authenticate against them. Keep the endpoints gated; the dashboard's first-party login is a follow-up, and the route must be network-restricted meanwhile.
- **Don't reorder the PNA handler vs `CORS(app)`** (see above).
- **`__main__.py` does the `ensure_*_indexes()` calls and `start_watcher()` is commented out** — the server package itself doesn't manage process lifecycle or the watcher.

## Testing

- `tests/test_oauth_login_env.py` — the sandbox/prod login-URL round-trip and state pinning.
- `tests/test_feature_flags.py` — the 404-when-disabled gating.
- `tests/test_request_auth.py` — the before_request gate (Flask test client): no token / expired / tampered → 401, valid bearer reaches the handler with the token identity, a legacy `X-Salesforce-Id` header alone → 401, OPTIONS + allowlist bypass.
- `tests/test_failloud_degraded.py` — the null-`org` → 401 `no_org` and null-`sub` → 401 `no_user` gate rejections (and the mirrored request-time degraded contract in the pipeline).
- `tests/test_oauth_callback_token.py` — the callback mints a verifiable session token (pinned target origin) and `/api/auth/refresh` reissues / 401s.
- `tests/test_escalations_authz.py` — the `/api/escalations` IDOR regression (token identity wins over `?salesforce_id`).
- `tests/test_resync.py` - the `/api/resync` contract: the three response shapes, the per-org cooldown (the full window whenever at least one object type synced, including a partial refresh; a short re-armed cooldown only on a total failure, which still rate-limits the next call; real expiry), auth (401 / no admin / OPTIONS 204), the window derived from `RULE_POLL_INTERVAL` (including the `0`/unparseable → 300s fallback, so a disabled watcher never means an unlimited endpoint), and the rate-limit-store outage degradations.
- Most other handlers are still exercised manually against a running server + the DepletedUranium extension. Response-shape changes usually need a matching renderer change in `../DepletedUranium/src/content/overlay-renderer.js` — grep both repos.

## See also

- `quopilot/rules/SKILL.md` — the `/api/explain` & `/api/quote-health` request pipeline these endpoints delegate into.
- `quopilot/rules/formula/SKILL.md` — the formula engine under that pipeline.
- Project `CLAUDE.md` — cache layering, multi-tenant token model, the append-only logs the admin endpoints read, and the offline `tools/` harnesses.
