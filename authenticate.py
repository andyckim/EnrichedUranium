import config
import re
import sys
import json
import time
import requests
import jwt
import config


def authenticate(base_domain):
    # Authenticate — use existing token if available, otherwise do JWT Bearer flow
    access_token = config.SF_ACCESS_TOKEN

    if not access_token:
        if not all([config.SF_CLIENT_ID, config.SF_USERNAME, config.SF_PRIVATE_KEY_FILE]):
            print("Error: No SF_ACCESS_TOKEN set and missing one or more of:")
            print("  SF_CLIENT_ID, SF_USERNAME, SF_PRIVATE_KEY_FILE")
            sys.exit(1)

        print("Authenticating via JWT Bearer flow...")

        access_token, jwt_instance_url = authenticate_jwt_bearer(
            config.SF_CLIENT_ID,
            config.SF_USERNAME,
            config.SF_PRIVATE_KEY_FILE,
            config.SF_LOGIN_URL,
        )
        instance_url = config.SF_INSTANCE_URL or jwt_instance_url
        print("Authenticated successfully.")
        print()
    return access_token, jwt_instance_url

def authenticate_jwt_bearer(
    client_id: str,
    username: str,
    private_key_file: str,
    login_url: str,
) -> tuple[str, str]:
    """Authenticate via the OAuth 2.0 JWT Bearer flow.

    Returns:
        Tuple of (access_token, instance_url).
    """
    with open(private_key_file, "r") as f:
        private_key = f.read()

    now = int(time.time())
    claim_set = {
        "iss": client_id,
        "sub": username,
        "aud": login_url,
        "exp": now + 300,
    }
    assertion = jwt.encode(claim_set, private_key, algorithm="RS256")

    token_url = f"{login_url}/services/oauth2/token"
    payload = {
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": assertion,
    }
    resp = requests.post(token_url, data=payload, timeout=30)
    if resp.status_code != 200:
        raise RuntimeError(
            f"JWT authentication failed ({resp.status_code}): {resp.text}"
        )
    data = resp.json()
    return data["access_token"], data["instance_url"]

def get_instance_url(base_domain: str) -> str:
    """Convert a Lightning domain prefix to the REST API instance URL.

    The Lightning URL uses *.lightning.force.com but the REST API
    uses *.my.salesforce.com.
    """
    return f"https://{base_domain}.my.salesforce.com"