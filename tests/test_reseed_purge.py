"""Operational tooling for converging prod off the orphaned _global namespace:

  - quopilot.reseed        — sweep active orgs and sync each under its OWN
                             identity (rules + field metadata). One org's failure
                             must not abort the sweep. Dry-run hits nothing.
  - quopilot.purge_global  — scoped, dry-run-by-default deletion of ONLY the
                             _global-namespaced cache entries (never a flush).

These are hermetic: reseed patches the sync/list functions (no SF/Mongo), and
purge runs against the in-memory cache backend.
"""

import unittest
from unittest.mock import call, patch

from quopilot import reseed
from quopilot.storage import cache

_RULE = {
    "name": "Max_Discount",
    "formula": "SBQQ__Discount__c > 50",
    "error_message": "Discount cannot exceed 50%.",
}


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


class PurgeGlobalTests(unittest.TestCase):
    """Purge removes ONLY the _global entries; dry-run deletes nothing; a real
    org's namespace is left intact."""

    def setUp(self):
        if cache._BACKEND != "memory":
            self.skipTest("purge memory-backend assertions require CACHE_BACKEND=memory")

    def test_dry_run_reports_and_deletes_nothing(self):
        cache.store_validation_rules("SBQQ__Quote__c", [_RULE], org_id=None)        # _global
        cache.store_validation_rules("SBQQ__Quote__c", [_RULE], org_id="realorg1")  # real org

        summary = cache.purge_global_namespace(apply=False)

        self.assertFalse(summary["applied"])
        self.assertEqual(summary["deleted"], 0)
        self.assertTrue(any(k.startswith("_global:") for k in summary["keys"]))
        # Nothing removed.
        self.assertTrue(cache.load_validation_rules("SBQQ__Quote__c", org_id=None))
        self.assertTrue(cache.load_validation_rules("SBQQ__Quote__c", org_id="realorg1"))

    def test_apply_removes_only_global(self):
        cache.store_validation_rules("SBQQ__Quote__c", [_RULE], org_id=None)
        cache.store_validation_rules("SBQQ__Quote__c", [_RULE], org_id="realorg2")

        summary = cache.purge_global_namespace(apply=True)

        self.assertTrue(summary["applied"])
        self.assertGreater(summary["deleted"], 0)
        # _global gone, real org intact — never a blanket flush.
        self.assertFalse(cache.load_validation_rules("SBQQ__Quote__c", org_id=None))
        self.assertTrue(cache.load_validation_rules("SBQQ__Quote__c", org_id="realorg2"))

    def test_purge_main_dry_run_by_default(self):
        cache.store_validation_rules("SBQQ__Quote__c", [_RULE], org_id=None)
        from quopilot import purge_global
        rc = purge_global.main([])  # no --apply
        self.assertEqual(rc, 0)
        # Still present after a dry-run main().
        self.assertTrue(cache.load_validation_rules("SBQQ__Quote__c", org_id=None))


if __name__ == "__main__":
    unittest.main()
