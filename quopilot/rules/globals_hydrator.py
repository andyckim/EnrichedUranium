"""Request-time hydration of record['_globals'] for $-references.

Phase 3 V1 supports two families:
    $User.{Id, ProfileId, UserType}   — from /services/oauth2/userinfo
    $Setup.X__c.Field                 — three-tier SOQL on the hierarchical
                                        custom setting (user → profile → org-default,
                                        first non-null per field wins)

Wired into the request pipeline by validation._prepare_evaluation_context,
parallel to _attach_persisted_state. Reads the per-object index built at sync
time (cache.load_global_ref_index) so it knows exactly what to fetch — and
does nothing when the index is empty (the fast path for orgs without $-refs).

Unset-field semantics ($Setup): a hierarchical custom-setting field with no
stored value at any tier evaluates the way Salesforce does, not as a blanket
null. A Checkbox / boolean-typed field with no row resolves to False (SF stores
an unset hierarchy checkbox as false, so a bypass gate NOT($Setup..Bypass) with
no Bypass row correctly evaluates NOT(False)=True and the rule fires). Every
other type (text, number, currency, percent, date, ...) stays None. The
per-field Describe type is fetched once per (org_id, setting_type) and cached;
see _load_setting_field_types.

Failure mode: silent. A failed UserInfo / SOQL call resolves every path in
that family to None and continues. A failed / unavailable Describe means we
can't tell booleans apart, so unset fields fall back to None (the pre-fix
behavior). Phase 1's 3VL evaluator then propagates the null through NOT/AND/OR
per SF semantics. Errors are logged at WARNING; we never raise into the request
pipeline. The cascade module follows the same pattern.

Caches (in-process, per worker):
    user_globals: keyed by org_id, TTL ~1h55m (token lifetime). One UserInfo
        call per user per refresh-token cycle.
    setup_values: keyed by (org_id, setting_type), TTL 300s. Stores the raw
        3-row query result keyed by SetupOwnerId so the per-field tier
        resolution stays in Python.
    setup_field_types: keyed by (org_id, setting_type), TTL 300s. Stores the
        Describe field-type map for the custom-setting object so unset-field
        boolean-vs-null defaulting adds no per-request Describe round-trip.

$Profile / $Permission / $CustomMetadata are out of scope for V1. If the
index references them, they're skipped with a WARN log — the paths resolve
to None and 3VL handles the rest, so rules referencing them silently
fail-safe.
"""

import logging
import time
from collections import defaultdict
from typing import Optional

import requests

from quopilot.salesforce.api import API_VERSION
from quopilot.salesforce.auth import get_org_auth
from quopilot.storage import cache

log = logging.getLogger("quopilot.rules.globals_hydrator")

# Token lifetime is ~2h; cache UserInfo for slightly less to stay clear of
# the refresh window.
_USER_TTL = 6900   # 1h55m
_SETUP_TTL = 300   # 5 min

# {org_id -> {"data": {Id, ProfileId, UserType, OrganizationId}, "ts": float}}
_user_globals_cache: dict = {}
# {(org_id, setting_type) -> {"rows": {SetupOwnerId -> {field -> value}}, "ts": float}}
_setup_values_cache: dict = {}
# {(org_id, setting_type) -> {"types": {field -> Describe type}, "ts": float}}
_setup_field_types_cache: dict = {}

# UserInfo JSON keys -> SF $User field names. V1 covers the three most-common
# Setup-hierarchy resolution inputs. Anything else stays None.
#
# Caveat: /services/oauth2/userinfo does NOT return profile_id (verified
# empirically; the OIDC profile claim is a URL pointer to /id/<org>/<user>,
# not the Profile-record ID). The mapping is kept for forward-compat — if SF
# ever surfaces it as a claim, we'll pick it up automatically — but in
# practice ProfileId is always missing here and _hydrate_user has to do a
# one-shot SOQL fallback to fill it in.
_USERINFO_TO_SF = {
    "user_id": "Id",
    "profile_id": "ProfileId",
    "user_type": "UserType",
    "organization_id": "OrganizationId",   # internal: needed for $Setup org-default tier
}

_SUPPORTED_FAMILIES = ("User", "Setup")


def _group_by_family(dotted_paths):
    """Split flat dotted paths into a family -> [paths] map. The single piece
    of "what is a family" knowledge in the codebase outside the dispatcher."""
    out = defaultdict(list)
    for p in dotted_paths:
        family = p.split(".", 1)[0]
        out[family].append(p)
    return dict(out)


