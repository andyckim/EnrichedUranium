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

CORS itself is scoped to `/api/*`, `origins: "*"`, methods `GET/POST/OPTIONS`, allow-headers `Content-Type, Authorization, X-Salesforce-Id`.

## Cross-cutting request helpers (`deps.py`)

Every blueprint imports these instead of re-deriving them — funnel new shared request logic here.

- **`_resolve_org_id()`** — THE single place mapping the `X-Salesforce-Id` header → the caller's `organization_id` (sanitize the header, then a Mongo `users` lookup). Returns `None` when the header is absent/invalid/unknown → the `_global` cache namespace. Pass the result into **every** downstream cache and Salesforce call.
- **`_resolve_sf_user_id()`** — the sanitized `X-Salesforce-Id` itself (no Mongo lookup), used to attribute error events / feedback to a rep. Distinct from `_resolve_org_id` (which costs an extra Mongo round-trip for the org).
- **`_check_subscription(org_id)`** — the subscription gate. Returns a `(response, 403)` early-out tuple (`subscription_inactive`) when the org's subscription isn't active, else `None`. Used by the explain endpoints.
- **Warmup**: `_ensure_org_warmup(org_id)` spawns a background `_do_warmup_sync` (validation rules + field metadata for any cold `SYNC_OBJECT_TYPES`) the first time an org is seen with a cold cache. Deduped per-org via `_warmup_in_progress` (a `set` guarded by `_warmup_lock`) so a burst of concurrent `/api/auth/me` hits doesn't fan out into N parallel Tooling-API floods. The precheck uses the L1 cache and short-circuits when everything's warm. **The lock/set live in `deps.py` (not a blueprint) precisely because both `auth/callback` and `auth/me` trigger warmup and must share the same lock.** Note: it only re-syncs object types whose **validation-rule** cache is empty — adding a *new* cache facet (e.g. `field_types`) without that gate means already-warm orgs won't pick it up until a manual `/api/sync-validation-rules`.

## Auth models (four, by endpoint class)

| Model | How | Used by |
|---|---|---|
| **Org + subscription** | `X-Salesforce-Id` → `_resolve_org_id` → `_check_subscription` | explain endpoints |
| **Shared secret** | `Authorization: Bearer <WEBHOOK_SECRET>` | `/api/webhook/rule-change`, `/api/admin/activate-org`, `/api/admin/cache-clear` |
| **Admin flag** | `_require_admin(sf_id)` → Mongo user `is_admin: true` (+ has org). `sf_id` from `X-Salesforce-Id` header **or** `?sf_id=` query | `/api/admin/*` dashboard data, `/admin/dashboard` |
| **Public / none** | — | sync endpoints, `/api/escalations`, `/metrics`, OAuth routes |

`_admin_guard._require_admin` returns `(user, None)` on success or `(None, (response, status))` on failure (401 unauthenticated / 403 admin_only / 400 no_org) — same early-out shape as `_check_subscription`. Admin is a manual `is_admin` flag on the user doc today; deriving it from the SF "System Administrator" profile at OAuth time is the planned upgrade.

## Blueprints

### `explain.py` — `/api` (the product surface)
`/explain`, `/quote-health`, `/explain-product-error`, `/explain-pricing`. All: handle `OPTIONS` → `204`; parse JSON; sanitize `objectType`/`recordId` (or `errorMessage`); resolve org; subscription-gate; delegate to `rules/` (`process_payload`, `process_health_payload`, `process_product_error`, `process_pricing_payload`); 500 on exception with `log.exception`. `/quote-health`, `/explain-product-error`, `/explain-pricing` are **feature-flagged** (`QUOTE_HEALTH_ENABLED` / `PRODUCT_RULES_ENABLED` / `PRICING_RULES_ENABLED`) and return **404** (not 403) when disabled — a probing client sees "doesn't exist," not "forbidden." `/explain` is the only always-on, always-gated one. (The explain *pipeline* itself is documented in `quopilot/rules/SKILL.md`.)

### `sync.py` — `/api`
`/sync-validation-rules` (also refreshes field_metadata + field_types; optional `?objectType=`), `/sync-product-rules`, `/sync-pricing-rules`. **Public by design** (no subscription gate): an admin force-resyncs from curl/CLI, and lazy warmup covers the common case. Product/pricing are feature-flagged (404). Each resolves org and delegates to the matching `sync_*` function.

