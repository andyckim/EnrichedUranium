"""Case schema, on-disk dataset versions, and the holdout split.

A dataset version is an immutable directory:

    tools/eval/dataset/v1/cases.jsonl     # 80% — what prompt iteration reads
    tools/eval/dataset/v1/holdout.jsonl   # 20% — scored at merge time only
    tools/eval/dataset/v1/manifest.json   # provenance

New versions never mutate old ones, so a historical report stays reproducible.
Extracted versions are gitignored (they carry masked production data); only the
synthetic `golden/` set is committed.

A Case is deliberately self-contained: it stores the rule's `formula` rather
than joining it back from cache at score time, so the dataset keeps working
after the org edits the rule.

Note this module shares a name with the sibling DATA directory `dataset/`.
That resolves correctly (a real module wins over a namespace package), but do
not add an `__init__.py` under `dataset/` — that would turn it into a regular
package and shadow this file.
"""

import hashlib
import json
import os
import random
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from . import config


class DatasetError(Exception):
    """A dataset directory is missing, malformed, or fails validation."""


@dataclass(frozen=True)
class Case:
    """One (rule, branch, record) → (description, fix) evaluation unit."""

    case_id: str
    rule_name: str
    branch_index: int
    formula: str
    object_type: str = ""
    source: str = "log"            # log | curated | synthetic
    capsule: str = "native"        # native | reconstructed
    stratum: str = ""              # "<reason>/<feature>"
    label_map: dict = field(default_factory=dict)      # branch fields only
    record: dict = field(default_factory=dict)         # masked, branch fields only
    prior: dict = field(default_factory=dict)
    field_types: dict = field(default_factory=dict)
    is_new: bool = False
    adequacy: dict = field(default_factory=dict)
    rejected_description: str = ""
    logged_llm: dict = field(default_factory=dict)     # {description, fix, status}
    labels: dict = field(default_factory=dict)         # seed-set human labels
    added_in_version: int = 1

    # ── Extensions beyond the base schema, both needed by a check ──
    # C2 asks "did the text name a field this branch never referenced?", which
    # needs the org's OTHER field labels to recognise one when it appears.
    # Labels are Describe schema metadata, not customer data. Empty → the check
    # degrades to the API-name-token heuristic and says so.
    org_labels: list = field(default_factory=list)
    # C1's collateral assertion needs sibling rules to re-run. Extraction leaves
    # this empty on purpose: a sibling rule references fields whose values were
    # never collected (they're off-branch), so evaluating it would be unsound.
    # Synthetic cases populate it, which is what keeps the check exercised.
    sibling_formulas: list = field(default_factory=list)
    # Golden-set only: what the checkers are expected to conclude. Present ⇒ the
    # runner self-checks itself against it. See dataset/golden/README.md.
    expect: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d):
        known = {f for f in cls.__dataclass_fields__}
        unknown = set(d) - known
        if unknown:
            raise DatasetError(f"case {d.get('case_id')!r}: unknown keys {sorted(unknown)}")
        missing = [k for k in ("case_id", "rule_name", "branch_index", "formula")
                   if d.get(k) in (None, "")]
        if missing:
            raise DatasetError(f"case {d.get('case_id')!r}: missing required {missing}")
        return cls(**d)

    def to_dict(self):
        return asdict(self)

    @property
    def llm_description(self):
        return (self.logged_llm or {}).get("description")

    @property
    def llm_fix(self):
        return (self.logged_llm or {}).get("fix")

    @property
    def llm_status(self):
        return (self.logged_llm or {}).get("status")


def make_case_id(rule_name, branch_index, record):
    """Stable identity: same rule + branch + record shape ⇒ same id.

    Dedupes the log's no-dedup stream (one row per occurrence) down to one case
    per distinct situation, and keeps a case's identity stable across
    re-extractions so `--promote-failures` can carry it forward.
    """
    payload = f"{rule_name}|{branch_index}|{json.dumps(record, sort_keys=True, default=str)}"
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


# ── Privacy assertion (report §8) ──

_FORBIDDEN_KEYS = ("org_id", "salesforce_user_id", "record_id")


def assert_clean(case):
    """Raise if a case carries tenant identity or request-scope metadata.

    This is the emitted-dataset half of the privacy posture and it is checked on
    both write AND read — a hand-edited or third-party dataset file gets the
    same guarantee as a freshly extracted one.
    """
    d = case.to_dict()
    for k in _FORBIDDEN_KEYS:
        if k in d:
            raise DatasetError(f"case {case.case_id}: forbidden key {k!r}")
    for holder, name in ((case.record, "record"), (case.prior, "prior"),
                         (case.field_types, "field_types")):
        for k in holder:
            if isinstance(k, str) and k.startswith("_"):
                raise DatasetError(
                    f"case {case.case_id}: {name} carries request-scope key {k!r}")
            if k in _FORBIDDEN_KEYS or k == "attributes":
                raise DatasetError(f"case {case.case_id}: {name} carries {k!r}")


