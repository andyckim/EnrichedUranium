"""Auto-triage for SF/quopilot disagreements logged by the passive scaffold.

Reads untriaged rows from the disagreements collection and, for each:
  1. re-evaluates quopilot on the logged record — if it now matches SF's logged
     verdict, auto-closes as 'resolved' (the fix already landed). Free.
  2. localizes the diverging rule + branch deterministically.
  3. matches the branch against the catalogue of known bug classes (patterns.py).
  4. only when nothing matches, asks Claude Sonnet for a novel root cause + fix.
Annotates each doc in place with the triage result; writes a summary report.

Hybrid by design: deterministic does the mechanical + known-class work for free;
the LLM is reserved for genuinely novel disagreements. Diagnosis only — it never
writes regression tests or applies fixes (that stays human-gated).
"""
