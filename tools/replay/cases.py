"""Hand-written replay cases for Phase 1 validation of the oracle + diff loop.

Each case is a record (delta from the clean baseline) that should fire a known
rule, including one change-detection case (the two-save Primary-uncheck). These
prove the end-to-end loop before the generator (Phase 2) is built on top.

A ReplayCase has:
  name         — human label
  after        — field changes applied last (the save observed)
  before       — optional persisted 'before' state for change-detection
  expect_fires — whether we expect ANY rule to fire (sanity, not the oracle)
"""

from dataclasses import dataclass, field


@dataclass
class ReplayCase:
    name: str
    after: dict
    before: dict = field(default_factory=dict)
    expect_fires: bool = True


CASES = [
    # Baseline sanity: no changes → nothing should fire on either side.
    ReplayCase(
        name="clean_baseline_no_fire",
        after={},
        expect_fires=False,
    ),
    # Single-state, composition: Ship To Country non-US trips the
    # MID(NULLVALUE(...)) branch.
    ReplayCase(
        name="shipping_country_canada",
        after={"SBQQ__ShippingCountry__c": "Canada"},
    ),
    # Single-state, blank-propagation: empty Bill To City trips the
    # REVERSE(LPAD(RPAD(...))) branch.
    ReplayCase(
        name="billing_city_blank",
        after={"SBQQ__BillingCity__c": None},
    ),
    # Single-state, text content: Notes containing TODO trips the SUBSTITUTE branch.
    ReplayCase(
        name="notes_todo",
        after={"SBQQ__Notes__c": "please handle TODO before sending"},
    ),
    # CHANGE DETECTION (the headline case): Primary was true, now unchecked.
    # The baseline already persists Primary=True, so that's the prior; the
    # after-save sets False → ISCHANGED(Primary) && PRIORVALUE(Primary)==TRUE
    # fires. (No explicit before-state needed — the baseline is the prior.)
    ReplayCase(
        name="primary_unchecked",
        after={"SBQQ__Primary__c": False},
    ),
]