def attach_globals(record, org_id, object_type):
    """Populate record['_globals'] with values for every $-reference any rule
    on object_type makes. Mutates record in place. No-op when the index is
    empty or when no family is supported. Never raises."""
    paths = cache.load_global_ref_index(object_type, org_id=org_id)
    if not paths:
        return

    by_family = _group_by_family(paths)
    unsupported = sorted(set(by_family) - set(_SUPPORTED_FAMILIES))
    if unsupported:
        # One-line WARN per request when the index references a family we
        # don't hydrate yet. Phase 3b will pick these up.
        log.warning(
            "Unsupported $-reference families (Phase 3b): %s — paths resolve to None",
            unsupported,
        )

    # $User hydration is also a prerequisite for $Setup (need user_id +
    # profile_id + org_id for tier lookup), so call it whenever Setup is
    # referenced even if no $User.* path is.
    user_data = None
    needs_user = "User" in by_family or "Setup" in by_family
    if needs_user:
        user_data = _hydrate_user(org_id)

    globals_dict = record.get("_globals") or {}

    if "User" in by_family and user_data is not None:
        fields = sorted({p.split(".", 1)[1] for p in by_family["User"]})
        globals_dict["User"] = {f: user_data.get(f) for f in fields}

    if "Setup" in by_family:
        setup_data = _hydrate_setup(org_id, by_family["Setup"], user_data or {})
        if setup_data:
            globals_dict["Setup"] = setup_data

    if globals_dict:
        record["_globals"] = globals_dict


# ── $User ──

def _hydrate_user(org_id) -> Optional[dict]:
    """Fetch (or return cached) UserInfo for the running user. Returns a dict
    keyed by SF $User field names. On failure returns an empty dict — every
    path that needed it will resolve to None and 3VL takes over."""
    cached = _user_globals_cache.get(org_id)
    if cached and time.time() - cached["ts"] < _USER_TTL:
        return cached["data"]

    try:
        access_token, instance_url = get_org_auth(org_id)
        url = f"{instance_url}/services/oauth2/userinfo"
        resp = requests.get(
            url,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=30,
        )
    except Exception as e:
        log.warning("UserInfo fetch failed for org=%s: %s", org_id or "global", e)
        return {}

    if resp.status_code != 200:
        log.warning(
            "UserInfo HTTP %d for org=%s: %s",
            resp.status_code, org_id or "global", resp.text[:200],
        )
        return {}

    info = resp.json() or {}
    data = {
        sf_name: info.get(json_key)
        for json_key, sf_name in _USERINFO_TO_SF.items()
    }

    # UserInfo never returns profile_id (see _USERINFO_TO_SF docstring). Without
    # ProfileId we can't query the profile tier of $Setup hierarchical custom
    # settings, so a bypass-wrapped rule whose only Bypass__c row is at the
    # profile level evaluates as null/false and the rule silently doesn't fire
    # — exactly the SF/quopilot disagreement verify_bypass.py surfaced. The
    # fallback is one extra SOQL per token-cycle (~2h), then cached.
    if data.get("Id") and not data.get("ProfileId"):
        data["ProfileId"] = _fetch_profile_id(access_token, instance_url, data["Id"])

    _user_globals_cache[org_id] = {"data": data, "ts": time.time()}
    return data


def _fetch_profile_id(access_token, instance_url, user_id) -> Optional[str]:
    """One-shot SOQL fallback when UserInfo omits profile_id. Returns the
    ProfileId or None on failure — caller treats both the same (3VL takes over
    for any $Setup path that needed it)."""
    try:
        url = f"{instance_url}/services/data/{API_VERSION}/query/"
        resp = requests.get(
            url,
            headers={"Authorization": f"Bearer {access_token}",
                     "Accept": "application/json"},
            params={"q": f"SELECT ProfileId FROM User WHERE Id = '{user_id}'"},
            timeout=15,
        )
    except Exception as e:
        log.warning("ProfileId SOQL fallback failed for user=%s: %s", user_id, e)
        return None

    if resp.status_code != 200:
        log.warning(
            "ProfileId SOQL HTTP %d for user=%s: %s",
            resp.status_code, user_id, resp.text[:200],
        )
        return None

    records = (resp.json() or {}).get("records", [])
    return records[0].get("ProfileId") if records else None


# ── $Setup ──

def _hydrate_setup(org_id, setup_paths, user_data) -> dict:
    """For each $Setup.X__c.Field path, three-tier-resolve the value and
    return a nested {setting_type: {field: value}} dict.

    setup_paths come in as ["Setup.Bypass__c.X", "Setup.Bypass__c.Y", ...].
    Group by setting_type, then for each type fetch (or cache-hit) the raw
    rows for the three relevant SetupOwnerIds and resolve per-field."""
    user_id = user_data.get("Id")
    profile_id = user_data.get("ProfileId")
    org_default_id = user_data.get("OrganizationId")
    if not (user_id or profile_id or org_default_id):
        log.warning(
            "Cannot hydrate $Setup without user/profile/org IDs (org=%s) — "
            "UserInfo likely failed; paths resolve to None",
            org_id or "global",
        )
        return {}

    # Group paths into {setting_type: [fields]}
    by_type = defaultdict(list)
    for p in setup_paths:
        parts = p.split(".", 2)
        if len(parts) != 3:
            log.warning("Malformed $Setup path '%s' — expected 3 segments; skipped", p)
            continue
        _, setting_type, field = parts
        by_type[setting_type].append(field)

    result = {}
    for setting_type, fields in by_type.items():
        fields = sorted(set(fields))
        rows = _load_setup_rows(org_id, setting_type, fields,
                                user_id, profile_id, org_default_id)
        if rows is None:
            continue   # fetch failed → omit type; paths null → 3VL handles
        field_types = _load_setting_field_types(org_id, setting_type)
        resolved = {}
        for f in fields:
            v = _resolve_tier(rows, f, user_id, profile_id, org_default_id)
            if v is None and field_types.get(f) == "boolean":
                # SF stores an unset hierarchy Checkbox as false, not null.
                # Only booleans default; all other unset types stay None.
                v = False
            resolved[f] = v
        result[setting_type] = resolved
    return result


