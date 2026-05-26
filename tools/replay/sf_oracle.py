"""Save-based Salesforce oracle.

Saving a Quote evaluates every active validation rule and returns the ones that
fired. This is the ground truth — never a prediction.

For single-state rules:
    reset to clean baseline → apply test fields → save → capture fired rules

For change-detection rules (PRIORVALUE/ISCHANGED), the two-save dance:
    reset to clean baseline
    → apply BEFORE fields → save (must succeed; establishes persisted prior)
    → apply AFTER fields  → save → capture fired rules
The first save persists the "before" state SF compares against; the second is
where ISCHANGED/PRIORVALUE evaluate.
"""

import json
import subprocess

from . import config

_RULE_INDEX = None   # error_message text → rule name, built lazily from cache


class SfOracleError(RuntimeError):
    pass


def _rule_index():
    """Map each rule's stored error_message to its name, for attributing a
    save-error message back to the rule that produced it."""
    global _RULE_INDEX
    if _RULE_INDEX is None:
        from quopilot.storage import cache
        rules = cache.load_validation_rules(config.OBJECT_TYPE, org_id=config.ORG_ID) or []
        _RULE_INDEX = {}
        for r in rules:
            msg = (r.get("error_message") or "").strip()
            if msg:
                _RULE_INDEX[msg] = r.get("name")
    return _RULE_INDEX


def _patch(field_values):
    """REST PATCH the test Quote. Returns (ok, error_messages).
    ok=True means the save succeeded (no rule fired). ok=False returns the list
    of validation error message strings SF reported."""
    body = json.dumps({k: v for k, v in field_values.items()})
    cmd = [
        "sf", "api", "request", "rest",
        f"/services/data/v{config.API_VERSION}/sobjects/{config.OBJECT_TYPE}/{config.TEST_QUOTE_ID}",
        "--method", "PATCH", "--body", body, "--target-org", config.ORG,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode == 0:
        return True, []
    # Validation failure: CLI prints a JSON error body (array of {message,...}).
    messages = _parse_error_messages(proc.stdout or proc.stderr)
    if not messages:
        raise SfOracleError(f"PATCH failed without parseable messages: {proc.stderr or proc.stdout}")
    return False, messages


def _parse_error_messages(text):
    """Pull validation error message strings out of the CLI's error output."""
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return []
    # sf api request rest surfaces SF's REST error array, sometimes nested.
    if isinstance(payload, dict):
        payload = payload.get("result") or payload.get("data") or payload
    if isinstance(payload, dict) and "message" in payload:
        return [payload["message"]]
    if isinstance(payload, list):
        return [e.get("message") for e in payload if isinstance(e, dict) and e.get("message")]
    return []


def _messages_to_rules(messages):
    """Attribute save-error messages to rule names; unmatched text passes through
    raw (text drift between SF's response and our cached message)."""
    index = _rule_index()
    out = set()
    for m in messages:
        name = index.get((m or "").strip())
        out.add(name if name else f"<unmatched: {(m or '')[:60]}>")
    return out


def reset_to_baseline():
    """Restore the Quote to CLEAN_BASELINE. Must save cleanly — if it doesn't,
    the baseline itself fires a rule and needs fixing."""
    ok, messages = _patch(config.CLEAN_BASELINE)
    if not ok:
        raise SfOracleError(
            f"CLEAN_BASELINE fired rules — baseline is wrong: {messages}"
        )


def fired_rules(after_fields, before_fields=None):
    """Return the set of rule names SF fires for a record.

    after_fields: the field values under test (applied last, the save observed).
    before_fields: optional persisted 'before' state for change-detection. When
        given, it's saved first (must save cleanly) to establish the prior.

    Always resets to baseline first so no prior test state leaks.
    """
    reset_to_baseline()

    if before_fields:
        ok, messages = _patch(before_fields)
        if not ok:
            # The 'before' state itself fires — can't establish a clean prior.
            raise SfOracleError(f"before-state fired rules: {messages}")

    ok, messages = _patch(after_fields)
    if ok:
        return set()
    return _messages_to_rules(messages)
