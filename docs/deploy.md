# Deploying quopilot to Fly.io

One-shot checklist for the first deploy. Subsequent deploys are auto-triggered
by pushing to `main` (after the GitHub Actions deploy gate is enabled — see
step 8).

## 1. Prerequisites

- A Fly.io account (https://fly.io/sign-up)
- `flyctl` installed: `brew install flyctl`
- A Salesforce Connected App configured for production OAuth (separate from
  your dev Connected App; production callback URL points at your Fly app's
  HTTPS hostname)
- A MongoDB Atlas account (free M0 tier works for V1)
- An Upstash Redis account (free tier) — or you can co-locate a Fly Redis app

## 2. Authenticate and create the app

```bash
fly auth login
fly apps create quopilot          # or whatever name you set in fly.toml
```

If the app name in `fly.toml` differs from `quopilot`, edit it before this
step. App names are globally unique on Fly; you may need to pick something
like `quopilot-prod` or `<your-org>-quopilot`.

## 3. Set runtime secrets

Each `fly secrets set` call triggers a redeploy. To batch them:

```bash
fly secrets set \
  SF_CLIENT_ID="<connected-app-consumer-key>" \
  SF_OAUTH_CLIENT_ID="<connected-app-consumer-key>" \
  SF_OAUTH_CLIENT_SECRET="<connected-app-consumer-secret>" \
  SF_OAUTH_REDIRECT_URI="https://<app-name>.fly.dev/api/auth/callback" \
  FLASK_SECRET_KEY="$(openssl rand -hex 32)" \
  SF_TOKEN_ENC_KEY="$(python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')" \
  WEBHOOK_SECRET="$(openssl rand -hex 32)" \
  ANTHROPIC_API_KEY="<sk-ant-...>" \
  JIRA_BASE_URL="https://yourteam.atlassian.net/" \
  JIRA_PROJECT_KEY="<key>" \
  JIRA_EMAIL="<you@yourorg.com>" \
  JIRA_API_TOKEN="<jira-api-token>" \
  MONGO_URI="mongodb+srv://<user>:<pw>@<cluster>.mongodb.net" \
  MONGO_DB_NAME="quopilot" \
  REDIS_URL="rediss://default:<pw>@<host>:<port>"
```

### The Flask secret key (OAuth state cookie)

`FLASK_SECRET_KEY` keys the encrypted, short-lived cookie that carries the
OAuth PKCE state (`code_verifier`, CSRF `state`, login URL) between
`/api/auth/login` and `/api/auth/callback`.
The app runs under gunicorn with `--workers 2`, so the callback usually lands
on a different worker than the login;
the cookie lets any worker complete the exchange without shared memory.
It must be a single, stable, random value shared by every worker - generate it
once with `openssl rand -hex 32` (already included in the batch above) and never
rotate it mid-flight or in-progress logins will fail.
Because `QUOPILOT_ENV=production` is set in `fly.toml`, `config.py` fails fast at
startup if `FLASK_SECRET_KEY` is missing in production.

### The refresh-token encryption key

`SF_TOKEN_ENC_KEY` Fernet-encrypts each org's Salesforce refresh token before it
is written to the `org_credentials` collection (`quopilot/salesforce/token_crypto.py`).
A refresh token is a standing bearer credential for the customer's entire org,
so it must never sit in Mongo as plaintext.
Generate the key once and store it as a Fly secret:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
fly secrets set SF_TOKEN_ENC_KEY="<generated-key>"
```

Treat it as a permanent secret: **a lost key makes every stored refresh token
unreadable**, forcing all orgs to re-authenticate.
Decryption is strict - a stored token without the `v1:` ciphertext prefix, or a
wrong key, raises rather than handing an unusable token to Salesforce, so a
misconfiguration surfaces at the deploy smoke test.
To rotate, set `SF_TOKEN_ENC_KEY="<new-key>,<old-key>"` (newest first): new
writes use the new key while old ciphertext still decrypts; drop the old key
once every org has re-authenticated under the new one.

### No JWT signing key

The single-org service-JWT bootstrap has been retired. Every org authenticates
with its own OAuth refresh token (captured at login), so there is no shared
`SF_PRIVATE_KEY`/`SF_USERNAME` service identity to provision — those secrets are
no longer read and don't need to be set.

## 4. Configure the Salesforce Connected App callback

In the Connected App's OAuth settings, the Callback URL must include:

```
https://<app-name>.fly.dev/api/auth/callback
```

Plus your custom domain once that's set up (step 7). Salesforce allows
multiple callback URLs, separated by newlines.

### User-record visibility (required for `$`-global rules)

`$User` / `$Profile` references in validation rules resolve the **requesting
rep**, which means the org's stored credentials must be able to
`SELECT Id, ProfileId, UserType FROM User WHERE Id = '<that rep>'`.

That query runs under whichever user most recently OAuth'd for the org, so an
org where the **User** object's org-wide default is **Private**, or where FLS on
`ProfileId` / `UserType` is restricted for the connected app's profile, returns
zero rows for reps outside that user's visibility.

The symptom is diagnosable from the response, not just the logs: those reps'
`/api/explain` and `/api/quote-health` calls come back with
`evaluation_status: "degraded"` and `degraded_reason: "globals_unavailable"`
(retried at most once per 60s per rep). This is deliberate — answering with
someone else's identity, or with a silent null, would be worse than saying we
couldn't check. Fix it in Salesforce by granting the connected app's profile
"View All Users" (or widening the User OWD), not by loosening the backend.

Orgs whose rules use no `$`-references are unaffected: hydration no-ops when the
global-ref index is empty.

## 5. First deploy

```bash
fly deploy
```

Watches the build, deploys to the configured region. Takes ~3-5 minutes the
first time (image build is uncached).

Verify:

```bash
curl https://<app-name>.fly.dev/metrics      # should return Prometheus output
fly logs                                      # should show "Cache backend: redis ..."
fly status                                    # should show 1 machine running healthy
```

## 6. Sync rules into the cache

The first `/api/explain` call lazily syncs validation rules per org, but you
can pre-warm:

```bash
curl -X POST 'https://<app-name>.fly.dev/api/sync-validation-rules?objectType=SBQQ__Quote__c' \
  -H "X-Salesforce-Id: <a-user-sf-id-in-the-org>"
```

## 7. Custom domain (optional, recommended)

```bash
fly certs add api.quopilot.com               # or whatever you own
# Add the CNAME Fly tells you to add at your DNS provider
fly certs check api.quopilot.com             # verifies issuance
```

Then update `SF_OAUTH_REDIRECT_URI` and the Connected App's callback URL to
the new hostname.

## 8. Enable auto-deploy from main

The `.github/workflows/deploy.yml` workflow is gated by the repo variable
`FLY_DEPLOY_ENABLED`. After verifying the first manual deploy works:

1. **Create a deploy token:** `fly tokens create deploy`
2. **Set the GitHub secret:** repo Settings → Secrets and variables →
   Actions → New repository secret → `FLY_API_TOKEN` = the token from above
3. **Enable the gate:** repo Settings → Secrets and variables → Actions →
   Variables tab → New repository variable → `FLY_DEPLOY_ENABLED` = `true`

From then on, every push to `main` deploys to Fly after the CI tests pass.

## 9. Operational basics

```bash
fly logs                          # tail logs
fly status                        # machine health
fly scale show                    # current size + count
fly scale memory 1024             # bump RAM if you hit pressure
fly scale count 2                 # add a second machine for redundancy
fly ssh console                   # shell into the running container
fly releases                      # deploy history
fly releases rollback             # roll back to previous release
```

Warm each active org's cache namespace (e.g. after a cold deploy). Dry-run by
default; pass `--apply` to act. Run it from inside the container (`fly ssh
console`) so it sees the app's MongoDB and cache config:

```bash
python -m quopilot.reseed              # dry-run: list active orgs to re-seed
python -m quopilot.reseed --apply      # sync each org's namespace under its own identity
```

(The former `quopilot.purge_global` tool is gone — the `_global` namespace it
cleaned was removed with the single-org service-JWT mode, so there is nothing
left to purge.)

## 10. Things to verify before going live

- [ ] `PRODUCT_RULES_ENABLED=false` and `PRICING_RULES_ENABLED=false` are set
      via `fly secrets set` or as `[env]` in `fly.toml`
- [ ] `WEBHOOK_SECRET` is a fresh 32+ char random string, not the dev one
- [ ] `FLASK_SECRET_KEY` is a fresh 32+ char random string (not the dev
      default) - OAuth login fails silently across workers without a stable one
- [ ] `QUOPILOT_ENV=production` is set (it is in `fly.toml`) - config.py refuses
      to boot in prod with an insecure posture (dev-default secret, non-Secure
      OAuth cookie, or on Fly without this flag)
- [ ] `SF_TOKEN_ENC_KEY` is set as a Fly secret (a fresh `Fernet.generate_key()`,
      not the dev default) - refresh tokens are stored plaintext without it
- [ ] The Connected App's callback URL matches `SF_OAUTH_REDIRECT_URI`
- [ ] If any validation rule uses `$User` / `$Profile` / `$Setup`, the connected
      app's profile can read other users' `User` rows (see step 4) - otherwise
      those reps get `degraded_reason: "globals_unavailable"`
- [ ] Sentry (or equivalent) is wired up — currently a TODO in the punch list
- [ ] CORS allowlist excludes `*` — currently still open in the punch list
- [ ] The Chrome extension is pointed at `https://<app-name>.fly.dev`, not
      `http://localhost:5001`
- [ ] `/admin/dashboard` and `/api/admin/*` are network/edge-restricted
      (internal-only) for this release. Auth is now token-only, so the
      server-rendered dashboard's legacy header-based calls no longer
      authenticate; its first-party admin login is deferred to a follow-up.
      Until then, keep these routes off the public internet (Fly private
      networking / an allowlisted edge / VPN).
