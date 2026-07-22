"""Pinned models, gate thresholds, and on-disk locations for the eval harness.

Everything a report needs to be reproducible lives here and is echoed into every
report: change a threshold or a model id and the reports say so.
"""

import os

_HERE = os.path.dirname(os.path.abspath(__file__))

# ── Locations ──
DATASET_DIR = os.path.join(_HERE, "dataset")
BASELINE_DIR = os.path.join(_HERE, "baselines")
# Gitignored, like sweep_results/ — reports are regenerable artifacts.
RESULTS_DIR = os.path.normpath(os.path.join(_HERE, "..", "..", "eval_results"))

# ── Models ──
# The system under test: whatever _llm_explain_branch currently calls, which
# hardcodes its model. Kept in sync by hand, and a REPORT LABEL only — there is
# deliberately no override flag, because one would mislabel a run that still
# called Haiku. Swapping models is a follow-up (see the README).
MODEL_UNDER_TEST = "claude-haiku-4-5"

# ── Dataset ──
HOLDOUT_FRACTION = 0.20
# Caps that stop one noisy branch or tenant from dominating the gate.
MAX_CASES_PER_BRANCH = 5
MAX_ORG_SHARE = 0.25
# Below this many contributing orgs the share cap has no tenant to balance
# against and would just discard most of a single-tenant extraction.
MIN_ORGS_FOR_ORG_CAP = 3

# ── Gate thresholds (report §7) ──
# absolute: the floor/ceiling a run must clear on its own.
# tolerance: how far it may drift from the committed baseline before the run
#            fails even though the absolute gate still passes.
# Sign convention: "min" metrics fail when they drop, "max" when they rise.
GATES = {
    "fix_verified_rate":  {"direction": "min", "absolute": 0.85, "tolerance": 0.02},
    "fix_unparseable_rate": {"direction": "max", "absolute": 0.10, "tolerance": 0.03},
    "fix_collateral_rate": {"direction": "max", "absolute": 0.05, "tolerance": 0.02},
    "grounded_pass_rate": {"direction": "min", "absolute": 0.98, "tolerance": 0.01},
    "jargon_pass_rate":   {"direction": "min", "absolute": 0.99, "tolerance": 0.005},
    "pii_pass_rate":      {"direction": "min", "absolute": 1.00, "tolerance": 0.0},
    "shape_pass_rate":    {"direction": "min", "absolute": 0.99, "tolerance": 0.01},
    "llm_error_rate":     {"direction": "max", "absolute": 0.02, "tolerance": 0.01},
}