### `feedback.py` — `/api`
- `/report-error` → `jira.create_jira_ticket` (escalate an unfixable error).
- `/save-completed` → `validation.report_save_completed` (the **false-positive** detector: correlates a clean save against the last health-check prediction; see the rules skill). Returns `{logged: bool, ...}`.
- `/feedback` → `storage/feedback.record_feedback` (thumbs on a branch). Validates `verdict ∈ VALID_VERDICTS`, `source ∈ VALID_SOURCES`, `branch_index` is `int`. **Branch identity is `(rule, branch_index)`** — same contract as error_events; never key on description. Returns `{recorded: False, reason: "no_org"}` with **200** (not an error) when no org resolves, to keep the extension UI silent on a secondary action.
- `/escalations` (GET) → `jira.get_user_escalations` by `?salesforce_id=`.

### `auth.py` — `/api/auth`
OAuth 2.0 PKCE end-user login; delegates to `salesforce/oauth.py`.
- `/login` → `create_authorize_url(env=…)` and redirect. `?env=production` (default) or `?env=sandbox`. **The env choice round-trips through OAuth `state`** so the callback exchanges against the *same* Salesforce endpoint that issued the code (a sandbox refresh token can only be exchanged at test.salesforce.com — wrong endpoint → silent `invalid_grant`). Invalid env → 400.
- `/callback` → `exchange_code` → `upsert_user` (which calls `ensure_trial`), then `_ensure_org_warmup`, then returns an HTML page that `postMessage`s `{type:"sfx-login", user:{…}}` to `window.opener` and closes the popup. No JSON — this renders in the OAuth popup window.
- `/me` (GET) → user profile from Mongo by `X-Salesforce-Id` (+ `subscription_info`), and also triggers `_ensure_org_warmup` (covers reload/restart when the org is warm in Mongo but cold in cache). 401 if no header, 404 if user unknown.

Both `/callback` and `/me` call warmup so a freshly authenticated (or reloaded) org doesn't pay the cold-cache penalty on its first `/api/explain`.

