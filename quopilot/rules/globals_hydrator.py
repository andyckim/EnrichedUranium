"""Request-time hydration of record['_globals'] for $-references.

Supported families (see SUPPORTED_GLOBALS, the single source of truth):
    $User.<any field>                 — one SOQL against User for the REQUESTING
                                        rep (Id / ProfileId / UserType and any
                                        other referenced field, folded into the
                                        same SELECT)
    $Setup.X__c.Field                 — three-tier SOQL on the hierarchical
                                        custom setting (user → profile → org-default,
                                        first non-null per field wins)
    $Profile.{Id, Name}               — Id is the ProfileId $User already resolves;
                                        Name costs one SOQL against Profile

IDENTITY: $User / $Profile resolve the REQUESTING REP, not the org's credential
holder. `org_credentials` stores ONE refresh token per organization_id (last
OAuth wins), so /services/oauth2/userinfo describes whoever most recently logged
in — using its user_id / profile_id claims as "the running user" would hand every
rep in the org another user's identity. `$Profile.Name != "System Administrator"`
would then resolve False for everyone whenever the credential holder happens to
be an admin, and the rule would fire for NO ONE: a silent false negative, the
exact direction this module exists to kill. Callers therefore pass the verified
`sf_user_id` (server/deps.py `g.sf_user_id`, minted from a Salesforce-verified
login) down from validation._prepare_evaluation_context and cascades.
UserInfo is still used, but only for `organization_id` — org-scoped and
identity-independent — cached per ORG and shared by every rep. Omitting
`sf_user_id` falls back to the credential holder with a WARN; that is expected
only off the request path (tools/replay/verify_bypass.py), never on a request.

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
    user_globals: keyed by (org_id, sf_user_id), TTL ~1h55m (token lifetime).
        One SOQL per REP per refresh-token cycle covering Id/ProfileId/UserType
        plus whatever extra $User fields the org's rules reference; a field
        first referenced later is merged into the same entry by
        _extend_user_fields. The key MUST carry sf_user_id — sharing one entry
        across reps is the identity bug described above.
    org_default: keyed by org_id, TTL ~1h55m. The org's 18-char Id (the
        org-default SetupOwnerId tier), from UserInfo. Org-scoped, so one call
        per org per token cycle amortized across every rep.
    profile: keyed by (org_id, profile_id), TTL ~1h55m. One SOQL per profile
        per token cycle for $Profile.Name. Keyed by profile rather than by rep
        on purpose: two reps on the same profile SHOULD share it.
    setup_values: keyed by (org_id, setting_type, OWNER TUPLE), TTL 300s.
        Stores the raw 3-row query result keyed by SetupOwnerId so the per-field
        tier resolution stays in Python, alongside the SET OF FIELDS that fetch
        asked for — a later request for a different field of the same setting
        must MISS rather than read a row that never carried it. The owner tuple
        (user_id, profile_id, org_default_id) is in the key because $User now
        resolves the REQUESTING REP, so those ids differ per rep and an
        org-scoped key would serve one rep's tier rows to another. Both
        dimensions are load-bearing; see _load_setup_rows.
    setup_field_types: keyed by (org_id, setting_type), TTL 300s. Stores the
        Describe field-type map for the custom-setting object so unset-field
        boolean-vs-null defaulting adds no per-request Describe round-trip.
    negative: keyed per failed fetch, TTL 60s. A permanently-broken $-ref (a
        field the connected app lacks FLS on, a field that doesn't exist on
        User in that org) would otherwise reissue its SOQL on EVERY request —
        and cascades.py hydrates too, so /api/explain would pay it twice. The
        negative entry suppresses the round-trip only; the caller still gets
        ok=False and still degrades with `globals_unavailable`, and the 60s
        window keeps transient failures self-healing.

A relationship-style path ($User.Manager.Email) is NOT one of those cases and
must not be treated as one: `SELECT Manager.Email FROM User WHERE Id = '…'` is
valid SOQL, so Salesforce answers 200 with a NESTED {"Manager": {"Email": …}}
record, `records[0].get("Manager.Email")` is None and the fetch reports ok=True.
That is a silent null under evaluation_status "ok" — precisely what this module
exists to kill — so a dotted $User field segment is classified UNSUPPORTED by
`unsupported_global_paths` instead (see _SINGLE_FIELD_FAMILIES): the rule is
excluded from evaluation and the response says `unsupported_global_ref`.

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
_NEGATIVE_TTL = 60   # backoff window for a fetch that just failed

# {(org_id, sf_user_id) -> {"data": {Id, ProfileId, UserType, ...}, "ts": float}}
_user_globals_cache: dict = {}
# {org_id -> {"id": org's 18-char Id, "ts": float}}
_org_default_cache: dict = {}
# {(org_id, profile_id) -> {"data": {Id, Name}, "ts": float}}
_profile_cache: dict = {}
# {(org_id, setting_type, (user_id, profile_id, org_default_id)) ->
#      {"rows": {SetupOwnerId -> {field -> value}},
#       "fields": {field, ...}, "ts": float}}
# The owner tuple is part of the key: since $User resolves the requesting rep,
# those ids differ per rep. See _load_setup_rows.
_setup_values_cache: dict = {}
# {(org_id, setting_type) -> {"types": {field -> Describe type}, "ts": float}}
_setup_field_types_cache: dict = {}
# {opaque fetch key -> ts of the failure}. See _recently_failed.
_negative_cache: dict = {}


def _recently_failed(key) -> bool:
    """True when this exact fetch failed inside the last _NEGATIVE_TTL seconds.

    Bounds a PERMANENT failure (missing field, no FLS, malformed $-path) to one
    round-trip per minute instead of one per request, without turning a
    TRANSIENT failure into a lasting outage. It never suppresses the fail-loud
    signal: every caller that consults it still returns ok=False, so the
    response still degrades with `globals_unavailable`.
    """
    ts = _negative_cache.get(key)
    if ts is None:
        return False
    if time.time() - ts < _NEGATIVE_TTL:
        return True
    _negative_cache.pop(key, None)
    return False


def _record_failure(key) -> None:
    _negative_cache[key] = time.time()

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
    "User": None,      # one SOQL against User resolves any single field
    "Setup": None,     # three-tier hierarchical custom-setting resolution
    "Profile": frozenset({"Id", "Name"}),
}

# Families mapped to None whose field segment must be a SINGLE field name. A
# dotted remainder there is a relationship traversal ($User.Manager.Email) which
# _fetch_user_fields cannot read back: SF answers 200 with a nested record and
# the flat lookup yields None with ok=True, i.e. a silent null. $Setup is
# deliberately absent — its paths are legitimately $Setup.<Type>.<Field>.
_SINGLE_FIELD_FAMILIES = frozenset({"User"})


def unsupported_global_paths(dotted_paths):
    """Pure. Return the sorted, de-duplicated subset of `dotted_paths` this
    module cannot resolve.

    FAMILY-level for a family we don't hydrate at all ($Permission,
    $CustomMetadata, $Organization, $Label, ...); FIELD-level for a family we
    hydrate only partially ($Profile.Name resolves, $Profile.UserLicenseId does
    not) or one whose dynamic resolver reads a single field only ($User.Email
    resolves, $User.Manager.Email does not). No cache access, no network — it
    reads SUPPORTED_GLOBALS and nothing else, so it is safe to call per rule on
    the hot path.
    """
    out = set()
    for path in dotted_paths or ():
        family, _, rest = path.partition(".")
        if family not in SUPPORTED_GLOBALS:
            out.add(path)
            continue
        fields = SUPPORTED_GLOBALS[family]
        if fields is None:
            if family in _SINGLE_FIELD_FAMILIES and (not rest or "." in rest):
                out.add(path)
            continue
        if rest not in fields:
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


def attach_globals(record, org_id, object_type, sf_user_id=None) -> dict:
    """Populate record['_globals'] with values for every $-reference any rule
    on object_type makes. Mutates record in place. No-op when the index is
    empty. Never raises.

    `sf_user_id` is the VERIFIED Salesforce user id of the rep making the
    request (`g.sf_user_id`, minted at the OAuth callback). $User and $Profile
    resolve against it — see the module docstring's IDENTITY note for why the
    org's credential holder is the wrong answer. Omitting it is supported only
    off the request path and logs a WARN.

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
        _attach_globals(record, org_id, object_type, sf_user_id, status)
    except Exception:
        # The hydrator's contract is that it never raises into the request
        # pipeline (and cascades.py relies on it too). An unexpected failure is
        # still a hydration failure, so report it rather than swallow it.
        log.warning("Globals hydration failed for %s (org=%s)",
                    object_type, org_id, exc_info=True)
        if not status["failed_families"]:
            status["failed_families"].append("unknown")
    return status


