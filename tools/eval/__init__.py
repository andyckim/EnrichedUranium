"""Offline evaluation harness for the LLM describer fallback.

Mirrors tools/sweep and tools/replay: an oracle-driven harness that lives
outside the request path, is not application code, and is not imported by
anything under quopilot/.

The oracle here is quopilot's own rule engine. "Does the LLM's suggested fix
actually make the rule stop firing?" is a programmatic assertion — apply the fix
to a copy of the record and re-evaluate — not a judgment call. Same for "did it
invent a field?", "did it leak __c?" and "is it shaped like a why + a fix?".

Only the deterministic layer (units E1-E3 of the plan) is built. The LLM judge
and the online-scoring dashboard are separate, later units; there is
deliberately no judge/ package here.
"""
