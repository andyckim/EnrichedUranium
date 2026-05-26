"""Per-rule replay: convergence testing for COMPOSED validation rules.

Where the conformance sweep (tools/sweep) tests formula functions in isolation,
this tests the actual deployed rules end-to-end: generate records that exercise
each rule's branches, save them to Salesforce (the oracle), run the same records
through quopilot, and diff the fired-rule sets. Covers the composition,
multi-field, and change-detection (PRIORVALUE/ISCHANGED) gaps the sweep can't.

Oracle: save-based — saving a Quote evaluates all active rules at once and
returns the fired set. The LLM/heuristic generators feed this same oracle; the
oracle is always Salesforce, never a prediction.
"""
