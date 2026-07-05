# Quopilot

Backend service for the Quopilot Chrome extension. Explains Salesforce validation errors and CPQ product rule errors in plain English, suggests fixes, and escalates unresolvable errors to Jira.

Paired with a Chrome extension (DepletedUranium) that detects errors on Salesforce Lightning pages and sends them here for analysis.

## Architecture

```
Chrome Extension (DepletedUranium)
        |
        v
  Flask API (this repo)
        |
        +-- rules/formula.py     Tokenizer + AST parser + evaluator for Salesforce formulas
        +-- rules/validation.py   Validation rule sync, caching, and explanation
        +-- rules/product.py      CPQ product rule sync, caching, and explanation
        +-- salesforce/auth.py    JWT Bearer + per-org OAuth refresh token auth
        +-- salesforce/oauth.py   OAuth 2.0 PKCE flow for end-user login
        +-- storage/cache.py      Pluggable cache (memory / MongoDB / Redis)
        +-- jira.py               Jira ticket creation and tracking
```

**Two-phase sync/lookup pattern:** Rules are synced from Salesforce into a local cache (at startup or lazily on first request). Request-time lookups read from cache only — zero Salesforce API round-trips per error.

## Project Structure

```
quopilot/
  __main__.py            Entry point (python -m quopilot)
  config.py              All configuration from .env
  server.py              Flask routes
  jira.py                Jira integration
  rules/
    formula.py           Salesforce formula tokenizer, parser, evaluator, describer
    validation.py        Validation rule sync + explanation
    product.py           CPQ product rule sync + explanation
  salesforce/
    api.py               Record fetcher + Lightning URL parser
    auth.py              JWT Bearer auth + per-org token cache
    oauth.py             OAuth 2.0 PKCE + per-org refresh token storage
  storage/
    cache.py             Cache abstraction (memory / MongoDB / Redis)
    db.py                MongoDB connection + collection accessors
tests/
  test_formula.py        Unit tests for the formula parser/evaluator
```

## Prerequisites

- Python 3.10+
- A Salesforce org with API access
- MongoDB (required for user auth, escalations; optional for rule caching)
- A Jira Cloud instance with an API token
- Redis (only if using `CACHE_BACKEND=redis`)

## Local Setup

### 1. Clone and create a virtual environment

```bash
git clone <repo-url> && cd EnrichedUranium
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Generate an RSA key pair

```bash
openssl req -x509 -sha256 -nodes -days 365 -newkey rsa:2048 -keyout private.pem -out server.crt
```

Press Enter through all prompts. This produces:
- `private.pem` -- used locally to sign JWTs
- `server.crt` -- uploaded to the Salesforce Connected App

### 3. Configure the Salesforce Connected App

1. In Salesforce, go to **Setup > App Manager > New Connected App**
2. Under **API (Enable OAuth Settings)**:
   - Check **Enable OAuth Settings**
   - **Callback URL**: `http://localhost:5001/api/auth/callback`
   - Add these **OAuth Scopes**:
     - Manage user data via APIs (`api`)
     - Perform requests at any time (`refresh_token`, `offline_access`)
     - Access unique user identifiers (`id`)
   - Check **Enable JWT Bearer Flow** and upload `server.crt`
   - Check **Require Secret for Web Server Flow** (needed for OAuth PKCE)
3. Save, then note the **Consumer Key** and **Consumer Secret**

#### Pre-authorize users for JWT Bearer flow

1. **Setup > Manage Connected Apps** > find your app > **Edit Policies**
2. Set "Permitted Users" to **Admin approved users are pre-authorized**
3. Under **Profiles**, add the profile of the user to authenticate as

### 4. Start MongoDB

```bash
# macOS (Homebrew)
brew services start mongodb-community

# or Docker
docker run -d -p 27017:27017 mongo
```

MongoDB is required for user authentication (`users` collection), escalation tracking (`escalations`), and optionally for rule caching.

### 5. Create .env

```bash
cp .env.example .env
```