def _attach_globals(record, org_id, object_type, sf_user_id, status):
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
        # The org-default SetupOwnerId tier is the only consumer of the org's own
        # Id, so an org referencing $User/$Profile but no $Setup skips that fetch
        # entirely — same "don't pay for a value nobody reads" rule that keeps a
        # pointless failure from being mislabeled globals_unavailable.
        user_data, user_ok = _hydrate_user(
            org_id, sf_user_id, requested,
            need_org_default="Setup" in by_family,
        )
        if not user_ok:
            status["failed_families"].append("User")

    globals_dict = record.get("_globals") or {}

    if "User" in by_family and user_data is not None:
        fields = sorted({p.split(".", 1)[1] for p in by_family["User"]})
        globals_dict["User"] = {f: user_data.get(f) for f in fields}

    if "Profile" in by_family:
        fields = sorted({p.split(".", 1)[1] for p in by_family["Profile"]})
        # $Profile.Id IS the ProfileId $User already resolved, so it costs no
        # call of its own — same "don't pay for a value nobody reads" rule as
        # above. Querying Profile for an org that only references $Profile.Id
        # would also let an unreadable Profile object report
        # `globals_unavailable` and serve None for a value already in hand.
        profile_id = (user_data or {}).get("ProfileId")
        profile_data = {"Id": profile_id}
        if "Name" in fields:
            fetched, profile_ok = _hydrate_profile(org_id, profile_id)
            if not profile_ok:
                status["failed_families"].append("Profile")
            profile_data.update(fetched)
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

