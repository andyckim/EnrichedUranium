"""Exhaustive SF-formula-language conformance sweep for quopilot's evaluator.

Compares quopilot's in-process formula evaluator against Salesforce's own
evaluation (obtained via formula-field shadowing on a throwaway QATest__c
object) across every supported function × input type × edge-case value.

Output is a disagreement report — each row is a candidate bug or a known
gap. See README.md for the deploy + run workflow.
"""
