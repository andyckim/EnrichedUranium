"""Build a dataset version from the production llm_fallback_events log.

    .venv/bin/python -m tools.eval.extract --days 30 --out v1

llm_fallback_events is the source of truth because it is the only place that
records the real production distribution of hard cases, with no dedup. Two joins
happen here and only here (this is the one component that needs Mongo):

  - **formula** — not in the log. Joined from cache.load_validation_rules by
    rule_name, exactly as jira.py:_resolve_rule_field_apis does, then STORED in
    the case so the dataset stays reproducible after the org edits the rule.
  - **label map** — cache.load_field_metadata, narrowed to the branch's fields
    (plus the org's other labels, schema-only, for the groundedness check).

Privacy (report §8). Values arrive already branch-scoped and masked by the
writer; extraction re-applies privacy.mask_record with the branch allowlist
(idempotent, and it means a dataset built from a log written under a laxer mode
still lands under the current one), then drops org_id, salesforce_user_id and
record_id from the emitted case. dataset.assert_clean enforces that on write.

Rows written before the eval_capsule shipped have no _prior / _field_types /
is_new. Those are tagged capsule="reconstructed" and get a narrow prior derived
the way tools/replay/record_gen does — flip the changed field off the current
value — which is enough for ISCHANGED but is a GUESS, so the differ reports
their verdicts in a separate column and never blends them into the headline.
Reconstructed cases that still don't reproduce the original fire are dropped.
"""

import argparse
import subprocess
import sys

from quopilot.privacy import mask_record
from quopilot.rules.formula import (
    extract_fields,
    extract_prior_value_fields,
    flatten_or,
    parse_formula,
)
from quopilot.storage import cache
from quopilot.storage.db import get_llm_fallback_events

from . import dataset, engine
from .dataset import Case

# Sentinel used when reconstructing a missing prior for a text-ish field: any
# value that differs from the current one makes ISCHANGED true, and the actual
# content is unknowable.
_RECONSTRUCTED_PRIOR = "__QP_PRIOR_UNKNOWN__"


def _git_sha():
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"],
                                       stderr=subprocess.DEVNULL).decode().strip()
    except Exception:
        return None


def fetch_rows(days, limit, org_id=None):
    """Read recent fallback rows, newest first."""
    from datetime import datetime, timedelta, timezone
    since = datetime.now(timezone.utc) - timedelta(days=int(days))
    query = {"timestamp": {"$gte": since}}
    if org_id:
        query["org_id"] = org_id
    return list(get_llm_fallback_events()
                .find(query)
                .sort("timestamp", -1)
                .limit(int(limit)))


def _branch_node(formula, branch_index):
    branches = flatten_or(parse_formula(formula))
    if not 1 <= branch_index <= len(branches):
        return None
    return branches[branch_index - 1]


def _reconstruct_prior(branch_node, record):
    """Derive a plausible prior for the branch's change-tracked fields.

    Only PRIORVALUE/ISCHANGED fields get one — everything else has no prior in
    the formula's reach, so inventing values would be noise. A boolean flips; a
    number moves by one; anything else becomes a sentinel. The point is only to
    make "this field changed" true, which is what the branch tested.
    """
    prior = {}
    for api in extract_prior_value_fields(branch_node):
        current = record.get(api)
        if isinstance(current, bool):
            prior[api] = not current
        elif isinstance(current, (int, float)):
            prior[api] = current - 1
        else:
            prior[api] = _RECONSTRUCTED_PRIOR
    return prior


def build_case(doc, *, rules_by_name, label_to_api, added_in_version):
    """Turn one log row into a Case, or return (None, reason)."""
    rule_name = doc.get("rule_name")
    branch_index = doc.get("branch_index")
    if not rule_name or not branch_index:
        return None, "row has no rule identity"

    rule = rules_by_name.get(rule_name)
    if not rule or not rule.get("formula"):
        return None, "rule formula not in cache (rule deleted or namespace cold)"

    try:
        branch_node = _branch_node(rule["formula"], branch_index)
    except Exception as e:
        return None, f"formula did not parse: {e}"
    if branch_node is None:
        return None, "branch_index out of range (formula was edited)"

    branch_fields = set(extract_fields(branch_node))
    # Narrow to the branch's own fields BEFORE masking. mask_record keeps every
    # key (replacing off-allowlist values with a shape token), which is right
    # for a triage doc but wrong here: a stale off-branch key would still name a
    # customer field in a file we intend to keep around.
    record = mask_record({k: v for k, v in (doc.get("field_values") or {}).items()
                          if k in branch_fields}, allowlist=branch_fields)

    capsule = doc.get("eval_capsule") or {}
    if capsule.get("schema_version"):
        capsule_kind = "native"
        prior = mask_record({k: v for k, v in (capsule.get("prior") or {}).items()
                             if k in branch_fields}, allowlist=branch_fields)
        field_types = {k: v for k, v in (capsule.get("field_types") or {}).items()
                       if k in branch_fields}
        is_new = bool(capsule.get("is_new"))
    else:
        capsule_kind = "reconstructed"
        prior = _reconstruct_prior(branch_node, record)
        field_types = {}
        is_new = False

    api_to_label = {api: label for label, api in (label_to_api or {}).items()}
    adequacy = {
        "reason": doc.get("reason"),
        "feature": doc.get("feature"),
        "unsupported_functions": list(doc.get("unsupported_functions") or []),
    }

    case = Case(
        case_id=dataset.make_case_id(rule_name, branch_index, record),
        source="log",
        capsule=capsule_kind,
        stratum=f"{adequacy['reason']}/{adequacy['feature']}",
        object_type=doc.get("object_type") or "",
        rule_name=rule_name,
        branch_index=int(branch_index),
        formula=rule["formula"],
        label_map={api: api_to_label[api] for api in sorted(branch_fields)
                   if api in api_to_label},
        record=record,
        prior=prior,
        field_types=field_types,
        is_new=is_new,
        adequacy=adequacy,
        rejected_description=doc.get("rejected_description") or "",
        logged_llm={
            "description": doc.get("llm_description"),
            "fix": doc.get("llm_fix"),
            "status": doc.get("llm_status"),
        },
        org_labels=sorted(label_to_api or {}),
        added_in_version=added_in_version,
    )
    return case, ""