# The identity fields every dependent path needs: Id and ProfileId feed the
# $Setup user/profile tiers, ProfileId also feeds $Profile. Fetched together
# with whatever extra $User fields the org references so the rep costs ONE SOQL.
_BASE_USER_FIELDS = ("Id", "ProfileId", "UserType")


def _hydrate_user(org_id, sf_user_id, requested_fields=(), need_org_default=False) -> tuple:
    """Fetch (or return cached) $User values for the REQUESTING REP.

    Returns (data, ok). `data` is keyed by SF $User field names; `ok` is False
    when a fetch actually failed, so the caller can degrade with
    `globals_unavailable` instead of handing the evaluator nulls it cannot tell
    apart from real ones. On failure `data` is whatever we did manage to
    resolve (possibly {}) — partial hydration is the design intent.

    One SOQL against User per rep per token cycle: `_BASE_USER_FIELDS` and every
    field in `requested_fields` go into the same SELECT. `OrganizationId` is not
    a User field — it is org-scoped and comes from the per-org UserInfo cache,
    and only when `need_org_default` says the $Setup org-default tier needs it.

    `sf_user_id` missing means we are off the request path (tools/replay); we
    fall back to the org's credential holder, loudly.
    """
    if not sf_user_id:
        log.warning(
            "No verified Salesforce user id for org=%s — falling back to the org's "
            "CREDENTIAL HOLDER for $User/$Profile. Expected only off the request "
            "path (tools/replay); on a request this resolves another rep's identity.",
            org_id,
        )
        return _hydrate_credential_holder(org_id, requested_fields)

    # OrganizationId is not a column on User — asking SOQL for it 400s the whole
    # SELECT. It is resolved from the per-org UserInfo cache below instead, so it
    # stays out of every User query, including _extend_user_fields'.
    soql_fields = [f for f in requested_fields if f != "OrganizationId"]

    key = (org_id, sf_user_id)
    cached = _user_globals_cache.get(key)
    if cached and time.time() - cached["ts"] < _USER_TTL:
        data, ok = cached["data"], True
    else:
        wanted = set(_BASE_USER_FIELDS) | set(soql_fields)
        fetched, ok = _fetch_user_fields(org_id, sf_user_id, sorted(wanted))
        # The token's `sub` is Salesforce-verified, so Id is known even when the
        # query fails — that keeps the $Setup user tier resolvable.
        data = dict.fromkeys(_BASE_USER_FIELDS)
        data.update(fetched)
        data["Id"] = data.get("Id") or sf_user_id
        if ok:
            # Never cache a failed fetch for the full token cycle — that would
            # pin ProfileId=None for ~2h. The 60s negative cache bounds retries.
            _user_globals_cache[key] = {"data": data, "ts": time.time()}

    if ok:
        # Only worth asking on a cache hit (a later object type referencing a
        # field the first fetch didn't need). A base fetch that just failed has
        # already been reported and negative-cached; re-asking for a subset of
        # the same SELECT only doubles the latency.
        data, ok = _extend_user_fields(org_id, data, soql_fields)

    if need_org_default or "OrganizationId" in requested_fields:
        org_default, org_ok = _hydrate_org_default_id(org_id)
        data["OrganizationId"] = org_default
        ok = ok and org_ok

    return data, ok


