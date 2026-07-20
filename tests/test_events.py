"""Unit tests for the error-event log's branch normalization.

Hermetic: the background writer's `submit` is patched out, so nothing here
touches Mongo or the network. We assert on the doc handed to the pool.

The invariant these tests pin down: each recorded branch carries the
deterministic-vs-LLM `source`, captured at the response site so it survives
every cache layer. That is what makes `top_branches.fallback_rate` an EXACT
per-branch LLM-fallback rate rather than an approximation - the
llm_fallback_events log can miss eval-cache-hit re-evaluations, this cannot.

The aggregation math itself (top_branches) has no hermetic test: it runs
server-side in Mongo, matching this suite's existing stance of not adding
Mongo-dependent tests.
"""

import unittest
from unittest.mock import patch

from quopilot.storage.events import record_error_event


def _submitted_doc(mock):
    """The doc handed to the writer pool: submit(_write_event, doc)."""
    return mock.call_args.args[1]


def _record(branches):
    with patch('quopilot.storage.events._event_executor.submit') as mock:
        record_error_event(
            org_id='org1', rule_name='R1', kind='validation',
            object_type='SBQQ__Quote__c', branches=branches,
        )
        mock.assert_called_once()
        return _submitted_doc(mock)


class BranchSourceCaptureTests(unittest.TestCase):
    """`source` survives normalization onto the persisted branch."""

    def test_llm_source_is_kept(self):
        doc = _record([{'index': 0, 'description': 'because X', 'source': 'llm'}])
        self.assertEqual(doc['branches'], [
            {'index': 0, 'description': 'because X', 'source': 'llm'},
        ])

    def test_deterministic_source_is_kept(self):
        doc = _record([{'index': 2, 'description': 'because Y', 'source': 'deterministic'}])
        self.assertEqual(doc['branches'][0]['source'], 'deterministic')

    def test_mixed_sources_are_kept_per_branch(self):
        # The rate is per-(rule, branch), so two branches of the SAME event must
        # not share one source - this is the shape the aggregation unwinds.
        doc = _record([
            {'index': 0, 'description': 'a', 'source': 'deterministic'},
            {'index': 1, 'description': 'b', 'source': 'llm'},
        ])
        self.assertEqual([b['source'] for b in doc['branches']],
                         ['deterministic', 'llm'])


class BranchSourceValidationTests(unittest.TestCase):
    """An unrecognized `source` is none'd out, never stored verbatim."""

    def test_bogus_source_is_dropped(self):
        doc = _record([{'index': 0, 'description': 'd', 'source': 'bogus'}])
        self.assertIsNone(doc['branches'][0]['source'])
        # The branch itself survives - an odd source must not lose the event.
        self.assertEqual(doc['branches'][0]['index'], 0)

    def test_non_string_source_is_dropped(self):
        doc = _record([{'index': 0, 'description': 'd', 'source': 42}])
        self.assertIsNone(doc['branches'][0]['source'])

    def test_case_variant_is_not_accepted(self):
        # Exact-match only: 'LLM' would otherwise miss the $eq in the pipeline
        # and silently understate the rate.
        doc = _record([{'index': 0, 'description': 'd', 'source': 'LLM'}])
        self.assertIsNone(doc['branches'][0]['source'])


class BranchSourceBackCompatTests(unittest.TestCase):
    """Callers that predate `source` still normalize cleanly."""

    def test_branch_without_source(self):
        doc = _record([{'index': 0, 'description': 'legacy'}])
        self.assertEqual(doc['branches'], [
            {'index': 0, 'description': 'legacy', 'source': None},
        ])

    def test_explicit_none_source(self):
        doc = _record([{'index': 0, 'description': 'd', 'source': None}])
        self.assertIsNone(doc['branches'][0]['source'])

    def test_existing_normalization_is_unchanged(self):
        # Non-integer index still drops the branch; description still capped.
        doc = _record([
            {'index': 'nope', 'description': 'dropped', 'source': 'llm'},
            {'index': 1, 'description': 'x' * 600, 'source': 'llm'},
        ])
        self.assertEqual(len(doc['branches']), 1)
        self.assertEqual(doc['branches'][0]['index'], 1)
        self.assertEqual(len(doc['branches'][0]['description']), 500)

    def test_no_branches_still_records_none(self):
        doc = _record(None)
        self.assertIsNone(doc['branches'])


if __name__ == '__main__':
    unittest.main()
