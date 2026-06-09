"""Fetch validation rule definitions from a GitHub repo's metadata XML or
from Salesforce's Tooling API. Used by the sync path and the CLI explorer
in `python -m quopilot.rules.formula`.

The Tooling API path is a two-step (list → per-rule detail) because the
Metadata field that holds errorConditionFormula cannot be bulk-queried.
"""

import logging
import re
import xml.etree.ElementTree as ET

import requests

log = logging.getLogger("quopilot.rules.formula")


def parse_github_url(url):
    """Extract owner, repo, branch, and path from a GitHub URL."""
    url = url.rstrip('/')
    if url.endswith('.git'):
        url = url[:-4]
    m = re.match(r'https://github\.com/([^/]+)/([^/]+)(?:/tree/([^/]+)(?:/(.+))?)?', url)
    if not m:
        raise ValueError(f"Could not parse GitHub URL: {url}")
    return m.group(1), m.group(2), m.group(3) or 'main', m.group(4) or ''


def fetch_validation_rules(github_repo_url, object_type, github_token=None):
    """Fetch active validation rules from a GitHub repo's metadata XML files."""
    owner, repo, branch, path = parse_github_url(github_repo_url)

    if path and path.rstrip('/').endswith('validationRules'):
        rules_path = path
    elif path:
        rules_path = f"{path}/objects/{object_type}/validationRules"
    else:
        rules_path = f"force-app/main/default/objects/{object_type}/validationRules"

    headers = {'Accept': 'application/vnd.github.v3+json'}
    if github_token:
        headers['Authorization'] = f'token {github_token}'

    api_url = f"https://api.github.com/repos/{owner}/{repo}/contents/{rules_path}?ref={branch}"
    resp = requests.get(api_url, headers=headers, timeout=15)

    if resp.status_code == 404:
        return []
    if resp.status_code != 200:
        raise RuntimeError(f"GitHub API error ({resp.status_code}): {resp.text}")

    ns = {'sf': 'http://soap.sforce.com/2006/04/metadata'}
    rules = []

    for item in resp.json():
        if not item['name'].endswith('.validationRule-meta.xml'):
            continue
        file_resp = requests.get(item['download_url'], headers=headers, timeout=15)
        if file_resp.status_code != 200:
            continue

        root = ET.fromstring(file_resp.text)
        active_el = root.find('sf:active', ns)
        if active_el is None or active_el.text != 'true':
            continue

        name_el = root.find('sf:fullName', ns)
        formula_el = root.find('sf:errorConditionFormula', ns)
        message_el = root.find('sf:errorMessage', ns)

        if formula_el is not None and formula_el.text:
            rules.append({
                'name': name_el.text if name_el is not None else item['name'],
                'formula': formula_el.text.strip(),
                'error_message': message_el.text if message_el is not None else '',
            })

    return rules


def fetch_validation_rules_tooling(instance_url, access_token, object_type):
    """Fetch active validation rules from the Salesforce Tooling API.

    The Metadata field (which contains the formula) cannot be bulk-queried,
    so this does a list query first, then fetches each rule individually.
    """
    from quopilot.salesforce.api import API_VERSION

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }

    query = (
        "SELECT Id, ValidationName, ErrorMessage "
        "FROM ValidationRule "
        f"WHERE EntityDefinition.QualifiedApiName = '{object_type}' "
        "AND Active = true"
    )
    list_url = f"{instance_url}/services/data/{API_VERSION}/tooling/query/"
    resp = requests.get(list_url, headers=headers, params={"q": query}, timeout=30)

    if resp.status_code != 200:
        raise RuntimeError(f"Tooling API query failed ({resp.status_code}): {resp.text}")

    listing = resp.json().get("records", [])
    rules = []
    skipped_status = 0
    skipped_no_formula = 0
    for record in listing:
        detail_url = (
            f"{instance_url}/services/data/{API_VERSION}"
            f"/tooling/sobjects/ValidationRule/{record['Id']}"
        )
        detail = requests.get(detail_url, headers=headers, timeout=30)
        if detail.status_code != 200:
            log.warning(
                "Tooling API detail fetch failed for %s rule %s (%s, status=%d): %s",
                object_type, record.get("ValidationName", ""), record["Id"],
                detail.status_code, detail.text[:200],
            )
            skipped_status += 1
            continue

        metadata = detail.json().get("Metadata", {})
        formula = metadata.get("errorConditionFormula")
        if formula:
            rules.append({
                "name": record.get("ValidationName", ""),
                "formula": formula.strip(),
                "error_message": metadata.get("errorMessage", record.get("ErrorMessage", "")),
            })
        else:
            log.warning(
                "Tooling API returned no errorConditionFormula for %s rule %s (%s)",
                object_type, record.get("ValidationName", ""), record["Id"],
            )
            skipped_no_formula += 1

    if listing and not rules:
        log.error(
            "Tooling API listed %d rule(s) for %s but produced 0 cacheable rules "
            "(detail-fetch failures=%d, missing-formula=%d)",
            len(listing), object_type, skipped_status, skipped_no_formula,
        )
    elif skipped_status or skipped_no_formula:
        log.warning(
            "Tooling API sync for %s skipped %d rule(s): %d on detail-fetch, %d on missing formula",
            object_type, skipped_status + skipped_no_formula, skipped_status, skipped_no_formula,
        )

    return rules
