import unittest
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import test_mercadopago as fixtures
from app import app
from src.db import get_db
from src.services.email_reminders import dispatch_reminders, get_reminder_settings
from src.services.static_pix_policy import (
    SAFE_REMINDER_BODY,
    StaticPixPolicyError,
    legacy_static_pix_blocked,
)
from src.services.payment_provider_accounts import (
    PaymentProviderAccountService,
    PaymentProviderConfigurationError,
)


class StaticPixPolicyIntegrationTest(unittest.TestCase):
    tearDown = fixtures.MercadoPagoFlowTest.tearDown
    create_sports_schema = fixtures.MercadoPagoFlowTest.create_sports_schema

    def setUp(self):
        fixtures.MercadoPagoFlowTest.setUp(self)
        app.config.update(PIX_KEY="legacy-test-pix-key", MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED=False)

    def _account(self, status="validating", marker=False):
        with app.app_context():
            db = get_db()
            account_id = db.execute(
                """INSERT INTO payment_provider_accounts
                   (provider,display_name,status,credential_source,created_by)
                   VALUES('mercadopago','Teste',?,'encrypted_database',?)""",
                (status, self.user_id),
            ).lastrowid
            if marker:
                db.execute(
                    """INSERT INTO payment_provider_audit
                       (account_id,provider,action,success,actor_user_id)
                       VALUES(?,'mercadopago','activate',1,?)""",
                    (account_id, self.user_id),
                )
            db.commit()
            return account_id

    def _pix(self):
        return self.client.get(
            "/pix/qrcode?amount_cents=300",
            headers={"Accept": "application/json", "X-Pix-Token": self.token},
        )

    def test_static_pix_before_activation_and_registered_account(self):
        response = self._pix()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["key"], "legacy-test-pix-key")
        self.assertIn("no-store", response.headers["Cache-Control"])
        self._account(status="validating")
        self.assertEqual(self._pix().status_code, 200)

    def test_marker_permanently_blocks_static_pix_even_with_flag_disabled(self):
        self._account(status="historical", marker=True)
        app.config["MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED"] = False
        response = self._pix()
        self.assertEqual(response.status_code, 410)
        self.assertNotIn("legacy-test-pix-key", response.get_data(as_text=True))
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_marker_prevents_dynamic_resolver_fallback_to_legacy_credentials(self):
        self._account(status="historical", marker=True)
        with app.app_context():
            service = PaymentProviderAccountService(
                get_db(), feature_enabled=True,
                environ={"MERCADOPAGO_ACCESS_TOKEN": "legacy-token",
                         "MERCADOPAGO_WEBHOOK_SECRET": "legacy-secret"},
            )
            with self.assertRaises(PaymentProviderConfigurationError):
                service.resolve_for_new_charge()

    def test_active_account_without_marker_blocks_safely(self):
        self._account(status="active", marker=False)
        self.assertEqual(self._pix().status_code, 410)

    def test_failed_activation_attempt_does_not_create_permanent_marker(self):
        account_id = self._account(status="validating", marker=False)
        with app.app_context():
            db = get_db()
            db.execute(
                """INSERT INTO payment_provider_audit
                   (account_id,provider,action,success,actor_user_id,details_json)
                   VALUES(?,'mercadopago','change_attempt',0,?,'{"operation":"activate"}')""",
                (account_id, self.user_id),
            )
            db.commit()
        self.assertEqual(self._pix().status_code, 200)

    def test_database_policy_failure_never_releases_static_pix(self):
        with patch(
            "src.services.static_pix_policy.legacy_static_pix_blocked",
            side_effect=StaticPixPolicyError("safe"),
        ):
            response = self._pix()
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("legacy-test-pix-key", response.get_data(as_text=True))

    def test_reminders_preserve_legacy_template_before_activation(self):
        sent = []
        with app.app_context():
            db = get_db()
            settings = get_reminder_settings(db)
            db.execute("UPDATE reminder_settings SET body='LEGACY {{ total }}' WHERE id=?", (settings["id"],))
            db.commit()
            settings = get_reminder_settings(db)
            result = dispatch_reminders(
                db, settings, "sender@example.test", "test", date(2026, 7, 5),
                lambda *args: sent.append(args),
            )
        self.assertEqual(result["sent"], 1)
        self.assertIn("LEGACY R$ 105,00", sent[0][4])

    def test_safe_reminder_ignores_stored_financial_details_after_activation(self):
        self._account(status="historical", marker=True)
        sent = []
        with app.app_context():
            db = get_db()
            settings = get_reminder_settings(db)
            original = "OLD-PIX {{ total }} <a href='https://old.invalid'>bank</a>"
            db.execute("UPDATE reminder_settings SET body=? WHERE id=?", (original, settings["id"]))
            db.commit()
            settings = get_reminder_settings(db)
            result = dispatch_reminders(
                db, settings, "sender@example.test", "test", date(2026, 7, 5),
                lambda *args: sent.append(args),
            )
            stored = get_reminder_settings(db)["body"]
        self.assertEqual(result["sent"], 1)
        self.assertEqual(stored, original)
        self.assertNotIn("OLD-PIX", sent[0][4])
        self.assertNotIn("old.invalid", sent[0][4])
        self.assertIn("R$ 105,00", sent[0][4])
        self.assertIn("https://gpcta.com.br", sent[0][4])

    def test_admin_page_does_not_render_historical_financial_template(self):
        self._account(status="historical", marker=True)
        with app.app_context():
            db = get_db()
            settings = get_reminder_settings(db)
            db.execute("UPDATE reminder_settings SET body='DO-NOT-RENDER-OLD-PIX' WHERE id=?", (settings["id"],))
            db.commit()
        with self.client.session_transaction() as session:
            session["user_id"] = self.user_id
        page = self.client.get("/finance/reminders")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("DO-NOT-RENDER-OLD-PIX", page.get_data(as_text=True))
        self.assertIn("gpcta.com.br", page.get_data(as_text=True))
        self.assertIn("no-store", page.headers["Cache-Control"])

    def test_manual_test_and_automatic_routes_use_controlled_content(self):
        self._account(status="historical", marker=True)
        app.config["CRON_ENABLED"] = True
        today = date.today()
        with app.app_context():
            db = get_db()
            settings = get_reminder_settings(db)
            db.execute(
                """UPDATE reminder_settings SET enabled=1,push_enabled=0,schedule_day=?,
                   body='ROUTE-OLD-PIX {{ total }}' WHERE id=?""",
                (today.day if today.day <= 28 else 28, settings["id"]),
            )
            db.commit()
        with self.client.session_transaction() as session:
            session["user_id"] = self.user_id

        with patch("src.services.email_reminders.smtplib.SMTP_SSL") as smtp:
            manual = self.client.post("/finance/reminders/send-now")
        self.assertEqual(manual.status_code, 302)
        message = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
        rendered = message.as_string()
        self.assertNotIn("ROUTE-OLD-PIX", rendered)
        self.assertIn("gpcta.com.br", rendered)

        with patch("src.routes.finance.send_gmail") as test_send:
            tested = self.client.post(
                "/finance/reminders/send-test", data={"test_email": "test@example.test"}
            )
        self.assertEqual(tested.status_code, 302)
        self.assertNotIn("ROUTE-OLD-PIX", test_send.call_args.args[4])
        self.assertIn("https://gpcta.com.br", test_send.call_args.args[4])

        with app.app_context():
            db = get_db()
            db.execute("DELETE FROM reminder_dispatches")
            db.execute("DELETE FROM membership_reminder_claims")
            db.commit()
        cron_day = today.replace(day=min(today.day, 28))
        with patch("src.routes.finance.local_today", return_value=cron_day), patch(
            "src.services.email_reminders.smtplib.SMTP_SSL"
        ) as cron_smtp:
            automatic = self.client.get(
                "/cron/payment-reminders",
                headers={"Authorization": "Bearer cron-secret-test"},
            )
        self.assertEqual(automatic.status_code, 200)
        cron_message = cron_smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
        self.assertNotIn("ROUTE-OLD-PIX", cron_message.as_string())
        self.assertIn("gpcta.com.br", cron_message.as_string())

    def test_policy_query_failure_raises_instead_of_falling_back(self):
        class AbortedPostgresTransaction:
            def __init__(self):
                self.aborted = False
                self.commands = []

            def execute(self, sql, params=()):
                command = " ".join(sql.split())
                self.commands.append(command)
                if command.startswith("ROLLBACK TO SAVEPOINT"):
                    self.aborted = False
                    return self
                if self.aborted:
                    raise RuntimeError("current transaction is aborted")
                if "FROM payment_provider_audit" in command:
                    self.aborted = True
                    raise RuntimeError("simulated PostgreSQL statement failure")
                return self

            def fetchone(self):
                return None

        db = AbortedPostgresTransaction()
        with self.assertRaises(StaticPixPolicyError):
            legacy_static_pix_blocked(db)
        self.assertFalse(db.aborted)
        db.execute("SELECT 1")
        audit_query = next(
            sql for sql in db.commands if "FROM payment_provider_audit" in sql
        )
        self.assertIn("success=TRUE", audit_query)
        self.assertNotIn("success=1", audit_query)
        self.assertIn("ROLLBACK TO SAVEPOINT static_pix_policy", db.commands)
        self.assertIn("RELEASE SAVEPOINT static_pix_policy", db.commands)

    def test_safe_template_contains_only_official_payment_destination(self):
        self.assertIn("https://gpcta.com.br", SAFE_REMINDER_BODY)
        self.assertNotIn("PIX", SAFE_REMINDER_BODY.upper())

    def test_service_worker_invalidates_old_caches_and_uses_network_only(self):
        worker = Path("static/service-worker.js").read_text(encoding="utf-8")
        self.assertIn('CACHE_NAME = "peladeiros-gpcta-v10"', worker)
        self.assertIn('key.startsWith("peladeiros-gpcta-")', worker)
        for path in ("/pix/", "/creditos", "/finance", "/administracao/mercado-pago"):
            self.assertIn(path, worker)
        self.assertIn('fetch(request, {cache: "no-store"})', worker)
        self.assertIn("financial-cache-invalidated", worker)


if __name__ == "__main__":
    unittest.main()
