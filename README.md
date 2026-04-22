# Salesforce Record Fetcher

Fetch a Salesforce record as JSON given a Lightning URL. Authenticates using the OAuth 2.0 JWT Bearer flow.

## Prerequisites

- Python 3.10+
- A Salesforce org with API access

## Install dependencies

```bash
pip install requests "PyJWT[crypto]"
```

## Generate an RSA key pair

```bash
openssl req -x509 -sha256 -nodes -days 365 -newkey rsa:2048 -keyout private.pem -out server.crt
```

You can press Enter through all the prompts. This produces two files:
- `private.pem` — kept locally, used by the script to sign JWTs
- `server.crt` — uploaded to Salesforce

## Configure the Salesforce Connected App

1. In Salesforce, go to **Setup > App Manager** and click **New Connected App**
2. Fill in:
   - **Connected App Name**: any name (e.g. "Record Fetcher")
   - **Contact Email**: your email
3. Under **API (Enable OAuth Settings)**:
   - Check **Enable OAuth Settings**
   - **Callback URL**: `https://localhost`
   - Check **Use Digital Signatures** and upload `server.crt`
   - Add these **OAuth Scopes**:
     - Manage user data via APIs (api)
     - Perform requests at any time (refresh_token, offline_access)
   - Check **Enable JWT Bearer Flow**
4. Set **Start Page** to **None**
5. Click **Save**, then **Continue**

### Pre-authorize users

1. Go to **Setup > Manage Connected Apps** and find your app
2. Click **Edit Policies**
3. Set "Permitted Users" to **Admin approved users are pre-authorized**
4. Save, then under **Profiles** click **Manage Profiles**
5. Add the profile of the user to authenticate as (e.g. "System Administrator")

## Configure the script

Edit `config.py` with your values:

```python
SF_CLIENT_ID = ""           # Consumer Key from the Connected App
SF_USERNAME = ""            # Salesforce username to authenticate as
SF_PRIVATE_KEY_FILE = "private.pem"
SF_LOGIN_URL = "https://login.salesforce.com"  # or "https://test.salesforce.com" for sandbox
```

Optional fields (leave blank for defaults):
- `SF_INSTANCE_URL` — override the instance URL derived from the Lightning URL
- `SF_ACCESS_TOKEN` — skip authentication entirely with a pre-existing token

## Usage

Fetch all accessible fields on a record:

```bash
python fetch.py "https://myorg.lightning.force.com/lightning/r/Account/001.../view"
```

Fetch specific fields:

```bash
python fetch.py "https://myorg.lightning.force.com/lightning/r/Account/001.../view" Name,Industry,Website
```

## Troubleshooting

| Error | Cause | Fix |
|-------|-------|-----|
| `invalid_grant: user hasn't approved this consumer` | Connected App not pre-authorized for the user | Add the user's profile under Manage Connected Apps > Manage Profiles |
| `invalid_request: refresh_token scope is required` | Missing OAuth scope | Add "Perform requests at any time (refresh_token, offline_access)" to the Connected App |
| `invalid_grant: authentication failure` | Wrong credentials, locked user, or JWT Bearer Flow not enabled | Verify the Consumer Key, username, and that "Enable JWT Bearer Flow" is checked |
| `Could not deserialize key data` | Malformed private key file | Regenerate the key pair with the openssl command above |
