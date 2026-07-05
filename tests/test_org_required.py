"""PR3: a real org_id is strictly required; the `_global` fallback and the
single-org service-JWT mode are retired.

These hermetic tests pin the new fail-loud contract:
  - the cache boundary (cache._ns) raises on a falsy org_id instead of
    resolving to a shared `_global` drawer (the confirmed false-negative);
  - per-org Salesforce auth (get_org_auth) raises on a falsy org_id instead of
    falling back to a shared service-user JWT;
  - the `_global` purge tooling is gone (nothing left to purge).
"""

import importlib
import unittest

from quopilot.salesforce import auth
from quopilot.storage import cache


class NamespaceRequiresOrgTests(unittest.TestCase):
    def test_ns_raises_on_none(self):
        with self.assertRaises(ValueError):
            cache._ns(None)

    def test_ns_raises_on_empty_string(self):
        with self.assertRaises(ValueError):
            cache._ns("")

    def test_ns_returns_real_org(self):
        self.assertEqual(cache._ns("00Dreal"), "00Dreal")

    def test_load_with_none_org_raises(self):
        with self.assertRaises(ValueError):
            cache.load_validation_rules("SBQQ__Quote__c", org_id=None)

    def test_store_with_none_org_raises(self):
        with self.assertRaises(ValueError):
            cache.store_validation_rules("SBQQ__Quote__c", [], org_id=None)

    def test_store_field_metadata_with_none_org_raises(self):
        with self.assertRaises(ValueError):
            cache.store_field_metadata("SBQQ__Quote__c", {}, org_id=None)


class OrgAuthRequiresOrgTests(unittest.TestCase):
    def test_get_org_auth_raises_on_none(self):
        with self.assertRaises(ValueError):
            auth.get_org_auth(None)

    def test_get_org_auth_raises_on_empty_string(self):
        with self.assertRaises(ValueError):
            auth.get_org_auth("")

    def test_service_jwt_helpers_removed(self):
        # The single-org service-JWT bootstrap is gone.
        for name in ("get_cached_auth", "authenticate", "authenticate_jwt_bearer"):
            self.assertFalse(hasattr(auth, name), f"auth.{name} should be removed")


class GlobalNamespaceRetiredTests(unittest.TestCase):
    def test_purge_global_helper_removed(self):
        self.assertFalse(hasattr(cache, "purge_global_namespace"))
        self.assertFalse(hasattr(cache, "_GLOBAL_NS"))

    def test_purge_global_module_removed(self):
        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module("quopilot.purge_global")


if __name__ == "__main__":
    unittest.main()