def run(*, days, out, limit=5000, org_id=None, require_reproduces=True):
    rows = fetch_rows(days, limit, org_id=org_id)
    print(f"Fetched {len(rows)} llm_fallback_events rows from the last {days}d")
    if not rows:
        raise dataset.DatasetError("no rows in the window — nothing to extract")

    version_number = _version_number(out)
    cases, org_by_case = [], {}
    seen, skipped = set(), {}

    # Cache lookups are per (object_type, org_id); do them once per pair.
    joins = {}
    for doc in rows:
        key = (doc.get("object_type"), doc.get("org_id"))
        if key not in joins:
            object_type, org = key
            rules = cache.load_validation_rules(object_type, org_id=org) if object_type and org else []
            labels = cache.load_field_metadata(object_type, org_id=org) if object_type and org else {}
            joins[key] = ({r["name"]: r for r in rules if r.get("name")}, labels)
        rules_by_name, label_to_api = joins[key]

        case, why = build_case(doc, rules_by_name=rules_by_name,
                               label_to_api=label_to_api,
                               added_in_version=version_number)
        if case is None:
            skipped[why] = skipped.get(why, 0) + 1
            continue
        if case.case_id in seen:
            skipped["duplicate case_id"] = skipped.get("duplicate case_id", 0) + 1
            continue
        if require_reproduces:
            ok, reason = engine.reproduces(case)
            if not ok:
                # Non-reproducing cases are dropped, never scored: every verdict
                # downstream would be measuring the dataset, not the model.
                skipped[f"does not reproduce ({case.capsule})"] = \
                    skipped.get(f"does not reproduce ({case.capsule})", 0) + 1
                continue
        seen.add(case.case_id)
        cases.append(case)
        org_by_case[case.case_id] = doc.get("org_id")

    for why, n in sorted(skipped.items(), key=lambda kv: -kv[1]):
        print(f"  skipped {n:5d}  {why}")

    cases = dataset.apply_caps(cases, org_of=lambda c: org_by_case.get(c.case_id))
    print(f"Kept {len(cases)} cases after dedup + caps")
    if not cases:
        raise dataset.DatasetError("every row was skipped — nothing to write")

    from quopilot import config as prod_config
    path, manifest = dataset.write_version(out, cases, manifest_extra={
        "source": "llm_fallback_events",
        "window_days": days,
        "extractor_git_sha": _git_sha(),
        "redaction_mode": prod_config.LLM_FALLBACK_FIELD_REDACTION,
        "rows_fetched": len(rows),
        "skipped": skipped,
    })
    print(f"\nWrote {path}")
    print(f"  cases {manifest['counts']['cases']}  holdout {manifest['counts']['holdout']}")
    return path, manifest


def _version_number(name):
    """'v3' → 3; anything else → 1 (golden and ad-hoc names have no ordinal)."""
    if name.startswith("v") and name[1:].isdigit():
        return int(name[1:])
    return 1


def main(argv=None):
    p = argparse.ArgumentParser(description="Extract an eval dataset from llm_fallback_events")
    p.add_argument("--days", type=int, default=30, help="window to extract from")
    p.add_argument("--out", required=True, help="dataset version directory name, e.g. v1")
    p.add_argument("--limit", type=int, default=5000, help="max log rows to read")
    p.add_argument("--org", default=None, help="restrict to one org_id")
    p.add_argument("--keep-non-reproducing", action="store_true",
                   help="keep cases whose branch no longer fires (debugging only)")
    args = p.parse_args(argv)

    try:
        run(days=args.days, out=args.out, limit=args.limit, org_id=args.org,
            require_reproduces=not args.keep_non_reproducing)
    except dataset.DatasetError as e:
        print(f"extract failed: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
