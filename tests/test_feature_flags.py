"""Verify the product/pricing feature flags actually gate their routes.

The flags exist so we can ship a validation-rules-only V1 to customers
without removing the product/pricing code (which dev/CI still exercise).
A regression that disabled the gate would be silent — these tests pin it.
"""

import unittest
from unittest.mock import patch

from quopilot import config
from quopilot.salesforce.session_token import mint_session_token
from quopilot.server import create_app

# A valid bearer token so requests clear the before_request auth gate (which
# runs BEFORE the feature-flag check). The org claim must be a real org: the
# gate now rejects a null-org token with 401 (fail-loud: a null org is the
# source of the cache-namespace-mismatch false negative), which would 401 before
# the feature-flag 404 we're pinning. The feature-flag 404 short-circuits inside
# the route BEFORE any subscription/Mongo lookup, so a real-org token is enough
# and stays hermetic.
_AUTH = {"Authorization": "Bearer " + mint_session_token("005TEST", "00DORG")}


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
                headers=_AUTH,
            )
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.get_json(), {"error": "feature_disabled"})

    def test_sync_product_rules_returns_404_when_disabled(self):
        with patch.object(config, "PRODUCT_RULES_ENABLED", False):
            r = self.client.post("/api/sync-product-rules", headers=_AUTH)
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.get_json(), {"error": "feature_disabled"})


class PricingRulesGateTests(_GatedEndpointBase):
    """PRICING_RULES_ENABLED=false should make both pricing surfaces 404."""

    def test_explain_pricing_returns_404_when_disabled(self):
        with patch.object(config, "PRICING_RULES_ENABLED", False):
            r = self.client.post(
                "/api/explain-pricing",
                json={"recordId": "001000000000001AAA"},
                headers=_AUTH,
            )
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.get_json(), {"error": "feature_disabled"})

    def test_sync_pricing_rules_returns_404_when_disabled(self):
        with patch.object(config, "PRICING_RULES_ENABLED", False):
            r = self.client.post("/api/sync-pricing-rules", headers=_AUTH)
        self.assertEqual(r.status_code, 404)
        self.assertEqual(r.get_json(), {"error": "feature_disabled"})


class FlagIndependenceTests(_GatedEndpointBase):
    """Disabling one family must not affect the other. Catches a regression
    where someone reuses the wrong config key in a copy-paste."""

    def setUp(self):
        # These assert the ENABLED family gets PAST the feature gate, so unlike
        # the 404 tests they reach the handler. Stub the subscription check and
        # the process functions so the request completes hermetically (no Mongo /
        # Salesforce) — the only thing under test is "not a feature_disabled 404".
        for target, kw in (
            ("_check_subscription", {"return_value": None}),
            ("process_pricing_payload", {"return_value": {"lines": []}}),
            ("process_product_error", {"return_value": {"errors": []}}),
        ):
            p = patch(f"quopilot.server.explain.{target}", **kw)
            p.start()
            self.addCleanup(p.stop)

    def test_product_disabled_does_not_disable_pricing(self):
        with patch.object(config, "PRODUCT_RULES_ENABLED", False), \
             patch.object(config, "PRICING_RULES_ENABLED", True):
            r = self.client.post(
                "/api/explain-pricing",
                json={"recordId": "001000000000001AAA"},
                headers=_AUTH,
            )
        # Whatever the downstream response is (200 with the stubbed handler
        # body here), it's NOT a 404 feature_disabled.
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
                headers=_AUTH,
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
