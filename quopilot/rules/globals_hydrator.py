"""Request-time hydration of record['_globals'] for $-references.

Supported families (see SUPPORTED_GLOBALS, the single source of truth):
    $User.<any field>                 — the four /services/oauth2/userinfo claims
                                        directly, anything else via one SOQL
                                        against User
    $Setup.X__c.Field                 — three-tier SOQL on the hierarchical
                                        custom setting (user → profile → org-default,
                                        first non-null per field wins)
    $Profile.{Id, Name}               — Id is the ProfileId $User already resolves;
                                        Name costs one SOQL against Profile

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

Failure mode: REPORTED, not silent. A failed UserInfo / SOQL call still
resolves every path in that family to None and continues (we never raise into
the request pipeline), but the family is now named in the returned status's
`failed_families`, and validation.py turns that into
`degraded_reason: "globals_unavailable"`. A failed / unavailable Describe means
we can't tell an unset Checkbox (SF stores false) from a genuine null, so any
unset $Setup field in that call is reported the same way rather than guessed at.
Reporting matters because the 3VL evaluator propagates a null through NOT/AND/OR:
`AND(NOT($Setup.Bypass__c.X), cond)` collapses to None and the rule silently
never fires. That is a green quote produced by a transient SOQL failure, which
is exactly what the fail-loud contract exists to prevent.

Caches (in-process, per worker):
    user_globals: keyed by org_id, TTL ~1h55m (token lifetime). One UserInfo
        call per user per refresh-token cycle, plus at most one SOQL for
        whatever fields UserInfo doesn't carry (merged into the same entry).
    profile: keyed by (org_id, profile_id), TTL ~1h55m. One SOQL per profile
        per token cycle for $Profile.Name.
    setup_values: keyed by (org_id, setting_type), TTL 300s. Stores the raw
        3-row query result keyed by SetupOwnerId so the per-field tier
        resolution stays in Python.
    setup_field_types: keyed by (org_id, setting_type), TTL 300s. Stores the
        Describe field-type map for the custom-setting object so unset-field
        boolean-vs-null defaulting adds no per-request Describe round-trip.

$Permission and $CustomMetadata (and the whole open set — $Organization,
$Label, $System, $Api, $Site, $RecordType, ...) are NOT implemented. They are
NOT silently null any more: `unsupported_global_paths` names them,
validation.py excludes the rules that reference them from evaluation entirely,
and the response carries `degraded_reason: "unsupported_global_ref"` plus
`unchecked_rules`. Whoever implements $Permission must resolve an unassigned
custom permission to False, not None — same lesson as the $Setup checkbox.
"""

import logging
import time
from collections import defaultdict

import requests

from quopilot.salesforce.api import API_VERSION
from quopilot.salesforce.auth import get_org_auth
from quopilot.storage import cache

log = logging.getLogger("quopilot.rules.globals_hydrator")

# Token lifetime is ~2h; cache UserInfo for slightly less to stay clear of
# the refresh window.
_USER_TTL = 6900   # 1h55m
_SETUP_TTL = 300   # 5 min

# {org_id -> {"data": {Id, ProfileId, UserType, OrganizationId, ...}, "ts": float}}
_user_globals_cache: dict = {}
# {(org_id, profile_id) -> {"data": {Id, Name}, "ts": float}}
_profile_cache: dict = {}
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

# Field-granular coverage map — the single source of truth for "can this module
# resolve that path?", read by unsupported_global_paths and (through it) by
# validation._partition_unevaluatable_rules.
#
# A frozenset means the family is only PARTIALLY supported and lists exactly
# which fields resolve. None means every field of the family resolves.
#
# Field granularity is load-bearing, not pedantry: a family-level allowlist would
# call $Profile.UserLicenseId "supported" because $Profile is in the map, hand
# the evaluator a null, and reintroduce the exact silent-miss this contract
# exists to kill. $User is None only because _extend_user_fields resolves
# arbitrary fields via SOQL — a fetch that then fails is reported through
# `failed_families`, never as a silent null.
SUPPORTED_GLOBALS: dict = {
    "User": None,      # UserInfo projection + one-shot SOQL for anything else
    "Setup": None,     # three-tier hierarchical custom-setting resolution
    "Profile": frozenset({"Id", "Name"}),
}


