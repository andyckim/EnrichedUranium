"""Auth gating for the three /api/admin/top-fallback-* endpoints.

These back the "Where determinism is weak" dashboard panel and read
llm_fallback_events. The aggregations themselves are dev/smoke-tested against a
real Mongo (same stance as events.top_branches); here they are patched out so
the endpoint contract - admin passes, non-admin is rejected by _require_admin,
OPTIONS preflights 204 - is pinned hermetically.
"""

import unittest
from unittest.mock import patch

from quopilot.salesforce.session_token import mint_session_token
from quopilot.server import create_app

ADMIN_ID = "005000000000001AAA"
NON_ADMIN_ID = "005000000000002AAA"
ORG_ID = "00DORG0000000001AA"

# (route, patched aggregation, response key, fixture row)
ENDPOINTS = [
    ("/api/admin/top-fallback-branches", "top_fallback_branches", "branches",
     {"rule_name": "Discount_Cap", "branch_index": 2, "count": 12,
      "unique_users": 3, "top_reason": "unsupported_function"}),
    ("/api/admin/top-fallback-reasons", "top_fallback_reasons", "reasons",
     {"reason": "unsupported_function", "count": 40, "unique_rules": 7}),
    ("/api/admin/top-fallback-features", "top_fallback_features", "features",
     {"function": "PRIORVALUE", "count": 25, "unique_rules": 5}),
]


def _user(is_admin):
    return {
        "salesforce_id": ADMIN_ID if is_admin else NON_ADMIN_ID,
        "organization_id": ORG_ID,
        "is_admin": is_admin,
    }


class AdminFallbackEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app().test_client()

    def _bearer(self, sf_user_id):
        return {"Authorization": "Bearer " + mint_session_token(sf_user_id, ORG_ID)}

    def test_admin_gets_aggregation_rows(self):
        for route, func, key, row in ENDPOINTS:
            with self.subTest(route=route):
                with patch("quopilot.server._admin_guard._resolve_user",
                           return_value=_user(True)), \
                     patch(f"quopilot.storage.llm_fallbacks.{func}",
                           return_value=[row]) as agg:
                    r = self.client.get(f"{route}?days=7",
                                        headers=self._bearer(ADMIN_ID))
                self.assertEqual(r.status_code, 200)
                body = r.get_json()
                self.assertEqual(body["days"], 7)
                self.assertEqual(body[key], [row])
                # The org comes from the authenticated user doc, never the client.
                agg.assert_called_once_with(ORG_ID, days=7, limit=20)

    def test_non_admin_is_forbidden(self):
        for route, func, _key, _row in ENDPOINTS:
            with self.subTest(route=route):
                with patch("quopilot.server._admin_guard._resolve_user",
                           return_value=_user(False)), \
                     patch(f"quopilot.storage.llm_fallbacks.{func}") as agg:
                    r = self.client.get(route, headers=self._bearer(NON_ADMIN_ID))
                self.assertEqual(r.status_code, 403)
                self.assertEqual(r.get_json()["reason"], "admin_only")
                agg.assert_not_called()

    def test_unknown_user_is_unauthenticated(self):
        for route, func, _key, _row in ENDPOINTS:
            with self.subTest(route=route):
                with patch("quopilot.server._admin_guard._resolve_user",
                           return_value=None), \
                     patch(f"quopilot.storage.llm_fallbacks.{func}") as agg:
                    r = self.client.get(route, headers=self._bearer(NON_ADMIN_ID))
                self.assertEqual(r.status_code, 401)
                agg.assert_not_called()

    def test_no_bearer_is_rejected_by_the_auth_gate(self):
        for route, func, _key, _row in ENDPOINTS:
            with self.subTest(route=route):
                with patch(f"quopilot.storage.llm_fallbacks.{func}") as agg:
                    r = self.client.get(route)
                self.assertEqual(r.status_code, 401)
                agg.assert_not_called()

    def test_options_preflight_is_204(self):
        for route, _func, _key, _row in ENDPOINTS:
            with self.subTest(route=route):
                r = self.client.options(route)
                self.assertEqual(r.status_code, 204)


if __name__ == "__main__":
    unittest.main()