def _hydrate_credential_holder(org_id, requested_fields) -> tuple:
    """Legacy identity path: resolve $User from /services/oauth2/userinfo, i.e.
    whoever most recently OAuth'd for this org. Correct ONLY when there is no
    requesting rep (the offline tools/replay harness). Kept working, not silent —
    _hydrate_user logs the fallback before calling here. OrganizationId comes
    free with the UserInfo claims on this path, so there is no separate fetch."""
    key = (org_id, None)
    cached = _user_globals_cache.get(key)
    if cached and time.time() - cached["ts"] < _USER_TTL:
        return _extend_user_fields(org_id, cached["data"], requested_fields)

    info, ok = _fetch_userinfo(org_id)
    if not ok:
        return {}, False

    data = {
        sf_name: info.get(json_key)
        for json_key, sf_name in _USERINFO_TO_SF.items()
    }
    if not data.get("Id"):
        # HTTP 200 with no user_id (or a null body). Every $User field is None,
        # which is indistinguishable from a real null to the evaluator — report
        # it rather than serve silent nulls under evaluation_status: "ok".
        log.warning("UserInfo returned no user_id for org=%s — $User resolves to null", org_id)
        return data, False

    # UserInfo never returns profile_id (see _USERINFO_TO_SF docstring). Without
    # ProfileId we can't query the profile tier of $Setup hierarchical custom
    # settings (nor resolve $Profile at all), so a bypass-wrapped rule whose only
    # Bypass__c row is at the profile level evaluates as null/false and the rule
    # silently doesn't fire — exactly the SF/quopilot disagreement
    # verify_bypass.py surfaced. The fallback is one extra SOQL per token-cycle
    # (~2h), then cached.
    if not data.get("ProfileId"):
        extra, ok = _fetch_user_fields(org_id, data["Id"], ["ProfileId"])
        data.update(extra)

    if ok:
        # Same rule as the rep path: never cache a failed fetch for the full
        # token cycle. Caching it here would pin ProfileId=None for ~2h, and
        # every later call would cache-hit and report ok=True, so $Setup's
        # profile tier would silently drop out under a clean status.
        _user_globals_cache[key] = {"data": data, "ts": time.time()}
        data, ok = _extend_user_fields(org_id, data, requested_fields)
    return data, ok


def _hydrate_org_default_id(org_id) -> tuple:
    """The org's own 18-char Id — the org-default SetupOwnerId tier.

    Org-scoped and identity-independent, so it is cached per ORG and shared by
    every rep: one UserInfo call per org per token cycle, not per rep. This is
    the ONLY thing UserInfo is still trusted for; its user_id / profile_id /
    user_type claims describe the credential holder and must never be read as
    the requesting rep's values. Returns (org_default_id, ok)."""
    cached = _org_default_cache.get(org_id)
    if cached and time.time() - cached["ts"] < _USER_TTL:
        return cached["id"], True

    info, ok = _fetch_userinfo(org_id)
    if not ok:
        return None, False

    org_default = info.get("organization_id")
    if not org_default:
        log.warning("UserInfo returned no organization_id for org=%s — the $Setup "
                    "org-default tier cannot be resolved", org_id)
        _record_failure(("userinfo", org_id))
        return None, False

    _org_default_cache[org_id] = {"id": org_default, "ts": time.time()}
    return org_default, True


