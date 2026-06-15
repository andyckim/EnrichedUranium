"""Verify the product/pricing feature flags actually gate their routes.

The flags exist so we can ship a validation-rules-only V1 to customers
without removing the product/pricing code (which dev/CI still exercise).
A regression that disabled the gate would be silent — these tests pin it.
"""

import unittest
from unittest.mock import patch

from quopilot import config
from quopilot.server import create_app


class _GatedEndpointBase(unittest.TestCase):
    """Helper: spin up a fresh Flask test client per test. create_app() is
    cheap (just blueprint registration + CORS wiring), so no need to share."""

    @classmethod
    def setUpClass(cls):
        cls.client = create_app().test_client()


class ProductRulesGateTests(_GatedEndpointBase):
    """PRODUCT_RULES_ENABLED=false should make both product-rule surfaces
    return 404 with {"error":"feature_disabled"}. POST body content is
    irrelevant — the gate runs before payload validation."""

    def test_explain_product_error_returns_404_when_disabled(self):
        with patch.object(config, "PRODUCT_RULES_ENABLED", False):
            r = self.client.post(
                "/api/explain-product-error",
                json={"errorMessage": "doesn't matter"},
            )
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.get_json(), {"error": "feature_disabled"})

    def test_sync_product_rules_returns_404_when_disabled(self):
        with patch.object(config, "PRODUCT_RULES_ENABLED", False):
            r = self.client.post("/api/sync-product-rules")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.get_json(), {"error": "feature_disabled"})


class PricingRulesGateTests(_GatedEndpointBase):
    """PRICING_RULES_ENABLED=false should make both pricing surfaces 404."""

    def test_explain_pricing_returns_404_when_disabled(self):
        with patch.object(config, "PRICING_RULES_ENABLED", False):
            r = self.client.post(
                "/api/explain-pricing",
                json={"recordId": "001000000000001AAA"},
            )
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.get_json(), {"error": "feature_disabled"})

    def test_sync_pricing_rules_returns_404_when_disabled(self):
        with patch.object(config, "PRICING_RULES_ENABLED", False):
            r = self.client.post("/api/sync-pricing-rules")
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.get_json(), {"error": "feature_disabled"})


class FlagIndependenceTests(_GatedEndpointBase):
    """Disabling one family must not affect the other. Catches a regression
    where someone reuses the wrong config key in a copy-paste."""

    def test_product_disabled_does_not_disable_pricing(self):
        with patch.object(config, "PRODUCT_RULES_ENABLED", False), \
             patch.object(config, "PRICING_RULES_ENABLED", True):
            r = self.client.post(
                "/api/explain-pricing",
                json={"recordId": "001000000000001AAA"},
            )
        # Whatever the downstream response is (likely 500 from a missing org
        # context in this minimal test), it's NOT a 404 feature_disabled.
        self.assertNotEqual(
            (r.status_code, r.get_json()),
            (404, {"error": "feature_disabled"}),
        )

    def test_pricing_disabled_does_not_disable_product(self):
        with patch.object(config, "PRODUCT_RULES_ENABLED", True), \
             patch.object(config, "PRICING_RULES_ENABLED", False):
            r = self.client.post(
                "/api/explain-product-error",
                json={"errorMessage": "x"},
            )
        self.assertNotEqual(
            (r.status_code, r.get_json()),
            (404, {"error": "feature_disabled"}),
        )


class OptionsPreflightStillWorksTests(_GatedEndpointBase):
    """OPTIONS preflight must return 204 even with the feature off — the
    browser asks before it knows about the response code, and a 404 here
    would surface as CORS errors in the extension instead of a clean
    feature_disabled body on the actual POST."""

    def test_options_returns_204_even_when_product_disabled(self):
        with patch.object(config, "PRODUCT_RULES_ENABLED", False):
            r = self.client.options("/api/explain-product-error")
        self.assertEqual(r.status_code, 204)

    def test_options_returns_204_even_when_pricing_disabled(self):
        with patch.object(config, "PRICING_RULES_ENABLED", False):
            r = self.client.options("/api/explain-pricing")
        self.assertEqual(r.status_code, 204)


if __name__ == "__main__":
    unittest.main()
