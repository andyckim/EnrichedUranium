"""Replay test-bed configuration: the throwaway records and the clean baseline.

The test Quote + its parents were created in the testtest dev org for replay.
CLEAN_BASELINE is a field-value set that fires NO validation rule — every test
resets the Quote to this state first, so prior test state can't leak. It also
serves as the "before" state for change-detection cases that don't specify one.
"""

ORG = "devhub"
ORG_ID = "00Dbm00000gnHdtEAE"
OBJECT_TYPE = "SBQQ__Quote__c"
API_VERSION = "66.0"

# Throwaway test-bed records (created in testtest, namespaced for cleanup).
# Recreated after the original got stuck in Status=Approved by a change-detection
# test (the "can't un-approve" rule blocks resets out of Approved).
TEST_QUOTE_ID = "a0qbm00000H7ontAAB"
TEST_ACCOUNT_ID = "001bm000027Ea0AAAS"
TEST_OPP_ID = "006bm00000ROid3AAD"

# A field-value set that fires no rule. Derived empirically: ShippingCountry and
# BillingCity must be non-blank (else the MID/NULLVALUE and REVERSE/LPAD branches
# fire), Key must match the 8+ alphanumeric REGEX, Status must be Draft (else the
# Quote_Stress_Test submitted-date branch fires), Primary false. Every other
# formula-referenced field is cleared so leftover state from a prior test can't
# leak into the next one.
CLEAN_BASELINE = {
    "SBQQ__Status__c": "Draft",
    "SBQQ__ShippingCountry__c": "US",
    "SBQQ__BillingCity__c": "San Diego",
    "SBQQ__Key__c": "QATESTKEY01",
    # CPQ auto-marks the sole quote on an Opportunity as primary and rejects
    # un-checking it (that's the very rule under test). So the baseline must
    # carry Primary=True — it's CPQ's natural state, and it serves as the
    # True prior for the Primary-uncheck change-detection case.
    "SBQQ__Primary__c": True,
    "SBQQ__BillingName__c": "Acme",
    "SBQQ__ShippingName__c": "Acme",
    "SBQQ__PaymentTerms__c": "Net 30",
    "SBQQ__Type__c": "Quote",
    # Cleared content / optional fields the rules reference:
    "SBQQ__Notes__c": None,
    "SBQQ__Introduction__c": None,
    "ReferralCode__c": None,
    "SBQQ__BillingStreet__c": None,
    "SBQQ__ShippingStreet__c": None,
    "SBQQ__BillingPostalCode__c": None,
    "SBQQ__StartDate__c": None,
    "SBQQ__EndDate__c": None,
    "SBQQ__SubscriptionTerm__c": None,
    "SBQQ__RenewalUpliftRate__c": None,
    "SBQQ__RenewalTerm__c": None,
    "SBQQ__MasterContract__c": None,
    "SBQQ__MasterEvergreenContract__c": None,
    "SubmittedDate__c": None,
    "ApprovalStatus__c": None,
    "SBQQ__BillingFrequency__c": None,
}
