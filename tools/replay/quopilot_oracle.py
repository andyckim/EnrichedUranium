"""In-process quopilot evaluation of a record against the cached rules.

Mirrors what SF's save-based oracle does, so the two are comparable:
- SF resets to baseline, optionally saves a 'before' state, then saves the
  'after' state. The record SF evaluates is baseline + before + after, with
  _prior = baseline + before.
- We reconstruct that exact merged record + _prior here and run quopilot's
  evaluator. No SF round-trip; fully deterministic.

field_types is stashed so the type-aware paths (NULLVALUE/ISNULL) behave as in
production behind _prepare_evaluation_context.
"""

from quopilot.rules.formula import evaluate, parse_formula
from quopilot.storage import cache

from . import config

_RULES = None
_FIELD_TYPES = None


def _rules():
    global _RULES
    if _RULES is None:
        _RULES = cache.load_validation_rules(config.OBJECT_TYPE, org_id=config.ORG_ID) or []
    return _RULES


def _field_types():
    global _FIELD_TYPES
    if _FIELD_TYPES is None:
        _FIELD_TYPES = cache.load_field_types(config.OBJECT_TYPE, org_id=config.ORG_ID) or {}
    return _FIELD_TYPES


def fired_rules(after_fields, before_fields=None):
    """Return the set of rule names quopilot fires for the same record SF sees.

    Merges baseline + before + after to match the persisted record after the
    save sequence, and sets _prior = baseline + before so ISCHANGED/PRIORVALUE
    evaluate against the same prior state SF compares against.
    """
    before = {**config.CLEAN_BASELINE, **(before_fields or {})}
    current = {**before, **after_fields}

    record = dict(current)
    record["attributes"] = {"type": config.OBJECT_TYPE}
    record["Id"] = config.TEST_QUOTE_ID
    record["_field_types"] = _field_types()
    record["_prior"] = before        # persisted state before the observed save

    # Evaluate each rule's top-level formula directly: a rule "fires" iff any of
    # its OR-branches is true. We deliberately avoid get_validation_error_details
    # here — that path builds human descriptions and can invoke the LLM
    # explainer, which is irrelevant (and costly) for a fired/not-fired verdict.
    fired = set()
    for rule in _rules():
        try:
            if evaluate(parse_formula(rule["formula"]), record, is_new=False):
                fired.add(rule["name"])
        except Exception:
            # A rule quopilot can't evaluate (parse error / unsupported fn) is a
            # gap, not a fire — leave it out; the diff will show SF firing it.
            pass
    return fired
