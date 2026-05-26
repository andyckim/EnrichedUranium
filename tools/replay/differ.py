"""Diff SF's fired-rule set against quopilot's for one replay case."""


class Verdict:
    AGREE = "agree"
    FALSE_NEGATIVE = "false_negative"   # SF fired, quopilot didn't — the dangerous one
    FALSE_POSITIVE = "false_positive"   # quopilot fired, SF didn't


def diff(sf_fired, quopilot_fired):
    """Return (verdict, {missed, extra}).

    missed = rules SF fired but quopilot didn't (false negatives).
    extra  = rules quopilot fired but SF didn't (false positives).
    A case can be both; verdict reports FN first (higher severity).
    """
    missed = set(sf_fired) - set(quopilot_fired)
    extra = set(quopilot_fired) - set(sf_fired)
    if not missed and not extra:
        verdict = Verdict.AGREE
    elif missed:
        verdict = Verdict.FALSE_NEGATIVE
    else:
        verdict = Verdict.FALSE_POSITIVE
    return verdict, {"missed": sorted(missed), "extra": sorted(extra)}
