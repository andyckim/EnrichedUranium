"""
Fetch a Salesforce record as JSON given a Lightning URL.

Usage:
    python -m quopilot.salesforce.api <lightning_url>
"""

import re
import sys
import json
import requests

from quopilot import config
from quopilot.salesforce import auth

API_VERSION = "v62.0"


def parse_lightning_url(url: str) -> tuple[str, str, str]:
    """Extract the org domain, object type, and record ID from a Lightning URL."""
    pattern = r"https://([^/]+)\.lightning\.force\.com/lightning/r/(\w+)/(\w+)/view"
    match = re.match(pattern, url)
    if not match:
        raise ValueError(
            f"URL does not match Lightning record format: {url}\n"
            f"Expected: https://{{domain}}.lightning.force.com/lightning/r/{{Object}}/{{RecordId}}/view"
        )
    return match.group(1), match.group(2), match.group(3)


def fetch_record(
    instance_url: str,
    access_token: str,
    object_type: str,
    record_id: str,
    fields: list[str] | None = None,
) -> dict:
    """Fetch a single record using the SObject Rows endpoint."""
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


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(f"Usage: python -m quopilot.salesforce.api <lightning_url> [field1,field2,...]")
        sys.exit(1)

    lightning_url = sys.argv[1]
    fields = sys.argv[2].split(",") if len(sys.argv) > 2 else None

    base_domain, object_type, record_id = parse_lightning_url(lightning_url)
    print(f"Object:    {object_type}")
    print(f"Record ID: {record_id}")
    print(f"Domain:    {base_domain}")
    print()

    access_token, instance_url = auth.authenticate(base_domain)

    if fields:
        print(f"Fetching fields: {', '.join(fields)}")
    else:
        print("Fetching all accessible fields...")

    record = fetch_record(instance_url, access_token, object_type, record_id, fields)
    print()
    print(json.dumps(record, indent=2, default=str))