def _fetch_userinfo(org_id) -> tuple:
    """GET /services/oauth2/userinfo for the org's stored credentials.
    Returns (claims, ok)."""
    if _recently_failed(("userinfo", org_id)):
        log.warning("Skipping UserInfo for org=%s — it failed within the last %ds",
                    org_id, _NEGATIVE_TTL)
        return {}, False

    try:
        access_token, instance_url = get_org_auth(org_id)
        resp = requests.get(
            f"{instance_url}/services/oauth2/userinfo",
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=30,
        )
    except Exception as e:
        log.warning("UserInfo fetch failed for org=%s: %s", org_id, e)
        _record_failure(("userinfo", org_id))
        return {}, False

    if resp.status_code != 200:
        log.warning("UserInfo HTTP %d for org=%s: %s",
                    resp.status_code, org_id, resp.text[:200])
        _record_failure(("userinfo", org_id))
        return {}, False

    return resp.json() or {}, True


def _extend_user_fields(org_id, data, requested_fields) -> tuple:
    """Fill any requested $User field the first fetch didn't supply — an org whose
    SBQQ__QuoteLine__c rules reference $User.ManagerId after its Quote rules only
    needed $User.Email — with one SOQL against User, merged in place into the
    cached dict so it costs at most one extra round-trip per token cycle.
    Returns (data, ok)."""
    missing = sorted({f for f in requested_fields if f not in data})
    if not missing:
        return data, True

    if not data.get("Id"):
        log.warning("Cannot resolve $User fields %s without a user Id (org=%s)",
                    missing, org_id)
        return data, False

    extra, ok = _fetch_user_fields(org_id, data["Id"], missing)
    data.update(extra)
    return data, ok


def _fetch_user_fields(org_id, user_id, fields) -> tuple:
    """One SOQL against User for the given field API names, scoped to `user_id`.

    Returns ({field: value}, ok). `ok` is False only when the CALL failed —
    a field that came back null is a real null and returns ok=True, because 3VL
    is supposed to propagate that. Conflating the two is what made a transient
    SOQL failure look like an intentional bypass.

    Negative-cached per (org, user, field set): a field that doesn't exist on
    User in this org, or one the connected app has no FLS for, fails the same
    way forever, and re-issuing a timeout=15 SOQL on every request (twice, once
    for the cascade sibling) is tens of seconds of hot-path latency for an answer
    we already have.
    """
    wanted = sorted(set(fields))
    field_list = ", ".join(wanted)
    fail_key = ("user-fields", org_id, user_id, tuple(wanted))
    if _recently_failed(fail_key):
        log.warning("Skipping $User SOQL (user=%s, fields=%s) — it failed within "
                    "the last %ds", user_id, field_list, _NEGATIVE_TTL)
        return {}, False

    try:
        access_token, instance_url = get_org_auth(org_id)
    except Exception as e:
        log.warning("Auth failed resolving $User fields %s (org=%s): %s",
                    field_list, org_id, e)
        _record_failure(fail_key)
        return {}, False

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
        _record_failure(fail_key)
        return {}, False

    if resp.status_code != 200:
        log.warning(
            "$User SOQL HTTP %d (user=%s, fields=%s): %s",
            resp.status_code, user_id, field_list, resp.text[:200],
        )
        _record_failure(fail_key)
        return {}, False

    records = (resp.json() or {}).get("records", [])
    if not records:
        log.warning("$User SOQL returned no row (user=%s, fields=%s)", user_id, field_list)
        _record_failure(fail_key)
        return {}, False
    return {f: records[0].get(f) for f in wanted}, True


# ── $Profile ──