Edit `.env` with your values. See the [Configuration Reference](#configuration-reference) below.

### 6. Run the server

```bash
python -m quopilot
```

The server starts on `http://localhost:5001`. In multi-tenant mode, rules sync lazily on each tenant's first request.

### 7. Run tests

```bash
python -m unittest tests.test_formula -v
```

## Configuration Reference

All configuration is loaded from a `.env` file in the project root.

### Salesforce (required)

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `SF_CLIENT_ID` | Yes | -- | Consumer Key from the Connected App (also the default `SF_OAUTH_CLIENT_ID`) |
| `SF_LOGIN_URL` | No | `https://login.salesforce.com` | Use `https://test.salesforce.com` for sandbox orgs |

> The single-org service-JWT bootstrap (`SF_USERNAME` / `SF_PRIVATE_KEY_FILE` / `SF_ACCESS_TOKEN` / `SF_INSTANCE_URL`) has been retired; every org authenticates via its own OAuth refresh token, so those variables are no longer read.

### Salesforce OAuth (required)

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `SF_OAUTH_CLIENT_ID` | No | Falls back to `SF_CLIENT_ID` | OAuth client ID (can be the same Connected App) |
| `SF_OAUTH_CLIENT_SECRET` | Yes | -- | Consumer Secret from the Connected App |
| `SF_OAUTH_REDIRECT_URI` | No | `http://localhost:5001/api/auth/callback` | Must match the Connected App callback URL |

### Jira (required)

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `JIRA_BASE_URL` | Yes | -- | e.g. `https://yourteam.atlassian.net/` |
| `JIRA_PROJECT_KEY` | Yes | -- | e.g. `PROJ` |
| `JIRA_EMAIL` | Yes | -- | Jira account email |
| `JIRA_API_TOKEN` | Yes | -- | [Generate here](https://id.atlassian.net/manage-profile/security/api-tokens) |
| `JIRA_ISSUE_TYPE` | No | `Bug` | Jira issue type for escalated tickets |

### Cache

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `CACHE_BACKEND` | No | `memory` | `memory`, `mongodb`, or `redis` |
| `CACHE_TTL` | No | `3600` | Seconds before cached rules expire |
| `REDIS_URL` | No | `redis://localhost:6379/0` | Only used when `CACHE_BACKEND=redis` |

### MongoDB

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `MONGO_URI` | No | `mongodb://localhost:27017` | MongoDB connection string |
| `MONGO_DB_NAME` | No | `quopilot` | Database name |

### Validation Rule Source

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `VALIDATION_RULE_SOURCE` | No | `tooling` | `tooling` (Salesforce Tooling API) or `github` (SFDX repo) |
| `GITHUB_TOKEN` | No | -- | Required for private repos when using `github` source |
| `GITHUB_REPO_URL` | No | -- | URL of the SFDX repository |

### Sync

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `SYNC_OBJECT_TYPES` | No | `Account` | Comma-separated list of Salesforce object types. Used for non-tenant startup sync when running in single-org mode. |

## API Endpoints

All routes are prefixed with `/api`. The Chrome extension sends the `X-Salesforce-Id` header for user identification and org resolution.

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/api/explain` | Explain a validation error. Body: extension payload with `objectType`, `recordId`, `allFields`, `highlightedFields`. |
| `POST` | `/api/explain-product-error` | Explain a CPQ product rule toast. Body: `{ "errorMessage": "..." }` |
| `POST` | `/api/sync-product-rules` | Force re-sync of product rules from Salesforce. |
| `POST` | `/api/sync-validation-rules?objectType=X` | Force re-sync of validation rules (optionally filtered by object type). |
| `POST` | `/api/report-error` | Escalate an error to Jira. Body: `{ "recordId", "rule", "allFields", "salesforce_id" }` |
| `GET`  | `/api/escalations?salesforce_id=X` | List escalated Jira tickets for a user. |
| `GET`  | `/api/auth/login` | Redirect to Salesforce OAuth authorization page. |
| `GET`  | `/api/auth/callback` | OAuth callback (exchanges code for tokens, upserts user). |
| `GET`  | `/api/auth/me` | Return current user profile. Requires `X-Salesforce-Id` header. |

## Cache Backends

### Memory (default)

In-process Python dicts with TTL expiry. Rules never leave the process -- no disk or network storage. Ideal for single-process deployments or clients with strict data residency requirements. Data is lost on restart.

### MongoDB

Rules persisted in MongoDB collections (`product_rules`, `validation_rules`, `field_metadata`). Survives restarts. Set `CACHE_BACKEND=mongodb`.

### Redis

Shared across multiple workers/processes. Keys are namespaced by organization ID for multi-tenant isolation (e.g. `00D5f000000XXXX:product_rules`). TTL is enforced natively by Redis. Set `CACHE_BACKEND=redis` and configure `REDIS_URL`.

Redis is an optimization, not a source of truth. If Redis is unavailable, every Redis op transparently degrades to the in-memory backend: the service stays up (slower, per-worker, lazy-syncing from Salesforce, TTL-bounded) instead of returning 500s. The outage is logged once at WARNING and Redis is periodically re-probed; bounded socket timeouts keep a hung/partitioned Redis host from stalling the request thread.

## Multi-Tenant Architecture

Quopilot supports multiple Salesforce orgs (tenants) simultaneously. Each tenant's data is isolated by their Salesforce Organization ID.

**How it works:**

1. A user from an org logs in via OAuth (`/api/auth/login`). The OAuth flow now requests the `refresh_token` scope, and the returned refresh token is stored in MongoDB keyed by `organization_id`.
2. On subsequent API requests, the `X-Salesforce-Id` header is used to look up the user's org. The org's refresh token is exchanged for a fresh access token to call Salesforce APIs.
3. All cache keys are prefixed with the org ID, so each tenant has its own isolated set of cached rules and field metadata.
4. Rules sync lazily -- the first request from a new tenant triggers a sync from that tenant's Salesforce org into their cache namespace.

**A real org is mandatory:** every request authenticates with a bearer session token whose verified `org` claim selects the org's cache namespace. The former org-less fallback (global JWT Bearer auth + shared `_global` cache namespace) has been removed — a request without a real org is rejected (401 `no_org`), never served from a shared drawer.

**Per-org token caching:** Access tokens obtained via refresh token exchange are cached in memory for ~1h55m per org, avoiding repeated token exchanges.

## Troubleshooting

| Error | Cause | Fix |
|-------|-------|-----|
| `invalid_grant: user hasn't approved this consumer` | Connected App not pre-authorized | Add the user's profile under Manage Connected Apps > Manage Profiles |
| `invalid_request: refresh_token scope is required` | Missing OAuth scope | Add "Perform requests at any time (refresh_token, offline_access)" to the Connected App |
| `invalid_grant: authentication failure` | Wrong credentials or JWT Bearer Flow not enabled | Verify Consumer Key, username, and that JWT Bearer Flow is checked |
| `Could not deserialize key data` | Malformed private key | Regenerate with the openssl command above |
| `No stored credentials for org ...` | No user from that org has logged in via OAuth yet | A user from the org must complete the OAuth login flow first |
| `Refresh token exchange failed` | Refresh token revoked or Connected App settings changed | User must re-authenticate via `/api/auth/login` |
| `Required environment variable X is not set` | Missing `.env` value | Copy `.env.example` to `.env` and fill in the required values |
