"""Pure record-minimization helpers (no I/O).

Shared masking primitive for the paths that persist or egress customer field
data: the disagreement redactor (storage/disagreements.py) and, in a follow-up,
the third-party egress paths (rules/formula/llm.py, jira.py). Two modes:

  - allowlist: keep the *values* of the listed fields (long strings still
    truncated to _MAX_STR_LEN chars, matching the historical disagreement
    behavior); every other field's value collapses to a shape token
    ("<redacted:type=str,len=12>" / "<redacted:null>"). The KEY is always
    retained so triage / the LLM still see which fields participated.
  - denylist_patterns: keep every value except keys matching a sensitive
    substring pattern, which become "<redacted>".

Pure, dict-in / dict-out, no I/O → trivially unit-testable, no SF/network.
"""

_MAX_STR_LEN = 200


def _truncate(v):
    """Truncate over-long strings, matching the historical 200-char behavior."""
    if isinstance(v, str) and len(v) > _MAX_STR_LEN:
        return v[:_MAX_STR_LEN] + "…"
    return v


def _shape_token(v):
    """Describe a value's shape without emitting the value itself."""
    if v is None:
        return "<redacted:null>"
    if isinstance(v, str):
        return f"<redacted:type=str,len={len(v)}>"
    return f"<redacted:type={type(v).__name__}>"


def mask_record(fields, *, allowlist=None, denylist_patterns=None, keep_shape=True):
    """Minimize a field dict. Pure, dict-in / dict-out; the KEY is always kept.

    Args:
        fields: dict of field name → value.
        allowlist: iterable of keys whose *values* are kept (long strings still
            truncated). Every other key is retained but its value becomes a
            shape token (keep_shape=True) or a bare "<redacted>" (keep_shape
            False). Takes precedence over denylist_patterns.
        denylist_patterns: iterable of case-insensitive substrings; any key
            containing one has its value replaced with "<redacted>", all other
            values kept (truncated). Applied only when allowlist is None.
        keep_shape: whether non-allowlisted values become a shape token (True)
            or a bare "<redacted>" (False). Only affects the allowlist branch.

    With neither allowlist nor denylist_patterns, values pass through with long
    strings truncated only.
    """
    if allowlist is not None:
        allow = set(allowlist)
        return {
            k: (_truncate(v) if k in allow
                else (_shape_token(v) if keep_shape else "<redacted>"))
            for k, v in fields.items()
        }

    if denylist_patterns:
        patterns = [p.lower() for p in denylist_patterns]
        out = {}
        for k, v in fields.items():
            key_l = k.lower() if isinstance(k, str) else ""
            out[k] = "<redacted>" if any(p in key_l for p in patterns) else _truncate(v)
        return out

    # No minimization policy: pass values through, truncating long strings.
    return {k: _truncate(v) for k, v in fields.items()}
