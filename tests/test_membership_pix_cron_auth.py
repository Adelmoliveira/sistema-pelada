import unittest
from unittest.mock import patch

from app import app


class MembershipPixCronAuthTest(unittest.TestCase):

    def setUp(self):
        original = dict(app.config)

        def restore():
            app.config.clear()
            app.config.update(original)

        self.addCleanup(restore)

        app.config.update(
            TESTING=True,
            CRON_SECRET="controlled-cron-secret",
            CRON_ENABLED=True,
            EXTERNAL_PAYMENTS_ENABLED=True,
            MEMBERSHIP_PIX_ENABLED=False,
        )

        self.client = app.test_client()
        self.endpoint = "/cron/reconcile-membership-pix"

        self.headers = {
            "Authorization": "Bearer controlled-cron-secret"
        }

        self.login_db = patch(
            "app.get_db",
            side_effect=AssertionError("Login intercepted cron"),
        )

        self.login_db.start()
        self.addCleanup(self.login_db.stop)

        self.service = patch(
            "src.services.membership_pix_recovery."
            "recover_membership_pix_charges"
        )

        self.recover = self.service.start()
        self.addCleanup(self.service.stop)

    def test_missing_bearer(self):
        response = self.client.get(self.endpoint)

        self.assertEqual(response.status_code, 401)
        self.recover.assert_not_called()

    def test_invalid_bearer(self):
        response = self.client.get(
            self.endpoint,
            headers={"Authorization": "Bearer wrong"},
        )

        self.assertEqual(response.status_code, 401)
        self.recover.assert_not_called()

    def test_disabled_cron(self):
        app.config["CRON_ENABLED"] = False

        response = self.client.get(
            self.endpoint, headers=self.headers
        )

        self.assertEqual(response.status_code, 403)
        self.recover.assert_not_called()

    def test_disabled_external_payments(self):
        app.config["EXTERNAL_PAYMENTS_ENABLED"] = False

        response = self.client.get(
            self.endpoint, headers=self.headers
        )

        self.assertEqual(response.status_code, 403)
        self.recover.assert_not_called()

    def test_valid_bearer_without_login(self):
        database = object()

        self.recover.return_value = {
            "checked": 1,
            "settled": 1,
            "failed": 0,
        }

        with patch(
            "src.routes.finance.get_db",
            return_value=database,
        ):
            response = self.client.get(
                self.endpoint, headers=self.headers
            )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Location", response.headers)
        self.assertEqual(
            response.headers["Cache-Control"], "no-store"
        )

        self.recover.assert_called_once()

        args = self.recover.call_args.args
        kwargs = self.recover.call_args.kwargs

        self.assertIs(args[0], database)
        self.assertEqual(kwargs["limit"], 1)

    def test_recovery_failure_returns_503(self):
        self.recover.return_value = {
            "checked": 1,
            "settled": 0,
            "failed": 1,
        }

        with patch("src.routes.finance.get_db"):
            response = self.client.get(
                self.endpoint, headers=self.headers
            )

        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.get_json()["ok"])

    def test_unexpected_failure_returns_503(self):
        self.recover.side_effect = RuntimeError(
            "Simulated failure"
        )

        with patch("src.routes.finance.get_db"):
            response = self.client.get(
                self.endpoint, headers=self.headers
            )

        self.assertEqual(response.status_code, 503)
