"""
Convert a validation-error payload from the browser extension (content.js)
into a Salesforce record dict and run it through explain_validation_errors().
"""

import requests
import config
from fetch import API_VERSION
from authenticate import authenticate_jwt_bearer
from explain import (
    explain_validation_errors,
    get_validation_error_details,
    fetch_validation_rules,
    fetch_validation_rules_tooling,
)


def get_label_to_api_name_map(instance_url, access_token, object_type):
    """Fetch the object's Describe metadata and return a label→API-name map."""
    url = f"{instance_url}/services/data/{API_VERSION}/sobjects/{object_type}/describe"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    resp = requests.get(url, headers=headers, timeout=30)
    if resp.status_code != 200:
        raise RuntimeError(f"Describe failed ({resp.status_code}): {resp.text}")

    label_map = {}
    for field in resp.json()["fields"]:
        label_map[field["label"]] = field["name"]
    return label_map


def payload_to_record(payload):
    """Convert a content.js payload into a Salesforce record dict.

    Takes all fields from allFields as-is, keyed by their label,
    and wraps them with the attributes header.
    """
    object_type = payload.get("objectType")
    record_id = payload.get("recordId")

    record = {
        "attributes": {
            "type": object_type,
            "url": f"/services/data/{API_VERSION}/sobjects/{object_type}/{record_id}",
        },
        "Id": record_id,
    }

    for field in payload.get("allFields", []):
        label = field.get("label")
        if label:
            record[label] = field.get("value")

    return record


def update_record_with_error(record, highlighted_fields):
    """Overwrite record values with the highlighted (errored) field values."""
    for field in highlighted_fields:
        name = field.get("name")
        if name and name in record:
            record[name] = field.get("value")
    return record


def process_payload(payload):
    """Take a content.js validation-error payload, convert it to a
    Salesforce record, and return the validation error explanation.

    Returns:
        A dict with 'explanation' (string) and 'errors' (structured list).
    """
    object_type = payload.get("objectType")
    if not object_type:
        return "Error: payload is missing objectType."

    access_token, instance_url = authenticate_jwt_bearer(
        config.SF_CLIENT_ID,
        config.SF_USERNAME,
        config.SF_PRIVATE_KEY_FILE,
        config.SF_LOGIN_URL,
    )

    label_map = get_label_to_api_name_map(instance_url, access_token, object_type)
    record = payload_to_record(payload)

    # Add API-name keys alongside the existing label keys
    for label, api_name in label_map.items():
        if label in record and api_name not in record:
            record[api_name] = record[label]

    highlighted_fields = payload.get("highlightedFields")
    if highlighted_fields:
        record = update_record_with_error(record, highlighted_fields)

    api_to_label = {v: k for k, v in label_map.items()}
    is_new = payload.get("recordId") is None

    source = getattr(config, "VALIDATION_RULE_SOURCE", "tooling")

    if source == "github":
        github_token = getattr(config, "GITHUB_TOKEN", None)
        rules = fetch_validation_rules(config.GITHUB_REPO_URL, object_type, github_token)
    else:
        rules = fetch_validation_rules_tooling(instance_url, access_token, object_type)

    errors = get_validation_error_details(record, rules, is_new=is_new, label_map=api_to_label)

    for error in errors:
        for field in error['fields']:
            field['label'] = api_to_label.get(field['api_name'], field['api_name'])

    explanation = explain_validation_errors(record, rules, is_new=is_new, label_map=api_to_label)

    return {
        'explanation': explanation,
        'errors': errors,
    }


if __name__ == "__main__":
    import sys
    import json

    if len(sys.argv) < 2:
        print(f"Usage: python {sys.argv[0]} <payload.json>")
        print(f"       python {sys.argv[0]} -  (read from stdin)")
        sys.exit(1)

    source = sys.argv[1]
    if source == "-":
        payload = json.load(sys.stdin)
    else:
        with open(source) as f:
            payload = json.load(f)

    print(process_payload(payload))
