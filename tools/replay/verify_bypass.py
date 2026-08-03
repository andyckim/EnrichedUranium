"""Convergence check for the $Setup bypass pattern, end-to-end.

One command that exercises Phase 3 against live Salesforce: triggers an inner
branch on the test Quote, captures SF's verdict, runs the same record through
quopilot (with attach_globals on so $-refs actually hydrate), and reports
whether the two agree.

    .venv/bin/python -m tools.replay.verify_bypass                # current state
    .venv/bin/python -m tools.replay.verify_bypass --matrix       # missing/false/true
    .venv/bin/python -m tools.replay.verify_bypass --bypass false # force one state
    .venv/bin/python -m tools.replay.verify_bypass --matrix --yes # skip the prompt

Matrix mode mutates Bypass__c records in the org (delete-all for 'missing',
upsert for 'false'/'true'). Single-run mode is read-only on the org's bypass
state. Either way, the test Quote is reset to CLEAN_BASELINE before exit.

Trigger: Status=Rejected on the baseline (Primary=true) quote — fires the
Comp_test "primary + rejected status" branch when bypass=false, and is the
simplest single-field change that exercises a bypass-wrapped inner branch.
"""

import argparse
import json
import subprocess
import sys

from quopilot.rules import globals_hydrator
from quopilot.rules.formula import evaluate, parse_formula
from quopilot.storage import cache

from . import config, sf_oracle

SETTING_TYPE = "Bypass__c"
BYPASS_FIELD = "Bypass_Validation__c"
DEFAULT_TRIGGER = {"SBQQ__Status__c": "Rejected"}


def _run_sf(args, ok_codes=(0,)):
    """Run an `sf` CLI command (with --target-org appended). Returns CompletedProcess.
    On unexpected exit code, prints stderr/stdout and re-raises so the caller can
    fail loudly — these are destructive ops we don't want to swallow silently."""
    cmd = ["sf"] + args + ["--target-org", config.ORG]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode not in ok_codes:
        sys.stderr.write(
            f"sf failed (rc={proc.returncode}): {' '.join(cmd)}\n"
            f"  stdout: {proc.stdout[:400]}\n  stderr: {proc.stderr[:400]}\n"
        )
        raise RuntimeError(f"sf command failed: rc={proc.returncode}")
    return proc


def _query(soql):
    """SOQL → records list. None on failure (object may not exist)."""
    proc = subprocess.run(
        ["sf", "api", "request", "rest",
         f"/services/data/v{config.API_VERSION}/query/?q={soql.replace(' ', '+')}",
         "--target-org", config.ORG],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout).get("records", [])
    except json.JSONDecodeError:
        return None


