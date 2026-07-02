"""CORS allowlist + credential posture (Suite E).

The API used to allow origins: "*". It is now locked to the Salesforce surfaces
and the pinned extension origin. Because we authenticate with bearer tokens (not
cookies), Access-Control-Allow-Credentials must stay unset. The Private-Network-
Access header must survive the lockdown (the CPQ *.vf.force.com iframe is a
public origin under Chrome PNA).
"""

import unittest

from quopilot import config
from quopilot.server import create_app

LIGHTNING = "https://acme.lightning.force.com"
VF = "https://c.vf.force.com"


class CorsAllowlistTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app().test_client()

    def _preflight(self, origin):
        return self.client.options(
            "/api/explain",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )

    def test_lightning_origin_is_echoed(self):
        r = self._preflight(LIGHTNING)
        self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), LIGHTNING)

    def test_vf_origin_is_echoed(self):
        r = self._preflight(VF)
        self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), VF)

    def test_pinned_extension_origin_is_echoed(self):
        ext = config.CORS_EXTENSION_ORIGIN
        r = self._preflight(ext)
        self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), ext)

    def test_random_origin_is_not_allowed(self):
        r = self._preflight("https://evil.example")
        self.assertNotEqual(r.headers.get("Access-Control-Allow-Origin"), "https://evil.example")
        self.assertNotEqual(r.headers.get("Access-Control-Allow-Origin"), "*")

    def test_credentials_not_enabled(self):
        r = self._preflight(LIGHTNING)
        self.assertNotEqual(
            (r.headers.get("Access-Control-Allow-Credentials") or "").lower(), "true"
        )

    def test_pna_header_still_present(self):
        r = self._preflight(VF)
        self.assertEqual(r.headers.get("Access-Control-Allow-Private-Network"), "true")


if __name__ == "__main__":
    unittest.main()