def unsupported_global_paths(dotted_paths):
    """Pure. Return the sorted, de-duplicated subset of `dotted_paths` this
    module cannot resolve.

    FAMILY-level for a family we don't hydrate at all ($Permission,
    $CustomMetadata, $Organization, $Label, ...); FIELD-level for a family we
    hydrate only partially ($Profile.Name resolves, $Profile.UserLicenseId does
    not). No cache access, no network — it reads SUPPORTED_GLOBALS and nothing
    else, so it is safe to call per rule on the hot path.
    """
    out = set()
    for path in dotted_paths or ():
        family, _, rest = path.partition(".")
        if family not in SUPPORTED_GLOBALS:
            out.add(path)
            continue
        fields = SUPPORTED_GLOBALS[family]
        if fields is None:
            continue
        # Compare the first segment after the family: every partially-supported
        # family today is 2 segments, but slicing keeps 3-segment paths honest.
        if rest.split(".", 1)[0] not in fields:
            out.add(path)
    return sorted(out)


def _group_by_family(dotted_paths):
    """Split flat dotted paths into a family -> [paths] map. The single piece
    of "what is a family" knowledge in the codebase outside the dispatcher."""
    out = defaultdict(list)
    for p in dotted_paths:
        family = p.split(".", 1)[0]
        out[family].append(p)
    return dict(out)


def attach_globals(record, org_id, object_type) -> dict:
    """Populate record['_globals'] with values for every $-reference any rule
    on object_type makes. Mutates record in place. No-op when the index is
    empty. Never raises.

    Returns a status dict the caller uses to fail loud:
        {'unsupported': [dotted paths this module cannot resolve],
         'failed_families': [families whose hydration actually FAILED]}

    The two are deliberately distinct, for the same reason `llm_status` splits
    `failed` from `no_api_key`: "we never built $Permission" is permanent and
    the honest answer is "this rule wasn't checked", while "the $Setup SOQL
    500'd" is transient and the honest answer is "retry". Collapsing them makes
    the retry advice wrong in one direction or the other.
    """
    status: dict = {"unsupported": [], "failed_families": []}
    try:
        _attach_globals(record, org_id, object_type, status)
    except Exception:
        # The hydrator's contract is that it never raises into the request
        # pipeline (and cascades.py relies on it too). An unexpected failure is
        # still a hydration failure, so report it rather than swallow it.
        log.warning("Globals hydration failed for %s (org=%s)",
                    object_type, org_id, exc_info=True)
        if not status["failed_families"]:
            status["failed_families"].append("unknown")
    return status


def _attach_globals(record, org_id, object_type, status):
    """The body of attach_globals; see its docstring. Split out so the
    never-raises guarantee is one wrapper rather than a try in every branch."""
    paths = cache.load_global_ref_index(object_type, org_id=org_id)
    if not paths:
        return

    status["unsupported"] = unsupported_global_paths(paths)
    if status["unsupported"]:
        # The rules referencing these are excluded from evaluation upstream and
        # named in `unchecked_rules`; this log is the operator-side breadcrumb.
        log.warning(
            "Unsupported $-reference path(s) for %s: %s — rules referencing them "
            "are not evaluated",
            object_type, status["unsupported"],
        )

    # Dispatch on the SUPPORTED paths only. Fetching for a path we can't resolve
    # would cost a round-trip for a value nobody reads, and — worse — a failure
    # on that pointless fetch would report `globals_unavailable` ("retry") for an
    # org whose real problem is `unsupported_global_ref` ("we never built this").
    # An org referencing only $Profile.UserLicenseId makes zero Salesforce calls.
    unsupported = set(status["unsupported"])
    by_family = _group_by_family([p for p in paths if p not in unsupported])
    if not by_family:
        return

    # $User hydration is also a prerequisite for $Setup (need user_id +
    # profile_id + org_id for tier lookup) and for $Profile (need ProfileId),
    # so call it whenever either is referenced even if no $User.* path is.
    user_data = None
    needs_user = bool({"User", "Setup", "Profile"} & set(by_family))
    if needs_user:
        requested = sorted({p.split(".", 1)[1] for p in by_family.get("User", ())})
        user_data, user_ok = _hydrate_user(org_id, requested)
        if not user_ok:
            status["failed_families"].append("User")

    globals_dict = record.get("_globals") or {}

    if "User" in by_family and user_data is not None:
        fields = sorted({p.split(".", 1)[1] for p in by_family["User"]})
        globals_dict["User"] = {f: user_data.get(f) for f in fields}

    if "Profile" in by_family:
        profile_data, profile_ok = _hydrate_profile(org_id, (user_data or {}).get("ProfileId"))
        if not profile_ok:
            status["failed_families"].append("Profile")
        fields = sorted({p.split(".", 1)[1] for p in by_family["Profile"]})
        globals_dict["Profile"] = {f: profile_data.get(f) for f in fields}

    if "Setup" in by_family:
        setup_data, setup_ok = _hydrate_setup(org_id, by_family["Setup"], user_data or {})
        if not setup_ok:
            status["failed_families"].append("Setup")
        if setup_data:
            globals_dict["Setup"] = setup_data

    if globals_dict:
        record["_globals"] = globals_dict


