"""
Fetch a Salesforce record as JSON given a Lightning URL.

Usage:
    python fetch.py <lightning_url>

Example:
    python fetch.py "https://testtest-dev-ed.develop.lightning.force.com/lightning/r/Account/001bm00001j1WTFAA2/view"

Config (config.py):
    SF_CLIENT_ID       - Connected App consumer key
    SF_USERNAME        - Salesforce username
    SF_PRIVATE_KEY_FILE- Path to PEM private key file
    SF_LOGIN_URL       - "https://login.salesforce.com" or "https://test.salesforce.com"
    SF_INSTANCE_URL    - (optional) override instance URL
    SF_ACCESS_TOKEN    - (optional) skip auth entirely with a pre-existing token
"""

import re
import sys
import json
import time
import requests
import jwt
import config

API_VERSION = "v62.0"


def parse_lightning_url(url: str) -> tuple[str, str, str]:
    """Extract the org domain, object type, and record ID from a Lightning URL.

    Args:
        url: A Salesforce Lightning record URL like
             https://testtest-dev-ed.develop.lightning.force.com/lightning/r/Account/001bm00001j1WTFAA2/view

    Returns:
        Tuple of (base_domain, object_type, record_id)

    Raises:
        ValueError: If the URL doesn't match the expected Lightning format.
    """
    pattern = r"https://([^/]+)\.lightning\.force\.com/lightning/r/(\w+)/(\w+)/view"
    match = re.match(pattern, url)
    if not match:
        raise ValueError(
            f"URL does not match Lightning record format: {url}\n"
            f"Expected: https://{{domain}}.lightning.force.com/lightning/r/{{Object}}/{{RecordId}}/view"
        )
    base_domain = match.group(1)
    object_type = match.group(2)
    record_id = match.group(3)
    return base_domain, object_type, record_id


def get_instance_url(base_domain: str) -> str:
    """Convert a Lightning domain prefix to the REST API instance URL.

    The Lightning URL uses *.lightning.force.com but the REST API
    uses *.my.salesforce.com.
    """
    return f"https://{base_domain}.my.salesforce.com"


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


def fetch_record(
    instance_url: str,
    access_token: str,
    object_type: str,
    record_id: str,
    fields: list[str] | None = None,
) -> dict:
    """Fetch a single record using the SObject Rows endpoint.

    Args:
        instance_url: The Salesforce instance URL.
        access_token: A valid OAuth access token.
        object_type: The SObject type (e.g. 'Account').
        record_id: The 18-character record ID.
        fields: Optional list of field API names to return.
                If None, returns all accessible fields.

    Returns:
        The record as a dictionary.

    Raises:
        RuntimeError: If the API request fails.
    """
    url = (
        f"{instance_url}/services/data/{API_VERSION}"
        f"/sobjects/{object_type}/{record_id}"
    )
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    params = {}
    if fields:
        params["fields"] = ",".join(fields)

    resp = requests.get(url, headers=headers, params=params, timeout=30)

    if resp.status_code == 404:
        raise RuntimeError(
            f"Record not found: {object_type}/{record_id}. "
            f"Check that the object type and ID are correct and that "
            f"the authenticated user has access."
        )
    if resp.status_code == 401:
        raise RuntimeError(
            "Authentication expired or invalid. "
            "Check your access token or credentials."
        )
    if resp.status_code != 200:
        raise RuntimeError(
            f"API request failed ({resp.status_code}): {resp.text}"
        )

    return resp.json()


def main():
    if len(sys.argv) < 2:
        print(f"Usage: python {sys.argv[0]} <lightning_url> [field1,field2,...]")
        print(f"Example: python {sys.argv[0]} \"https://myorg.lightning.force.com/lightning/r/Account/001.../view\"")
        sys.exit(1)

    lightning_url = sys.argv[1]
    fields = sys.argv[2].split(",") if len(sys.argv) > 2 else None

    # Parse the Lightning URL
    base_domain, object_type, record_id = parse_lightning_url(lightning_url)
    print(f"Object:    {object_type}")
    print(f"Record ID: {record_id}")
    print(f"Domain:    {base_domain}")
    print()

    # Authenticate — use existing token if available, otherwise do JWT Bearer flow
    access_token = config.SF_ACCESS_TOKEN
    instance_url = config.SF_INSTANCE_URL or get_instance_url(base_domain)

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

    # Fetch the record
    if fields:
        print(f"Fetching fields: {', '.join(fields)}")
    else:
        print("Fetching all accessible fields...")

    record = fetch_record(instance_url, access_token, object_type, record_id, fields)

    # Output as formatted JSON
    print()
    print(json.dumps(record, indent=2, default=str))


if __name__ == "__main__":
    main()