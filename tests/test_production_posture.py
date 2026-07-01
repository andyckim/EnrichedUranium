"""Fail-closed production posture guard (config.production_posture_errors).

A production boot with an insecure security posture must abort loudly instead of
running silently degraded. These tests pin the pure checker's exact behavior:

  1. dev/local is a no-op - the guard never blocks a legitimate local run.
  2. a clean production posture returns no problems.
  3. each of the three zero-false-positive misconfigurations is flagged:
       - FLASK_SECRET_KEY left at the in-repo dev-default literal,
       - the OAuth state cookie would be non-Secure,
       - running on Fly while QUOPILOT_ENV is not production (the audit hole).
  4. the import-time wiring actually calls sys.exit(1) on an insecure prod env.

The pure-function tests need no env/import gymnastics; the wiring smoke test runs
in a subprocess so it never pollutes this process. The suite never sets
QUOPILOT_ENV=production, so nothing in CI trips the guard.
"""

import os
import subprocess
import sys
import unittest

from quopilot.config import _INSECURE_SECRET_DEFAULT, production_posture_errors


class ProductionPostureTests(unittest.TestCase):
    def test_dev_local_is_a_noop(self):
        # Not production and not on Fly: nothing is enforced, even a weak secret.
        problems = production_posture_errors(
            is_production=False,
            flask_secret_key=_INSECURE_SECRET_DEFAULT,
            oauth_cookie_secure=False,
            on_fly=False,
        )
        self.assertEqual(problems, [])

    def test_prod_happy_path(self):
        problems = production_posture_errors(
            is_production=True,
            flask_secret_key="a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4",
            oauth_cookie_secure=True,
            on_fly=True,
        )
        self.assertEqual(problems, [])

    def test_prod_with_dev_default_secret_is_flagged(self):
        problems = production_posture_errors(
            is_production=True,
            flask_secret_key=_INSECURE_SECRET_DEFAULT,
            oauth_cookie_secure=True,
            on_fly=True,
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("FLASK_SECRET_KEY", problems[0])

    def test_prod_with_insecure_cookie_is_flagged(self):
        problems = production_posture_errors(
            is_production=True,
            flask_secret_key="a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4",
            oauth_cookie_secure=False,
            on_fly=True,
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("cookie", problems[0].lower())

    def test_fly_without_production_is_flagged(self):
        # The exact audit scenario: deployed to Fly but the prod posture never
        # engaged because QUOPILOT_ENV was not set to production.
        problems = production_posture_errors(
            is_production=False,
            flask_secret_key="a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4",
            oauth_cookie_secure=True,
            on_fly=True,
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("QUOPILOT_ENV", problems[0])

    def test_import_time_guard_exits_on_insecure_prod_env(self):
        # Crafted insecure production env: QUOPILOT_ENV=production with the
        # dev-default secret. The other _require vars are stubbed so config
        # imports far enough to reach the posture guard, which must sys.exit(1).
        env = dict(os.environ)
        env.update(
            {
                "QUOPILOT_ENV": "production",
                "FLASK_SECRET_KEY": _INSECURE_SECRET_DEFAULT,
                "SF_CLIENT_ID": "stub",
                "JIRA_BASE_URL": "stub",
                "JIRA_PROJECT_KEY": "stub",
                "JIRA_EMAIL": "stub",
                "JIRA_API_TOKEN": "stub",
                "SF_OAUTH_CLIENT_SECRET": "stub",
            }
        )
        result = subprocess.run(
            [sys.executable, "-c", "import quopilot.config"],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("refusing to start", result.stderr)


if __name__ == "__main__":
    unittest.main()