# ── Read / write ──

def version_dir(name):
    return os.path.join(config.DATASET_DIR, name)


def load(name, *, holdout=False, validate=True):
    """Load a dataset version. `name` is a directory under dataset/ ("v1", "golden")."""
    path = os.path.join(version_dir(name), "holdout.jsonl" if holdout else "cases.jsonl")
    if not os.path.exists(path):
        raise DatasetError(f"no such dataset file: {path}")
    cases = []
    with open(path) as f:
        for lineno, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("//"):
                continue
            try:
                case = Case.from_dict(json.loads(line))
            except (json.JSONDecodeError, DatasetError) as e:
                raise DatasetError(f"{path}:{lineno}: {e}") from e
            if validate:
                assert_clean(case)
            cases.append(case)
    if not cases:
        raise DatasetError(f"{path} contains no cases")
    return cases


def load_manifest(name):
    path = os.path.join(version_dir(name), "manifest.json")
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def write_version(name, cases, *, manifest_extra=None, holdout_fraction=None, seed=1337):
    """Write an immutable dataset version directory. Refuses to overwrite.

    The split is a seeded shuffle so re-running the extractor over the same rows
    produces the same train/holdout assignment — a case must not drift across
    the split, or the leakage alarm would be measuring noise.
    """
    for case in cases:
        assert_clean(case)

    out = version_dir(name)
    if os.path.exists(out):
        raise DatasetError(f"{out} already exists — dataset versions are immutable")
    os.makedirs(out)

    frac = config.HOLDOUT_FRACTION if holdout_fraction is None else holdout_fraction
    ordered = sorted(cases, key=lambda c: c.case_id)
    random.Random(seed).shuffle(ordered)
    n_holdout = int(len(ordered) * frac)
    holdout, train = ordered[:n_holdout], ordered[n_holdout:]

    _write_jsonl(os.path.join(out, "cases.jsonl"), train)
    if holdout:
        _write_jsonl(os.path.join(out, "holdout.jsonl"), holdout)

    manifest = {
        "version": name,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "counts": {"total": len(cases), "cases": len(train), "holdout": len(holdout)},
        "strata": _count_by(cases, lambda c: c.stratum),
        "capsule_mix": _count_by(cases, lambda c: c.capsule),
        "sources": _count_by(cases, lambda c: c.source),
        **(manifest_extra or {}),
    }
    with open(os.path.join(out, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=2, sort_keys=True)
    return out, manifest


def _write_jsonl(path, cases):
    with open(path, "w") as f:
        for c in cases:
            f.write(json.dumps(c.to_dict(), sort_keys=True, default=str) + "\n")


def _count_by(cases, key):
    counts = {}
    for c in cases:
        counts[key(c)] = counts.get(key(c), 0) + 1
    return dict(sorted(counts.items()))


def apply_caps(cases, *, org_of=None):
    """Enforce the per-branch and per-org caps from report §4.4.

    `org_of` maps a case to its source org. It is a separate callable rather
    than a Case field because the org id must never be written into the emitted
    dataset — the cap is applied during extraction, while the association is
    still in memory.

    The per-org share cap only means anything once several tenants contribute:
    below MIN_ORGS_FOR_ORG_CAP distinct orgs it would silently throw away most
    of a perfectly good single-tenant extraction (at a 0.25 share, 75% of it),
    so it is skipped. The per-branch cap already handles one noisy branch
    dominating and always applies.
    """
    by_branch = {}
    kept = []
    for c in cases:
        key = (c.rule_name, c.branch_index)
        if by_branch.get(key, 0) >= config.MAX_CASES_PER_BRANCH:
            continue
        by_branch[key] = by_branch.get(key, 0) + 1
        kept.append(c)

    if org_of is None:
        return kept

    if len({org_of(c) for c in kept}) < config.MIN_ORGS_FOR_ORG_CAP:
        return kept

    limit = max(1, int(len(kept) * config.MAX_ORG_SHARE))
    by_org = {}
    capped = []
    for c in kept:
        org = org_of(c)
        if by_org.get(org, 0) >= limit:
            continue
        by_org[org] = by_org.get(org, 0) + 1
        capped.append(c)
    return capped