### `webhooks.py` — `/api/webhook`
`/rule-change`: Salesforce **Flow** POSTs here when `SBQQ__ProductRule__c` records change (managed metadata can't fire triggers/flows, so **ValidationRule** changes go through the polling watcher instead — see `rules/watcher.py`). Auth: `WEBHOOK_SECRET` bearer. Spawns a **daemon thread** to run the sync and returns **202** immediately, so SF Flow gets a fast ACK and isn't blocked on a Tooling-API round-trip. Body: `{orgId, ruleType: "product"|"validation", objectType}`.

### `admin.py` — `/api/admin`
Two operational actions (WEBHOOK_SECRET bearer): `/activate-org` (sales-led `subscription.activate_org`), `/cache-clear` (flush the in-process `_eval_cache` + `_prior_cache` from `rules/validation.py`; diagnostic — does **not** touch Redis/Mongo facets). Six dashboard-data endpoints (admin-flag auth) reading `storage/events` + `storage/disagreements` aggregations: `/disagreements`, `/top-rules`, `/top-users`, `/rule-timeseries`, `/top-branches`, `/branch-timeseries`. All take `?days=` (default 30) and the timeseries/branch ones take `?rule=`/`?branch=`. **Aggregations group strictly by integer `branch_index`**, never description.

### `admin_dashboard.py` — `/admin/dashboard`
A server-rendered HTML dashboard (Chart.js via CDN). **Single-string template, no Jinja, no static folder** — ships self-contained. Auth-gates via `?sf_id=`; the page placeholders (`__SF_ID__`, `__ORG_ID__`, `__DISPLAY_NAME__`) are string-replaced, and the embedded JS re-uses `sf_id` as the `X-Salesforce-Id` header when calling the `/api/admin/*` JSON endpoints, so **every fetch independently re-validates admin** (the HTML gate alone isn't trusted).

### `system.py` — (no prefix)
`/metrics`: Prometheus scrape (`prometheus_client.generate_latest`). Counters/histograms are defined in `quopilot/metrics.py` and incremented in the rules/sync code, not here.

## Full route table

| Method | Route | Blueprint | Auth | Delegates to |
|---|---|---|---|---|
| POST | `/api/explain` | explain | org+sub | `validation.process_payload` |
| POST | `/api/quote-health` | explain | org+sub, flag→404 | `validation.process_health_payload` |
| POST | `/api/explain-product-error` | explain | org+sub, flag→404 | `product.process_product_error` |
| POST | `/api/explain-pricing` | explain | org+sub, flag→404 | `pricing.process_pricing_payload` |
| POST | `/api/sync-validation-rules` | sync | public | `validation.sync_validation_rules` + `sync_field_metadata` |
| POST | `/api/sync-product-rules` | sync | public, flag→404 | `product.sync_product_rules` |
| POST | `/api/sync-pricing-rules` | sync | public, flag→404 | `pricing.sync_pricing_rules` |
| POST | `/api/report-error` | feedback | public | `jira.create_jira_ticket` |
| POST | `/api/save-completed` | feedback | public | `validation.report_save_completed` |
| POST | `/api/feedback` | feedback | org (soft) | `storage/feedback.record_feedback` |
| GET | `/api/escalations` | feedback | public | `jira.get_user_escalations` |
| GET | `/api/auth/login` | auth | public | `oauth.create_authorize_url` |
| GET | `/api/auth/callback` | auth | OAuth code | `oauth.exchange_code` + `upsert_user` |
| GET | `/api/auth/me` | auth | X-Salesforce-Id | Mongo `users` |
| POST | `/api/webhook/rule-change` | webhooks | WEBHOOK_SECRET | `sync_*` (background) |
| POST | `/api/admin/activate-org` | admin | WEBHOOK_SECRET | `subscription.activate_org` |
| POST | `/api/admin/cache-clear` | admin | WEBHOOK_SECRET | clears `_eval_cache`/`_prior_cache` |
| GET | `/api/admin/disagreements` | admin | is_admin | `storage/db.get_disagreements` |
| GET | `/api/admin/top-rules` | admin | is_admin | `storage/events.top_rules` |
| GET | `/api/admin/top-users` | admin | is_admin | `storage/events.top_users` |
| GET | `/api/admin/rule-timeseries` | admin | is_admin | `storage/events.rule_timeseries` |
| GET | `/api/admin/top-branches` | admin | is_admin | `storage/events.top_branches` |
| GET | `/api/admin/branch-timeseries` | admin | is_admin | `storage/events.branch_timeseries` |
| GET | `/admin/dashboard` | admin_dashboard | is_admin (`?sf_id=`) | server-rendered HTML |
| GET | `/metrics` | system | public | `prometheus_client` |

## Conventions & gotchas

- **Every POST handler answers `OPTIONS` with `204` first.** CORS preflight for the extension's cross-origin POSTs depends on it; copy the pattern when adding a route.
- **Sanitize at the boundary.** Use `quopilot.sanitize` (`salesforce_id`, `object_type`, `text`, `oauth_token`) on anything from the request before it reaches a cache key, SOQL, or Mongo query. Handlers catch `ValueError` → 400.
- **Feature-flag new/unshipped surfaces** in `config.py` and return **404** when disabled (the `feature_disabled` pattern), so the surface looks absent rather than forbidden.
- **`org_id=None` is valid**, not an error — it's `_global`. Don't special-case it as a failure; pass it through. `/api/feedback` is the exception that *needs* an org and degrades to a silent 200.
- **Blueprints delegate; they don't compute.** Pricing/validation/jira/feedback logic lives in their modules. Keep error events and feedback writes fire-and-forget on the callee side (the handler returns without blocking on them).
- **OAuth endpoint pinning is a real invariant.** The login URL is captured at `create_authorize_url` (in `_pending_verifiers[state]`), reused for the token exchange, and persisted on the org's credentials doc so later refresh-token exchanges hit the same endpoint. Don't "simplify" by hardcoding `login.salesforce.com` — sandbox orgs will break.
- **The admin dashboard's HTML gate is not the security boundary** — the JSON endpoints it calls each re-check `is_admin`. Keep it that way; don't move auth-only-once into the HTML.
- **Don't reorder the PNA handler vs `CORS(app)`** (see above).
- **`__main__.py` does the `ensure_*_indexes()` calls and `start_watcher()` is commented out** — the server package itself doesn't manage process lifecycle or the watcher.

## Testing

- `tests/test_oauth_login_env.py` — the sandbox/prod login-URL round-trip and state pinning.
- `tests/test_feature_flags.py` — the 404-when-disabled gating.
- No Flask test client harness for the full request path today; auth/org-resolution and most handlers are exercised manually against a running server + the DepletedUranium extension. Response-shape changes usually need a matching renderer change in `../DepletedUranium/src/content/overlay-renderer.js` — grep both repos.

## See also

- `quopilot/rules/SKILL.md` — the `/api/explain` & `/api/quote-health` request pipeline these endpoints delegate into.
- `quopilot/rules/formula/SKILL.md` — the formula engine under that pipeline.
- Project `CLAUDE.md` — cache layering, multi-tenant token model, the append-only logs the admin endpoints read, and the offline `tools/` harnesses.
