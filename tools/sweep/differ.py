"""SF-tolerant equality between a Salesforce formula-field value (always a
string off the SOQL/REST wire) and quopilot's native Python result.

Salesforce serializes everything as strings in query results, and applies its
own formatting (numbers as "55.0", booleans as "true"/"false", dates as
ISO). The quopilot side returns native Python types. This module normalizes
both to a comparable form per the spec's declared return_type.
"""

from datetime import date, datetime

from quopilot.rules.formula import _to_num

from .quopilot_oracle import _Unsupported


class Verdict:
    AGREE = "agree"
    DISAGREE = "disagree"          # both produced a value, values differ — candidate bug
    GAP = "gap"                    # quopilot couldn't evaluate (unsupported function)
    SF_ERROR = "sf_error"          # SF couldn't evaluate (formula didn't compile / errored)


def compare(spec, sf_value, ql_value):
    """Return one of Verdict.* for a single test case's two results."""
    if isinstance(ql_value, _Unsupported):
        return Verdict.GAP
    if sf_value is _SF_ERROR:
        return Verdict.SF_ERROR

    if spec.return_type in ('number',):
        return _num_verdict(sf_value, ql_value)
    if spec.return_type == 'checkbox':
        return _bool_verdict(sf_value, ql_value)
    if spec.return_type in ('date', 'datetime'):
        return _date_verdict(sf_value, ql_value)
    return _text_verdict(sf_value, ql_value)


# Sentinel the SF oracle uses when a formula field failed to evaluate in SF.
class _SfError:
    def __repr__(self):
        return "<SF_ERROR>"
_SF_ERROR = _SfError()


def _text_verdict(sf_value, ql_value):
    # SF returns null text as '' (or missing); quopilot may return None or ''.
    # Treat null/'' as equivalent on both sides (SF text-null semantics).
    sf_norm = '' if sf_value is None else str(sf_value)
    ql_norm = '' if ql_value is None else str(ql_value)
    return Verdict.AGREE if sf_norm == ql_norm else Verdict.DISAGREE


def _num_verdict(sf_value, ql_value):
    # Both may be None (empty). Numeric tolerance for float formatting drift.
    if sf_value in (None, '') and ql_value in (None, ''):
        return Verdict.AGREE
    if sf_value in (None, '') or ql_value in (None, ''):
        return Verdict.DISAGREE
    try:
        a, b = float(_to_num(sf_value)), float(_to_num(ql_value))
    except (TypeError, ValueError):
        return Verdict.DISAGREE
    return Verdict.AGREE if abs(a - b) < 1e-6 else Verdict.DISAGREE


def _bool_verdict(sf_value, ql_value):
    sf_norm = _coerce_bool(sf_value)
    ql_norm = _coerce_bool(ql_value)
    return Verdict.AGREE if sf_norm == ql_norm else Verdict.DISAGREE


def _coerce_bool(v):
    if isinstance(v, bool):
        return v
    if v is None:
        return False
    return str(v).strip().lower() in ('true', '1', 'yes')


def _date_verdict(sf_value, ql_value):
    # SF returns ISO strings; quopilot date support is a known gap today, so
    # most of these land as GAP before reaching here. Compare by prefix when both
    # are present.
    if sf_value in (None, '') and ql_value in (None, ''):
        return Verdict.AGREE
    if sf_value in (None, '') or ql_value in (None, ''):
        return Verdict.DISAGREE
    sf_norm = _date_prefix(sf_value)
    ql_norm = _date_prefix(ql_value)
    return Verdict.AGREE if sf_norm == ql_norm else Verdict.DISAGREE


def _date_prefix(v):
    if isinstance(v, (date, datetime)):
        return v.isoformat()[:10]
    return str(v)[:10]
