"""The four deterministic, oracle-backed checks (report §3.1).

All of them run in-process: no Salesforce, no Mongo, no Anthropic. They are the
reason the eval system is worth building even if the LLM judge never ships, and
they are what the hermetic golden CI gate exercises.

  fix_verify.py — C1/D1: parse the fix into a field edit, apply it to a COPY of
                  the record, re-evaluate. The highest-value check by far.
  grounded.py   — C2/D3: did the text name a field or a value that isn't
                  actually in this branch?
  lint.py       — C3/D4+D5: leaked formula vocabulary, Salesforce Ids, PII.
  shape.py      — C4: is it a why plus an actionable fix, within bounds?
"""
