"""GET /api/escalations IDOR regression (Suite C).

Escalations used to read a ?salesforce_id query param with no auth - any caller
could read anyone's tickets. Now identity comes from the verified auth gate
(g.sf_user_id). These tests pin that the query param is inert and a caller can
only ever read their own escalations.
"""

import unittest
from unittest.mock import patch

from quopilot import config
from quopilot.salesforce.session_token import mint_session_token
from quopilot.server import create_app

ATTACKER_ID = "005000000000001AAA"
VICTIM_ID = "005000000000999AAA"


class EscalationsAuthzTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app().test_client()
        self.patcher = patch("quopilot.server.feedback.get_user_escalations")
        self.get_user_escalations = self.patcher.start()
        self.get_user_escalations.return_value = []
        self.addCleanup(self.patcher.stop)

    def _bearer(self, sf_user_id):
        return {"Authorization": "Bearer " + mint_session_token(sf_user_id, "00DORG")}

    def test_query_param_without_token_is_401(self):
        with patch.object(config, "DUAL_ACCEPT", False):
            r = self.client.get(f"/api/escalations?salesforce_id={VICTIM_ID}")
        self.assertEqual(r.status_code, 401)
        self.get_user_escalations.assert_not_called()

    def test_token_identity_wins_over_query_param(self):
        # The core IDOR regression: authenticated as ATTACKER, asking for VICTIM
        # via the query param -> the query must use ATTACKER, never VICTIM.
        r = self.client.get(
            f"/api/escalations?salesforce_id={VICTIM_ID}",
            headers=self._bearer(ATTACKER_ID),
        )
        self.assertEqual(r.status_code, 200)
        self.get_user_escalations.assert_called_once_with(ATTACKER_ID)
        called_arg = self.get_user_escalations.call_args[0][0]
        self.assertEqual(called_arg, ATTACKER_ID)
        self.assertNotEqual(called_arg, VICTIM_ID)

    def test_valid_token_reads_own_escalations(self):
        r = self.client.get("/api/escalations", headers=self._bearer(ATTACKER_ID))
        self.assertEqual(r.status_code, 200)
        self.get_user_escalations.assert_called_once_with(ATTACKER_ID)


if __name__ == "__main__":
    unittest.main()