def _userinfo():
    """{user_id, profile_id, organization_id, ...} or None on failure."""
    proc = subprocess.run(
        ["sf", "api", "request", "rest", "/services/oauth2/userinfo",
         "--target-org", config.ORG],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None


# ── Bypass-state mutation ───────────────────────────────────────────────────

def _list_bypass_records():
    soql = f"SELECT Id,SetupOwnerId,{BYPASS_FIELD} FROM {SETTING_TYPE}"
    return _query(soql)


def _delete_record(record_id):
    _run_sf(["data", "delete", "record",
             "--sobject", SETTING_TYPE, "--record-id", record_id])


def _create_record(setup_owner_id, bypass_value):
    _run_sf(["data", "create", "record",
             "--sobject", SETTING_TYPE,
             "--values", f"SetupOwnerId={setup_owner_id} {BYPASS_FIELD}={bypass_value}"])


def _update_record(record_id, bypass_value):
    _run_sf(["data", "update", "record",
             "--sobject", SETTING_TYPE, "--record-id", record_id,
             "--values", f"{BYPASS_FIELD}={bypass_value}"])


def _set_bypass_state(state, ids):
    """Bring Bypass__c records to the requested matrix state. Idempotent.

    'missing'  → delete every Bypass__c row (3-tier resolves to null everywhere)
    'false'    → drop user/profile rows, ensure org-default = false
    'true'     → ensure org-default exists, upsert user-scoped row = true so
                 the running user sees true regardless of org default
    """
    existing = _list_bypass_records() or []
    by_owner = {r["SetupOwnerId"]: r for r in existing}
    org_id = ids["org"]
    user_id = ids["user"]

    if state == "missing":
        for r in existing:
            _delete_record(r["Id"])
        return

    if state == "false":
        for r in existing:
            if r["SetupOwnerId"] != org_id:
                _delete_record(r["Id"])
        org_row = by_owner.get(org_id)
        if org_row is None:
            _create_record(org_id, "false")
        elif bool(org_row.get(BYPASS_FIELD)) is not False:
            _update_record(org_row["Id"], "false")
        return

    if state == "true":
        if by_owner.get(org_id) is None:
            _create_record(org_id, "false")
        user_row = by_owner.get(user_id)
        if user_row is None:
            _create_record(user_id, "true")
        elif bool(user_row.get(BYPASS_FIELD)) is not True:
            _update_record(user_row["Id"], "true")
        return


# ── quopilot evaluator that runs through the Phase 3 hydrator ──────────────

def _quopilot_fires(after_fields, before_fields=None):
    """Like quopilot_oracle.fired_rules, but ALSO calls attach_globals so the
    $-reference hydration path (Phase 3) is exercised end-to-end. Clears the
    hydrator's in-process TTL caches first so each matrix iteration sees the
    bypass state we JUST set, not the last cached value."""
    before = {**config.CLEAN_BASELINE, **(before_fields or {})}
    current = {**before, **after_fields}

    record = dict(current)
    record["attributes"] = {"type": config.OBJECT_TYPE}
    record["Id"] = config.TEST_QUOTE_ID
    record["_field_types"] = cache.load_field_types(
        config.OBJECT_TYPE, org_id=config.ORG_ID) or {}
    record["_prior"] = before

    globals_hydrator._user_globals_cache.clear()
    globals_hydrator._setup_values_cache.clear()
    # A 60s failure backoff would otherwise make a later iteration reuse an
    # earlier one's failure instead of re-reading the bypass state.
    globals_hydrator._negative_cache.clear()
    # No sf_user_id off the request path: the hydrator falls back to the org's
    # credential holder (with a WARN), which IS the right identity here — the
    # harness authenticates as that user.
    globals_hydrator.attach_globals(record, config.ORG_ID, config.OBJECT_TYPE)

    fired = set()
    for rule in cache.load_validation_rules(config.OBJECT_TYPE, org_id=config.ORG_ID) or []:
        try:
            if evaluate(parse_formula(rule["formula"]), record, is_new=False):
                fired.add(rule["name"])
        except Exception:
            pass
    return fired


# ── Reporting ───────────────────────────────────────────────────────────────

def _print_row(state, sf_fired, qp_fired):
    agree = sf_fired == qp_fired
    badge = "PASS" if agree else "FAIL"
    print(f"  [{badge}] bypass={state:8s} sf={sorted(sf_fired) or '<none>'}")
    print(f"             qp={sorted(qp_fired) or '<none>'}")
    if not agree:
        only_sf = sf_fired - qp_fired
        only_qp = qp_fired - sf_fired
        if only_sf:
            print(f"             SF-only:       {sorted(only_sf)}")
        if only_qp:
            print(f"             quopilot-only: {sorted(only_qp)}")


def _expected_for_matrix_state(state):
    """Quick reference for what the user should expect, printed alongside the
    actual result. Based on Phase 1's BypassWrappedRuleTests truth table."""
    return {
        "missing": "rule does NOT fire (3VL fail-safe — same as admin bypass)",
        "false":   "rule FIRES on inner-branch match (normal behavior)",
        "true":    "rule does NOT fire (admin escape)",
    }.get(state, "")


# ── Main ────────────────────────────────────────────────────────────────────

def _resolve_ids():
    """Pull running-user IDs from /services/oauth2/userinfo + a fallback SOQL
    for ProfileId (UserInfo doesn't include it). The matrix only requires user
    and org IDs (the 'true' state sets a user-scoped row), so a missing
    ProfileId is non-fatal — we just can't test profile-scoped bypass cases."""
    info = _userinfo()
    if not info:
        return None
    user_id = info.get("user_id")
    org_id = info.get("organization_id")
    if not (user_id and org_id):
        return None
    profile_id = info.get("profile_id")
    if not profile_id and user_id:
        rows = _query(f"SELECT ProfileId FROM User WHERE Id = '{user_id}'") or []
        if rows:
            profile_id = rows[0].get("ProfileId")
    return {"user": user_id, "profile": profile_id, "org": org_id}


def _index_references_bypass():
    """True iff some rule on OBJECT_TYPE actually references $Setup.Bypass__c.X.
    Skips the verification with a helpful message when the index is empty."""
    paths = cache.load_global_ref_index(config.OBJECT_TYPE, org_id=config.ORG_ID) or []
    return any(p.startswith(f"Setup.{SETTING_TYPE}.") for p in paths)


def main(argv=None):
    p = argparse.ArgumentParser(description="Verify the $Setup bypass pattern end-to-end")
    p.add_argument("--matrix", action="store_true",
                   help="Run all three bypass states (missing/false/true) and report a table")
    p.add_argument("--bypass", choices=["missing", "false", "true"],
                   help="Force the bypass to one state before verifying (default: leave as-is)")
    p.add_argument("--yes", action="store_true",
                   help="Skip the destructive-op confirmation prompt for --matrix")
    args = p.parse_args(argv)

    # Pre-flight: the custom-setting type must exist or every query bombs.
    if _list_bypass_records() is None:
        print(f"ERROR: {SETTING_TYPE} custom-setting type isn't queryable in org "
              f"{config.ORG_ID}.", file=sys.stderr)
        print(f"  Create it: Setup → Custom Settings → New (Hierarchy), with a "
              f"Checkbox field {BYPASS_FIELD}.", file=sys.stderr)
        return 1

    # Pre-flight: some rule must actually reference $Setup.Bypass__c.* or there's
    # nothing for the hydrator to differ on.
    if not _index_references_bypass():
        print(f"ERROR: no rule on {config.OBJECT_TYPE} references $Setup.{SETTING_TYPE}.*",
              file=sys.stderr)
        print("  Run `curl -X POST 'http://localhost:5001/api/sync-validation-rules"
              f"?objectType={config.OBJECT_TYPE}'` to refresh the index, or edit a "
              "rule to add the bypass wrapper first.", file=sys.stderr)
        return 1

    ids = _resolve_ids()
    if not ids:
        print("ERROR: couldn't resolve user_id / organization_id via "
              "/services/oauth2/userinfo.", file=sys.stderr)
        return 1
    records = _list_bypass_records() or []
    print(f"Running as: user={ids['user']}, profile={ids['profile'] or '<not resolved>'}, "
          f"org={ids['org']}")
    print(f"Current Bypass__c rows: {len(records)}")

    # Single-shot, current-state mode (read-only on the org).
    if not args.matrix and args.bypass is None:
        print("\nMode: single-shot against the org's current bypass state.")
        print(f"Trigger: {DEFAULT_TRIGGER}\n")
        sf_fired = sf_oracle.fired_rules(DEFAULT_TRIGGER)
        qp_fired = _quopilot_fires(DEFAULT_TRIGGER)
        _print_row("current", sf_fired, qp_fired)
        sf_oracle.reset_to_baseline()
        return 0 if sf_fired == qp_fired else 1

    # Destructive modes: matrix or --bypass <state>.
    states = ("missing", "false", "true") if args.matrix else (args.bypass,)
    if args.matrix and not args.yes:
        print("\nMatrix mode will MUTATE Bypass__c records (delete-all, then upsert)")
        print(f"  in org {config.ORG_ID}.")
        resp = input("Proceed? [y/N] ").strip().lower()
        if resp not in ("y", "yes"):
            print("Aborted.")
            return 1

    print(f"\nVerifying bypass states: {list(states)}")
    print(f"Trigger: {DEFAULT_TRIGGER}\n")
    all_agree = True
    for state in states:
        print(f"  → setting bypass to {state!r}  ({_expected_for_matrix_state(state)})")
        _set_bypass_state(state, ids)
        sf_fired = sf_oracle.fired_rules(DEFAULT_TRIGGER)
        qp_fired = _quopilot_fires(DEFAULT_TRIGGER)
        _print_row(state, sf_fired, qp_fired)
        if sf_fired != qp_fired:
            all_agree = False

    # Leave the org at the common production state: org-default exists at false,
    # no user/profile overrides. Then reset the quote.
    print("\nRestoring bypass to org-default=false (production-typical state)...")
    _set_bypass_state("false", ids)
    sf_oracle.reset_to_baseline()
    print(f"\nResult: {'PASS' if all_agree else 'FAIL'} — "
          f"{'quopilot matches SF across all states' if all_agree else 'see disagreement rows above'}")
    return 0 if all_agree else 1


if __name__ == "__main__":
    sys.exit(main())
