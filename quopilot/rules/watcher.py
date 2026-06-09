"""
Background thread that polls Salesforce for validation rule changes
and triggers cache invalidation when changes are detected.

ValidationRule is Salesforce metadata — it cannot trigger Flows or Outbound
Messaging. Instead this module polls the Tooling API for LastModifiedDate
changes on a configurable interval (RULE_POLL_INTERVAL seconds, default 300).

When changes are detected for an org, all cached object types for that org
are re-synced. The watcher runs one poll per org per interval and uses per-org
auth via the stored refresh token.
"""

import logging
import threading
from datetime import datetime, timezone

import requests

from quopilot import config
from quopilot.salesforce.api import API_VERSION

log = logging.getLogger("quopilot.rules.watcher")

_last_check: dict[str, str] = {}  # org_id -> last poll timestamp (ISO)
_stop_event = threading.Event()


def _tooling_query(instance_url, access_token, soql):
    url = f"{instance_url}/services/data/{API_VERSION}/tooling/query/"
    resp = requests.get(
        url,
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        params={"q": soql},
        timeout=30,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Tooling API query failed ({resp.status_code}): {resp.text}")
    return resp.json().get("records", [])


def _get_changed_rules(instance_url, access_token, since_iso):
    """Return ValidationRule records modified after since_iso."""
    soql = (
        "SELECT Id, EntityDefinitionId, ValidationName, LastModifiedDate "
        "FROM ValidationRule "
        f"WHERE LastModifiedDate > {since_iso}"
    )
    return _tooling_query(instance_url, access_token, soql)


def _get_entity_api_name(instance_url, access_token, entity_id):
    """Resolve an EntityDefinitionId to its SObject API name."""
    soql = f"SELECT QualifiedApiName FROM EntityDefinition WHERE DurableId = '{entity_id}'"
    try:
        records = _tooling_query(instance_url, access_token, soql)
        return records[0]["QualifiedApiName"] if records else None
    except Exception:
        return None


def _poll_org(org_id):
    """Poll one org for validation rule changes and re-sync affected object types."""
    from quopilot.rules.validation import sync_field_metadata, sync_validation_rules
    from quopilot.salesforce.auth import get_org_auth
    from quopilot.storage.cache import get_cached_object_types

    try:
        access_token, instance_url = get_org_auth(org_id)
    except Exception as e:
        log.warning("Could not authenticate org=%s for poll: %s", org_id, e)
        return

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    since_iso = _last_check.get(org_id, now_iso)
    _last_check[org_id] = now_iso

    # First poll for an org: record the timestamp and skip — nothing to diff against yet.
    if since_iso == now_iso:
        log.debug("First poll for org=%s — recording baseline timestamp", org_id)
        return

    try:
        changed = _get_changed_rules(instance_url, access_token, since_iso)
    except Exception as e:
        log.warning("Tooling API poll failed for org=%s: %s", org_id, e)
        return

    if not changed:
        log.debug("No validation rule changes for org=%s since %s", org_id, since_iso)
        return

    log.info("%d validation rule change(s) detected for org=%s — resolving object types", len(changed), org_id)

    # Resolve each EntityDefinitionId to its SObject API name, then intersect
    # with what we actually have cached to avoid syncing uncached objects.
    cached_types = set(get_cached_object_types(org_id=org_id))
    changed_types = set()
    for record in changed:
        entity_id = record.get("EntityDefinitionId")
        if not entity_id:
            continue
        api_name = _get_entity_api_name(instance_url, access_token, entity_id)
        if api_name and api_name in cached_types:
            changed_types.add(api_name)

    if not changed_types:
        log.debug("Changed rules belong to uncached object types — skipping re-sync for org=%s", org_id)
        return

    log.info("Re-syncing %s for org=%s after validation rule changes", sorted(changed_types), org_id)
    for obj in changed_types:
        try:
            count = sync_validation_rules(obj, org_id=org_id)
            sync_field_metadata(obj, org_id=org_id)
            log.info("Re-synced %d validation rule(s) for %s / org=%s", count, obj, org_id)
        except Exception as e:
            log.error("Re-sync failed for %s / org=%s: %s", obj, org_id, e)


def _watcher_loop(interval):
    """Poll all known orgs on a fixed interval until stop_watcher() is called."""
    from quopilot.storage.db import get_org_credentials
    log.info("Validation rule watcher started (interval=%ds)", interval)
    while not _stop_event.is_set():
        try:
            org_ids = [doc["org_id"] for doc in get_org_credentials().find({}, {"org_id": 1})]
            if org_ids:
                log.debug("Polling %d org(s) for validation rule changes", len(org_ids))
                for org_id in org_ids:
                    _poll_org(org_id)
            else:
                log.debug("No orgs registered yet — skipping poll")
        except Exception as e:
            log.error("Watcher loop error: %s", e)
        _stop_event.wait(interval)
    log.info("Validation rule watcher stopped")


def start_watcher():
    """Start the background validation rule watcher thread. Returns the thread."""
    interval = int(getattr(config, "RULE_POLL_INTERVAL", "300"))
    if interval <= 0:
        log.info("RULE_POLL_INTERVAL=0 — validation rule watcher disabled")
        return None
    _stop_event.clear()
    t = threading.Thread(target=_watcher_loop, args=(interval,), daemon=True, name="rule-watcher")
    t.start()
    return t


def stop_watcher():
    """Signal the watcher thread to stop at the end of its current sleep."""
    _stop_event.set()