# ── $User ──

def _hydrate_user(org_id, requested_fields=()) -> tuple:
    """Fetch (or return cached) $User values for the running user.

    Returns (data, ok). `data` is keyed by SF $User field names; `ok` is False
    when a fetch actually failed, so the caller can degrade with
    `globals_unavailable` instead of handing the evaluator nulls it cannot tell
    apart from real ones. On failure `data` is whatever we did manage to
    resolve (possibly {}) — partial hydration is the design intent.

    `requested_fields` are the $User fields the org's rules actually reference.
    The four UserInfo claims come back directly; anything else costs one SOQL,
    merged into the same cache entry (see _extend_user_fields).
    """
    cached = _user_globals_cache.get(org_id)
    if cached and time.time() - cached["ts"] < _USER_TTL:
        return _extend_user_fields(org_id, cached["data"], requested_fields)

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
        return {}, False

    if resp.status_code != 200:
        log.warning(
            "UserInfo HTTP %d for org=%s: %s",
            resp.status_code, org_id or "global", resp.text[:200],
        )
        return {}, False

    info = resp.json() or {}
    data = {
        sf_name: info.get(json_key)
        for json_key, sf_name in _USERINFO_TO_SF.items()
    }

    ok = True
    # UserInfo never returns profile_id (see _USERINFO_TO_SF docstring). Without
    # ProfileId we can't query the profile tier of $Setup hierarchical custom
    # settings (nor resolve $Profile at all), so a bypass-wrapped rule whose only
    # Bypass__c row is at the profile level evaluates as null/false and the rule
    # silently doesn't fire — exactly the SF/quopilot disagreement
    # verify_bypass.py surfaced. The fallback is one extra SOQL per token-cycle
    # (~2h), then cached.
    if data.get("Id") and not data.get("ProfileId"):
        extra, ok = _fetch_user_fields(access_token, instance_url, data["Id"], ["ProfileId"])
        data.update(extra)

    _user_globals_cache[org_id] = {"data": data, "ts": time.time()}
    data, extend_ok = _extend_user_fields(org_id, data, requested_fields)
    return data, (ok and extend_ok)


def _extend_user_fields(org_id, data, requested_fields) -> tuple:
    """Fill any requested $User field the UserInfo projection didn't supply
    ($User.Email, $User.ManagerId, a custom field, ...) with one SOQL against
    User, merged in place into the cached dict so it costs at most one extra
    round-trip per token cycle. Returns (data, ok)."""
    missing = sorted({f for f in requested_fields if f not in data})
    if not missing:
        return data, True

    if not data.get("Id"):
        log.warning("Cannot resolve $User fields %s without a user Id (org=%s)",
                    missing, org_id or "global")
        return data, False

    try:
        access_token, instance_url = get_org_auth(org_id)
    except Exception as e:
        log.warning("Auth failed resolving $User fields %s (org=%s): %s",
                    missing, org_id or "global", e)
        return data, False

    extra, ok = _fetch_user_fields(access_token, instance_url, data["Id"], missing)
    data.update(extra)
    return data, ok


def _fetch_user_fields(access_token, instance_url, user_id, fields) -> tuple:
    """One SOQL against User for the given field API names.

    Returns ({field: value}, ok). `ok` is False only when the CALL failed —
    a field that came back null is a real null and returns ok=True, because 3VL
    is supposed to propagate that. Conflating the two is what made a transient
    SOQL failure look like an intentional bypass.

    Generalized from the ProfileId-only fallback: UserInfo carries just the four
    _USERINFO_TO_SF claims, so every other $User field lands here.
    """
    wanted = sorted(set(fields))
    field_list = ", ".join(wanted)
    try:
        url = f"{instance_url}/services/data/{API_VERSION}/query/"
        resp = requests.get(
            url,
            headers={"Authorization": f"Bearer {access_token}",
                     "Accept": "application/json"},
            params={"q": f"SELECT {field_list} FROM User WHERE Id = '{user_id}'"},
            timeout=15,
        )
    except Exception as e:
        log.warning("$User SOQL failed (user=%s, fields=%s): %s", user_id, field_list, e)
        return {}, False

    if resp.status_code != 200:
        log.warning(
            "$User SOQL HTTP %d (user=%s, fields=%s): %s",
            resp.status_code, user_id, field_list, resp.text[:200],
        )
        return {}, False

    records = (resp.json() or {}).get("records", [])
    if not records:
        log.warning("$User SOQL returned no row (user=%s, fields=%s)", user_id, field_list)
        return {}, False
    return {f: records[0].get(f) for f in wanted}, True


