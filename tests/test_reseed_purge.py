"""Operational tooling for keeping every active org's cache namespace warm:

  - quopilot.reseed  — sweep active orgs and sync each under its OWN identity
                       (rules + field metadata). One org's failure must not abort
                       the sweep. Dry-run hits nothing.

The old `quopilot.purge_global` companion (scoped deletion of the `_global`
namespace) is gone: the `_global` namespace itself was retired with the single-
org service-JWT mode, so there is nothing left to purge.

These are hermetic: reseed patches the sync/list functions (no SF/Mongo).
"""

import unittest
from unittest.mock import call, patch

from quopilot import reseed


class ReseedSweepTests(unittest.TestCase):
    """The re-seed command syncs each org's namespace; one org's failure doesn't
    abort the others, and dry-run touches nothing."""

    def test_apply_syncs_each_org_and_one_failure_does_not_abort(self):
        def _sv(object_type=None, org_id=None):
            if org_id == "orgB":
                raise RuntimeError("no stored credentials for orgB")
            return 3

        with patch.object(reseed, "list_org_ids", return_value=["orgA", "orgB", "orgC"]), \
             patch.object(reseed, "sync_validation_rules", side_effect=_sv) as sv, \
             patch.object(reseed, "sync_field_metadata", return_value=10) as sm:
            results = reseed.reseed_all(apply=True, object_types=["SBQQ__Quote__c"])

        self.assertEqual(results["orgA"], "ok")
        self.assertTrue(results["orgB"].startswith("failed"))
        self.assertEqual(results["orgC"], "ok")
        # orgC was still synced despite orgB failing before it.
        self.assertIn(call("SBQQ__Quote__c", org_id="orgC"), sv.call_args_list)
        self.assertIn(call("SBQQ__Quote__c", org_id="orgC"), sm.call_args_list)

    def test_dry_run_hits_nothing(self):
        with patch.object(reseed, "list_org_ids", return_value=["orgA", "orgB"]), \
             patch.object(reseed, "sync_validation_rules") as sv, \
             patch.object(reseed, "sync_field_metadata") as sm:
            results = reseed.reseed_all(apply=False, object_types=["SBQQ__Quote__c"])

        self.assertEqual(results, {"orgA": "dry-run", "orgB": "dry-run"})
        sv.assert_not_called()
        sm.assert_not_called()

    def test_main_dry_run_by_default(self):
        with patch.object(reseed, "list_org_ids", return_value=["orgA"]), \
             patch.object(reseed, "sync_validation_rules") as sv, \
             patch.object(reseed, "sync_field_metadata") as sm:
            rc = reseed.main([])  # no --apply
        self.assertEqual(rc, 0)
        sv.assert_not_called()
        sm.assert_not_called()


if __name__ == "__main__":
    unittest.main()