def _hydrate_profile(org_id, profile_id) -> tuple:
    """Resolve $Profile.Name for the running user's profile — one SOQL per
    profile per token cycle, cached the same way.

    Entered ONLY when a rule actually references $Profile.Name: $Profile.Id
    needs no call of its own, it IS the ProfileId _hydrate_user already
    resolved, so the caller fills it in directly and an org referencing only
    $Profile.Id makes zero Profile round-trips.
    Returns (data, ok); ok is False when we couldn't fetch,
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

    if _recently_failed(key):
        log.warning("Skipping $Profile query (org=%s, profile=%s) — it failed "
                    "within the last %ds", org_id, profile_id, _NEGATIVE_TTL)
        return {}, False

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
        _record_failure(key)
        return {}, False

    if resp.status_code != 200:
        log.warning("$Profile HTTP %d (org=%s, profile=%s): %s",
                    resp.status_code, org_id or "global", profile_id, resp.text[:200])
        _record_failure(key)
        return {}, False

    records = (resp.json() or {}).get("records", [])
    if not records:
        log.warning("$Profile query returned no row (org=%s, profile=%s)",
                    org_id or "global", profile_id)
        _record_failure(key)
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

    `ok` is False when a path was malformed, when a fetch failed, OR when a
    field resolved to None while the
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
    ok = True
    for p in setup_paths:
        parts = p.split(".", 2)
        if len(parts) != 3:
            # unsupported_global_paths can't catch this (Setup maps to None, so
            # every arity is "supported"), which makes this the only thing
            # between a malformed path and a silent null: skipping it while
            # reporting ok=True answers with a value we never resolved.
            log.warning("Malformed $Setup path '%s' — expected 3 segments; skipped", p)
            ok = False
            continue
        _, setting_type, field = parts
        by_type[setting_type].append(field)

    result = {}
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
    """Return {SetupOwnerId -> {field -> value}} for the three tiers. Returns
    None on fetch failure so the caller can omit the type. Returns {} when SF
    returns zero rows — a real "no records exist" answer, not an error.

    The cache is scoped on TWO dimensions, and both are load-bearing:

    OWNER. The key carries the three SetupOwnerIds, because since `$User`
    resolves the REQUESTING REP those ids differ per rep. An org-scoped key
    would serve rep A's rows to rep B: `_resolve_tier` looks up B's own ids,
    finds nothing in A's rows, and falls through to the org default — so a rep
    with a user-level `Bypass__c` row loses their bypass (a false positive), and
    the mirror case (org default true, the rep's own row false) is a silent
    false negative. Both under evaluation_status "ok", because the fetch
    succeeded. `org_default_id` is in the key too: it is constant per org while
    UserInfo is healthy, but it is None when that fetch failed, and an entry
    queried WITHOUT the org tier must not later be served as if it had one.

    FIELD. The entry records which fields its rows were projected from, and a
    request for a field outside that set is a MISS. The key can't be per-field
    (that would fragment one query per field), but serving rows that never
    carried the requested column reads the same way as a missing owner row: a
    silent None, or a wrong False for a boolean whose row actually exists.
    Reachable because hydration is driven by the per-OBJECT-TYPE
    global_ref_index, so SBQQ__Quote__c and SBQQ__QuoteLine__c can reference
    different fields of the same Bypass__c setting inside one TTL window. The
    re-fetch asks for the UNION, so the field set only ever grows and the entry
    converges."""
    owners = (user_id, profile_id, org_default_id)
    key = (org_id, setting_type, owners)
    fail_key = ("setup-rows", org_id, setting_type, owners)
    wanted = set(fields)
    cached = _setup_values_cache.get(key)
    if cached and time.time() - cached["ts"] < _SETUP_TTL:
        if wanted <= cached["fields"]:
            return cached["rows"]
        wanted |= cached["fields"]

    if _recently_failed(fail_key):
        log.warning("Skipping $Setup query (org=%s, type=%s) — it failed within "
                    "the last %ds", org_id, setting_type, _NEGATIVE_TTL)
        return None

    owner_ids = [oid for oid in owners if oid]
    in_list = ", ".join(f"'{oid}'" for oid in owner_ids)
    field_list = ", ".join(["SetupOwnerId"] + sorted(wanted))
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
        _record_failure(fail_key)
        return None

    if resp.status_code != 200:
        log.warning(
            "$Setup HTTP %d (org=%s, type=%s): %s",
            resp.status_code, org_id or "global", setting_type, resp.text[:200],
        )
        _record_failure(fail_key)
        return None

    rows = {}
    for record in (resp.json() or {}).get("records", []):
        owner = record.get("SetupOwnerId")
        if not owner:
            continue
        rows[owner] = {f: record.get(f) for f in wanted}

    _setup_values_cache[key] = {"rows": rows, "fields": wanted, "ts": time.time()}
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

    if _recently_failed(("setup-describe", org_id, setting_type)):
        return {}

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
        _record_failure(("setup-describe", org_id, setting_type))
        return {}

    if resp.status_code != 200:
        log.warning(
            "$Setup Describe HTTP %d (org=%s, type=%s): %s — unset fields stay None",
            resp.status_code, org_id or "global", setting_type, resp.text[:200],
        )
        _record_failure(("setup-describe", org_id, setting_type))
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
