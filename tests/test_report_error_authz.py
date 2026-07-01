"""POST /api/report-error attribution regression.

report-error used to attribute the Jira escalation to a client-supplied BODY
`salesforce_id`, which an authenticated caller could set to any victim's id -
poisoning that victim's escalations list (escalations are read by salesforce_id).
Identity now comes from the verified auth gate (g.sf_user_id). This pins that a
body-supplied victim id is ignored: the ticket is always attributed to the token
holder.
"""

import unittest
from unittest.mock import patch

from quopilot.salesforce.session_token import mint_session_token
from quopilot.server import create_app

ATTACKER_ID = "005000000000001AAA"
VICTIM_ID = "005000000000999AAA"


class ReportErrorAttributionTests(unittest.TestCase):
    def setUp(self):
        self.client = create_app().test_client()
        self.patcher = patch("quopilot.server.feedback.create_jira_ticket")
        self.create_jira_ticket = self.patcher.start()
        self.create_jira_ticket.return_value = {"key": "JIRA-1"}
        self.addCleanup(self.patcher.stop)

    def _bearer(self, sf_user_id):
        return {"Authorization": "Bearer " + mint_session_token(sf_user_id, "00DORG")}

    def test_ticket_attributed_to_token_not_body_id(self):
        # Authenticated as ATTACKER, but the body names VICTIM. The ticket must
        # be attributed to ATTACKER (the token), never VICTIM (the body).
        r = self.client.post(
            "/api/report-error",
            json={"rule": "SomeRule", "recordId": "a01500000000001AAA",
                  "salesforce_id": VICTIM_ID},
            headers=self._bearer(ATTACKER_ID),
        )
        self.assertEqual(r.status_code, 200)
        self.create_jira_ticket.assert_called_once()
        _, kwargs = self.create_jira_ticket.call_args
        self.assertEqual(kwargs["salesforce_id"], ATTACKER_ID)
        self.assertNotEqual(kwargs["salesforce_id"], VICTIM_ID)


if __name__ == "__main__":
    unittest.main()