def _load_setup_rows(org_id, setting_type, fields,
                     user_id, profile_id, org_default_id):
    """Return {SetupOwnerId -> {field -> value}} for the three tiers, with
    a per-(org_id, setting_type) cache. Returns None on fetch failure so the
    caller can omit the type. Returns {} when SF returns zero rows — a real
    "no records exist" answer, not an error."""
    key = (org_id, setting_type)
    cached = _setup_values_cache.get(key)
    if cached and time.time() - cached["ts"] < _SETUP_TTL:
        return cached["rows"]

    owner_ids = [oid for oid in (user_id, profile_id, org_default_id) if oid]
    in_list = ", ".join(f"'{oid}'" for oid in owner_ids)
    field_list = ", ".join(["SetupOwnerId"] + sorted(fields))
    soql = (
        f"SELECT {field_list} FROM {setting_type} "
        f"WHERE SetupOwnerId IN ({in_list})"
    )

    try:
        access_token, instance_url = get_org_auth(org_id)
        url = f"{instance_url}/services/data/{API_VERSION}/query/"
        resp = requests.get(
            url,
            headers={"Authorization": f"Bearer {access_token}",
                     "Accept": "application/json"},
            params={"q": soql},
            timeout=30,
        )
    except Exception as e:
        log.warning(
            "$Setup fetch failed (org=%s, type=%s): %s",
            org_id or "global", setting_type, e,
        )
        return None

    if resp.status_code != 200:
        log.warning(
            "$Setup HTTP %d (org=%s, type=%s): %s",
            resp.status_code, org_id or "global", setting_type, resp.text[:200],
        )
        return None

    rows = {}
    for record in (resp.json() or {}).get("records", []):
        owner = record.get("SetupOwnerId")
        if not owner:
            continue
        rows[owner] = {f: record.get(f) for f in fields}

    _setup_values_cache[key] = {"rows": rows, "ts": time.time()}
    return rows


def _load_setting_field_types(org_id, setting_type):
    """Return {field_api_name -> Describe type} for the custom-setting object,
    with a per-(org_id, setting_type) TTL cache (same shape as _load_setup_rows).
    Drives boolean-vs-null defaulting of unset $Setup fields without adding a
    per-request Describe round-trip. Returns {} on any failure — the caller then
    leaves unset fields as None (the pre-fix behavior)."""
    key = (org_id, setting_type)
    cached = _setup_field_types_cache.get(key)
    if cached and time.time() - cached["ts"] < _SETUP_TTL:
        return cached["types"]

    try:
        access_token, instance_url = get_org_auth(org_id)
        url = (
            f"{instance_url}/services/data/{API_VERSION}"
            f"/sobjects/{setting_type}/describe"
        )
        resp = requests.get(
            url,
            headers={"Authorization": f"Bearer {access_token}",
                     "Accept": "application/json"},
            timeout=30,
        )
    except Exception as e:
        log.warning(
            "$Setup Describe failed (org=%s, type=%s): %s — unset fields stay None",
            org_id or "global", setting_type, e,
        )
        return {}

    if resp.status_code != 200:
        log.warning(
            "$Setup Describe HTTP %d (org=%s, type=%s): %s — unset fields stay None",
            resp.status_code, org_id or "global", setting_type, resp.text[:200],
        )
        return {}

    types = {}
    for field in (resp.json() or {}).get("fields", []):
        name = field.get("name")
        if name:
            types[name] = field.get("type")

    _setup_field_types_cache[key] = {"types": types, "ts": time.time()}
    return types


def _resolve_tier(rows, field, user_id, profile_id, org_default_id):
    """First non-null value across user → profile → org-default. Per FIELD,
    not per ROW — a user-scoped row that's null on this field still falls
    through to the next tier."""
    for owner in (user_id, profile_id, org_default_id):
        if not owner:
            continue
        row = rows.get(owner)
        if row is None:
            continue
        v = row.get(field)
        if v is not None:
            return v
    return None