# ── $Profile ──

def _hydrate_profile(org_id, profile_id) -> tuple:
    """Resolve $Profile.{Id, Name} for the running user's profile.

    $Profile.Id needs no call of its own — it IS the ProfileId _hydrate_user
    already resolves. $Profile.Name costs one SOQL per profile per token cycle,
    cached the same way. Returns (data, ok); ok is False when we couldn't fetch,
    so a profile-gated rule degrades instead of collapsing to the wrong boolean
    ($Profile.Name != "…" against a null resolves to a definite True and would
    otherwise fire for everyone).
    """
    if not profile_id:
        log.warning("Cannot hydrate $Profile without a ProfileId (org=%s)", org_id or "global")
        return {}, False

    key = (org_id, profile_id)
    cached = _profile_cache.get(key)
    if cached and time.time() - cached["ts"] < _USER_TTL:
        return cached["data"], True

    try:
        access_token, instance_url = get_org_auth(org_id)
        url = f"{instance_url}/services/data/{API_VERSION}/query/"
        resp = requests.get(
            url,
            headers={"Authorization": f"Bearer {access_token}",
                     "Accept": "application/json"},
            params={"q": f"SELECT Name FROM Profile WHERE Id = '{profile_id}'"},
            timeout=15,
        )
    except Exception as e:
        log.warning("$Profile fetch failed (org=%s, profile=%s): %s",
                    org_id or "global", profile_id, e)
        return {}, False

    if resp.status_code != 200:
        log.warning("$Profile HTTP %d (org=%s, profile=%s): %s",
                    resp.status_code, org_id or "global", profile_id, resp.text[:200])
        return {}, False

    records = (resp.json() or {}).get("records", [])
    if not records:
        log.warning("$Profile query returned no row (org=%s, profile=%s)",
                    org_id or "global", profile_id)
        return {}, False

    data = {"Id": profile_id, "Name": records[0].get("Name")}
    _profile_cache[key] = {"data": data, "ts": time.time()}
    return data, True


# ── $Setup ──

def _hydrate_setup(org_id, setup_paths, user_data) -> tuple:
    """For each $Setup.X__c.Field path, three-tier-resolve the value and
    return (nested {setting_type: {field: value}} dict, ok).

    setup_paths come in as ["Setup.Bypass__c.X", "Setup.Bypass__c.Y", ...].
    Group by setting_type, then for each type fetch (or cache-hit) the raw
    rows for the three relevant SetupOwnerIds and resolve per-field.

    `ok` is False when a fetch failed OR when a field resolved to None while the
    Describe that decides boolean-vs-null defaulting was unavailable — in that
    case we genuinely cannot tell an unset Checkbox (SF stores false) from a
    real null, and guessing None reintroduces the null-poisoning bug the
    boolean default closed."""
    user_id = user_data.get("Id")
    profile_id = user_data.get("ProfileId")
    org_default_id = user_data.get("OrganizationId")
    if not (user_id or profile_id or org_default_id):
        log.warning(
            "Cannot hydrate $Setup without user/profile/org IDs (org=%s) — "
            "UserInfo likely failed; paths resolve to None",
            org_id or "global",
        )
        return {}, False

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
    ok = True
    for setting_type, fields in by_type.items():
        fields = sorted(set(fields))
        rows = _load_setup_rows(org_id, setting_type, fields,
                                user_id, profile_id, org_default_id)
        if rows is None:
            # Fetch failed → omit the type. The paths resolve to None and 3VL
            # handles it, but the caller must degrade rather than serve that
            # null as an answer.
            ok = False
            continue
        field_types = _load_setting_field_types(org_id, setting_type)
        resolved = {}
        for f in fields:
            v = _resolve_tier(rows, f, user_id, profile_id, org_default_id)
            if v is None:
                if not field_types:
                    # Describe unavailable: we can't tell an unset Checkbox
                    # (SF stores false) from a genuine null. Report instead of
                    # guessing — guessing None is the null-poisoning bug.
                    ok = False
                elif field_types.get(f) == "boolean":
                    # SF stores an unset hierarchy Checkbox as false, not null.
                    # Only booleans default; all other unset types stay None.
                    v = False
            resolved[f] = v
        result[setting_type] = resolved
    return result, ok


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
