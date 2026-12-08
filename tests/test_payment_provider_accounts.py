import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from src.db import DbWrapper, SCHEMA, connect_sqlite
from src.services.payment_provider_accounts import (
    PaymentProviderAccountService,
    PaymentProviderAccountStateError,
    PaymentProviderConfigurationError,
)
from src.services.payment_provider_crypto import generate_key


class PaymentProviderAccountServiceTests(unittest.TestCase):
    def setUp(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript(SCHEMA)
        self.db = DbWrapper(connection, is_postgres=False)
        self.actor_id = self.db.execute(
            "INSERT INTO users(username,name,password_hash,role) VALUES(?,?,?,'manager')",
            ("account.manager", "Gestor", "hash"),
        ).lastrowid
        self.key = generate_key()
        self.environ = {
            "PAYMENT_CREDENTIALS_ENCRYPTION_KEY": self.key,
            "MERCADOPAGO_ACCESS_TOKEN": "legacy-token",
            "MERCADOPAGO_WEBHOOK_SECRET": "legacy-webhook",
        }
        self.service = PaymentProviderAccountService(
            self.db, feature_enabled=True, environ=self.environ
        )

    def tearDown(self):
        self.db.close()

    def create_account(self, name="Conta nova"):
        return self.service.create_account(
            display_name=name,
            access_token=f"token-{name}",
            webhook_secret=f"webhook-{name}",
            actor_user_id=self.actor_id,
            request_id="request-1",
            source_ip="127.0.0.1",
        )

    def ready_account(self, name="Conta nova"):
        account_id = self.create_account(name)
        self.service.record_identity_validation(
            account_id,
            actor_user_id=self.actor_id,
            success=True,
            provider_user_id=f"provider-{account_id}",
            provider_email_masked="g***@example.com",
        )
        self.service.record_webhook_verification(
            account_id, actor_user_id=self.actor_id, success=True
        )
        self.service.record_operational_test(
            account_id, actor_user_id=self.actor_id, success=True
        )
        return account_id

    def test_feature_disabled_and_no_active_account_use_legacy_credentials(self):
        disabled = PaymentProviderAccountService(
            self.db, feature_enabled=False, environ=self.environ
        )
        for service in (disabled, self.service):
            resolved = service.resolve_for_new_charge()
            self.assertTrue(resolved.is_legacy)
            self.assertEqual(resolved.access_token, "legacy-token")
            self.assertIsNone(resolved.account_id)

        with self.assertRaises(PaymentProviderAccountStateError):
            disabled.create_account(
                display_name="Bloqueada",
                access_token="token",
                webhook_secret="webhook",
                actor_user_id=self.actor_id,
            )

    def test_activation_history_query_uses_postgresql_boolean_literal(self):
        statements = []
        original_execute = self.db.execute

        def recording_execute(sql, params=()):
            statements.append(" ".join(sql.split()))
            return original_execute(sql, params)

        self.db.execute = recording_execute
        try:
            resolved = self.service.resolve_for_new_charge()
        finally:
            self.db.execute = original_execute

        audit_query = next(
            sql for sql in statements if "FROM payment_provider_audit" in sql
        )
        self.assertIn("success=TRUE", audit_query)
        self.assertNotIn("success=1", audit_query)
        self.assertTrue(resolved.is_legacy)

    def test_active_account_is_selected_for_new_charges(self):
        account_id = self.ready_account()
        self.service.activate_account(account_id, actor_user_id=self.actor_id)

        resolved = self.service.resolve_for_new_charge()

        self.assertEqual(resolved.account_id, account_id)
        self.assertEqual(resolved.credential_version, 1)
        self.assertEqual(resolved.access_token, "token-Conta nova")
        self.assertEqual(resolved.source, "managed_account")
        self.assertNotIn("token-Conta nova", repr(resolved))
        self.assertNotIn("webhook-Conta nova", repr(resolved))

    def test_new_sale_and_topup_are_bound_before_provider_io(self):
        player_id = self.db.execute(
            "INSERT INTO players(name,email) VALUES('Pagador','payer@example.com')"
        ).lastrowid
        sale_id = self.db.execute(
            """INSERT INTO sales(player_id,payment_method,total_cents,paid,payment_status)
               VALUES(?,'Pix',300,0,'creating')""",
            (player_id,),
        ).lastrowid
        topup_id = self.db.execute(
            """INSERT INTO bar_credit_topups(player_id,amount_cents,payment_status)
               VALUES(?,1000,'creating')""",
            (player_id,),
        ).lastrowid
        account_id = self.ready_account()
        self.service.activate_account(account_id, actor_user_id=self.actor_id)

        sale_provider = self.service.bind_new_charge("sale", sale_id)
        topup_provider = self.service.bind_new_charge("credit_topup", topup_id)

        self.assertEqual((sale_provider.account_id, topup_provider.account_id), (account_id, account_id))
        self.assertEqual(
            self.db.execute("SELECT provider_account_id FROM sales WHERE id=?", (sale_id,)).fetchone()[0],
            account_id,
        )
        self.assertEqual(
            self.db.execute("SELECT provider_account_id FROM bar_credit_topups WHERE id=?", (topup_id,)).fetchone()[0],
            account_id,
        )

    def test_legacy_binding_preserves_null_association(self):
        player_id = self.db.execute(
            "INSERT INTO players(name,email) VALUES('Legado','legacy@example.com')"
        ).lastrowid
        sale_id = self.db.execute(
            """INSERT INTO sales(player_id,payment_method,total_cents,paid,payment_status)
               VALUES(?,'Pix',300,0,'creating')""",
            (player_id,),
        ).lastrowid
        resolved = self.service.bind_new_charge("sale", sale_id)
        self.assertTrue(resolved.is_legacy)
        self.assertIsNone(
            self.db.execute("SELECT provider_account_id FROM sales WHERE id=?", (sale_id,)).fetchone()[0]
        )

    def test_disabled_feature_with_active_account_fails_instead_of_using_legacy(self):
        account_id = self.ready_account()
        self.service.activate_account(account_id, actor_user_id=self.actor_id)
        disabled = PaymentProviderAccountService(
            self.db, feature_enabled=False, environ=self.environ
        )

        with self.assertRaises(PaymentProviderConfigurationError):
            disabled.resolve_for_new_charge()

    def test_historical_account_is_never_selected_for_new_charge_but_resolves_history(self):
        old_id = self.ready_account("Diretoria antiga")
        self.service.activate_account(old_id, actor_user_id=self.actor_id)
        new_id = self.ready_account("Diretoria nova")
        self.service.activate_account(new_id, actor_user_id=self.actor_id)

        current = self.service.resolve_for_new_charge()
        historical = self.service.resolve_for_existing_charge(old_id)

        self.assertEqual(current.account_id, new_id)
        self.assertEqual(historical.account_id, old_id)
        self.assertEqual(historical.access_token, "token-Diretoria antiga")
        status = self.db.execute(
            "SELECT status FROM payment_provider_accounts WHERE id=?", (old_id,)
        ).fetchone()["status"]
        self.assertEqual(status, "historical")

    def test_legacy_existing_charge_always_uses_legacy_credentials(self):
        account_id = self.ready_account()
        self.service.activate_account(account_id, actor_user_id=self.actor_id)

        resolved = self.service.resolve_for_existing_charge(None)

        self.assertTrue(resolved.is_legacy)
        self.assertEqual(resolved.access_token, "legacy-token")

    def test_active_account_with_missing_or_invalid_credential_fails_without_fallback(self):
        account_id = self.ready_account()
        self.service.activate_account(account_id, actor_user_id=self.actor_id)
        self.db.execute(
            "UPDATE payment_provider_credentials SET retired_at=CURRENT_TIMESTAMP WHERE account_id=?",
            (account_id,),
        )
        with self.assertRaises(PaymentProviderConfigurationError):
            self.service.resolve_for_new_charge()

        self.db.execute(
            "UPDATE payment_provider_credentials SET retired_at=NULL,access_token_ciphertext=? WHERE account_id=?",
            (b"corrupted-ciphertext", account_id),
        )
        with self.assertRaises(PaymentProviderConfigurationError):
            self.service.resolve_for_new_charge()

    def test_missing_encryption_key_fails_for_managed_but_not_legacy_charge(self):
        account_id = self.ready_account()
        self.service.activate_account(account_id, actor_user_id=self.actor_id)
        without_key = PaymentProviderAccountService(
            self.db,
            feature_enabled=True,
            environ={"MERCADOPAGO_ACCESS_TOKEN": "legacy-token"},
        )

        with self.assertRaises(PaymentProviderConfigurationError):
            without_key.resolve_for_new_charge()
        with self.assertRaises(PaymentProviderConfigurationError):
            without_key.resolve_for_existing_charge(account_id)
        self.assertTrue(without_key.resolve_for_existing_charge(None).is_legacy)

    def test_activation_requires_all_checks_and_writes_audit(self):
        account_id = self.create_account()
        with self.assertRaises(PaymentProviderAccountStateError):
            self.service.activate_account(account_id, actor_user_id=self.actor_id)
        self.service.record_identity_validation(
            account_id,
            actor_user_id=self.actor_id,
            success=True,
            provider_user_id="provider-1",
        )
        with self.assertRaises(PaymentProviderAccountStateError):
            self.service.activate_account(account_id, actor_user_id=self.actor_id)
        self.service.record_webhook_verification(
            account_id, actor_user_id=self.actor_id, success=True
        )
        self.service.record_operational_test(
            account_id, actor_user_id=self.actor_id, success=True
        )
        self.service.activate_account(account_id, actor_user_id=self.actor_id)

        actions = [
            row["action"]
            for row in self.db.execute(
                "SELECT action FROM payment_provider_audit WHERE account_id=? ORDER BY id",
                (account_id,),
            ).fetchall()
        ]
        self.assertEqual(
            actions,
            [
                "create",
                "change_attempt",
                "validate",
                "change_attempt",
                "webhook_verify",
                "operational_test",
                "activate",
            ],
        )

    def test_completed_payment_is_not_modified_when_account_changes(self):
        player_id = self.db.execute(
            "INSERT INTO players(name) VALUES('Histórico')"
        ).lastrowid
        old_id = self.ready_account("Antiga")
        self.service.activate_account(old_id, actor_user_id=self.actor_id)
        sale_id = self.db.execute(
            """INSERT INTO sales
               (player_id,payment_method,total_cents,paid,payment_status,
                provider_account_id,paid_at)
               VALUES(?,'Pix',1500,1,'approved',?,CURRENT_TIMESTAMP)""",
            (player_id, old_id),
        ).lastrowid
        before = dict(
            self.db.execute("SELECT * FROM sales WHERE id=?", (sale_id,)).fetchone()
        )
        new_id = self.ready_account("Nova")
        self.service.activate_account(new_id, actor_user_id=self.actor_id)
        after = dict(
            self.db.execute("SELECT * FROM sales WHERE id=?", (sale_id,)).fetchone()
        )

        self.assertEqual(after, before)
        self.assertEqual(
            self.service.resolve_for_existing_charge(after["provider_account_id"]).account_id,
            old_id,
        )

    def test_failed_account_creation_is_atomic(self):
        with self.assertRaises(PaymentProviderConfigurationError):
            PaymentProviderAccountService(
                self.db, feature_enabled=True, environ=self.environ
            ).create_account(
                display_name="Incompleta",
                access_token="token",
                webhook_secret="",
                actor_user_id=self.actor_id,
            )
        count = self.db.execute(
            "SELECT COUNT(*) AS total FROM payment_provider_accounts"
        ).fetchone()["total"]
        self.assertEqual(count, 0)


    def test_disable_unused_account(self):
        account_id = self.ready_account()
        self.service.disable_account(
            account_id, actor_user_id=self.actor_id
        )
        account = self.db.execute(
            "SELECT * FROM payment_provider_accounts WHERE id=?",
            (account_id,),
        ).fetchone()
        self.assertEqual(account["status"], "disabled")
        self.assertEqual(account["deactivated_by"], self.actor_id)
        self.assertIsNotNone(account["deactivated_at"])
        self.assertTrue(self.service.resolve_for_new_charge().is_legacy)

    def test_disable_failed_validation(self):
        account_id = self.create_account()
        self.service.record_identity_validation(
            account_id, actor_user_id=self.actor_id, success=False
        )
        self.service.disable_account(
            account_id, actor_user_id=self.actor_id
        )
        row = self.db.execute(
            "SELECT status FROM payment_provider_accounts WHERE id=?",
            (account_id,),
        ).fetchone()
        self.assertEqual(row["status"], "disabled")

    def test_disable_active_account_is_rejected(self):
        account_id = self.ready_account()
        self.service.activate_account(
            account_id, actor_user_id=self.actor_id
        )
        with self.assertRaises(PaymentProviderAccountStateError):
            self.service.disable_account(
                account_id, actor_user_id=self.actor_id
            )
        self.assertEqual(
            self.service.resolve_for_new_charge().account_id,
            account_id,
        )

    def test_disable_historical_account_is_rejected(self):
        old_id = self.ready_account("Antiga")
        self.service.activate_account(
            old_id, actor_user_id=self.actor_id
        )
        new_id = self.ready_account("Nova")
        self.service.activate_account(
            new_id, actor_user_id=self.actor_id
        )
        with self.assertRaises(PaymentProviderAccountStateError):
            self.service.disable_account(
                old_id, actor_user_id=self.actor_id
            )
        self.assertEqual(
            self.service.resolve_for_existing_charge(old_id).account_id,
            old_id,
        )

    def test_disable_account_with_sale_is_rejected(self):
        account_id = self.ready_account()
        player_id = self.db.execute(
            "INSERT INTO players(name) VALUES('Pagador')"
        ).lastrowid
        self.db.execute(
            """INSERT INTO sales
               (player_id,payment_method,total_cents,paid,
                payment_status,provider_account_id)
               VALUES(?,'Pix',300,0,'creating',?)""",
            (player_id, account_id),
        )
        with self.assertRaises(PaymentProviderAccountStateError):
            self.service.disable_account(
                account_id, actor_user_id=self.actor_id
            )

    def test_disable_account_with_topup_is_rejected(self):
        account_id = self.ready_account()
        player_id = self.db.execute(
            "INSERT INTO players(name) VALUES('Pagador')"
        ).lastrowid
        self.db.execute(
            """INSERT INTO bar_credit_topups
               (player_id,amount_cents,payment_status,provider_account_id)
               VALUES(?,1000,'creating',?)""",
            (player_id, account_id),
        )
        with self.assertRaises(PaymentProviderAccountStateError):
            self.service.disable_account(
                account_id, actor_user_id=self.actor_id
            )

    def test_duplicate_identity_is_rejected(self):
        original = self.ready_account("Original")
        duplicate = self.create_account("Duplicada")
        with self.assertRaises(PaymentProviderAccountStateError):
            self.service.record_identity_validation(
                duplicate,
                actor_user_id=self.actor_id,
                success=True,
                provider_user_id=f"provider-{original}",
            )
        row = self.db.execute(
            "SELECT status FROM payment_provider_accounts WHERE id=?",
            (original,),
        ).fetchone()
        self.assertEqual(row["status"], "validated")

    def test_identity_can_be_registered_after_exclusion(self):
        original = self.ready_account("Original")
        self.service.disable_account(
            original, actor_user_id=self.actor_id
        )
        replacement = self.create_account("Substituta")
        self.service.record_identity_validation(
            replacement,
            actor_user_id=self.actor_id,
            success=True,
            provider_user_id=f"provider-{original}",
        )
        row = self.db.execute(
            "SELECT status FROM payment_provider_accounts WHERE id=?",
            (replacement,),
        ).fetchone()
        self.assertEqual(row["status"], "validated")

    def test_disable_preserves_credentials_and_audit(self):
        account_id = self.ready_account()
        before = dict(self.db.execute(
            "SELECT * FROM payment_provider_credentials WHERE account_id=?",
            (account_id,),
        ).fetchone())

        self.service.disable_account(
            account_id, actor_user_id=self.actor_id
        )

        after = dict(self.db.execute(
            "SELECT * FROM payment_provider_credentials WHERE account_id=?",
            (account_id,),
        ).fetchone())
        self.assertEqual(before, after)

        audit = self.db.execute(
            """SELECT action,success,details_json
               FROM payment_provider_audit
               WHERE account_id=? ORDER BY id DESC LIMIT 1""",
            (account_id,),
        ).fetchone()
        self.assertEqual(audit["action"], "deactivate")
        self.assertTrue(audit["success"])
        self.assertIn("soft_delete", audit["details_json"])

    def test_disable_twice_is_rejected(self):
        account_id = self.ready_account()
        self.service.disable_account(
            account_id, actor_user_id=self.actor_id
        )
        with self.assertRaises(PaymentProviderAccountStateError):
            self.service.disable_account(
                account_id, actor_user_id=self.actor_id
            )


    def test_disable_account_with_bar_installment_is_rejected(self):
        account_id = self.ready_account()

        # Simulate the PostgreSQL-only table in isolated SQLite.
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS
               bar_installment_payment_attempts (
                   id INTEGER PRIMARY KEY,
                   provider_account_id INTEGER
                   REFERENCES payment_provider_accounts(id)
               )"""
        )

        self.db.execute(
            """INSERT INTO bar_installment_payment_attempts
               (provider_account_id) VALUES(?)""",
            (account_id,),
        )

        with self.assertRaises(PaymentProviderAccountStateError):
            self.service.disable_account(
                account_id, actor_user_id=self.actor_id
            )

        account = self.db.execute(
            "SELECT status FROM payment_provider_accounts WHERE id=?",
            (account_id,),
        ).fetchone()

        self.assertEqual(account["status"], "validated")

    def test_disable_account_with_sports_installment_is_rejected(self):
        account_id = self.ready_account()

        # Minimal isolated fixture for the financial link.
        self.db.execute(
            "DROP TABLE sports_installment_payment_attempts"
        )

        self.db.execute(
            """CREATE TABLE sports_installment_payment_attempts (
                   id INTEGER PRIMARY KEY,
                   provider_account_id INTEGER
                   REFERENCES payment_provider_accounts(id)
               )"""
        )

        self.db.execute(
            """INSERT INTO sports_installment_payment_attempts
               (provider_account_id) VALUES(?)""",
            (account_id,),
        )

        with self.assertRaises(PaymentProviderAccountStateError):
            self.service.disable_account(
                account_id, actor_user_id=self.actor_id
            )

        account = self.db.execute(
            "SELECT status FROM payment_provider_accounts WHERE id=?",
            (account_id,),
        ).fetchone()

        self.assertEqual(account["status"], "validated")


class PaymentProviderAccountConcurrencyTests(unittest.TestCase):
    def test_concurrent_activations_preserve_single_active_account(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = str(Path(tempdir) / "accounts.db")
            setup = connect_sqlite(path)
            setup.conn.executescript(SCHEMA)
            actor_id = setup.execute(
                "INSERT INTO users(username,name,password_hash,role) VALUES(?,?,?,'manager')",
                ("concurrent.manager", "Gestor", "hash"),
            ).lastrowid
            setup.commit()
            key = generate_key()
            environ = {
                "PAYMENT_CREDENTIALS_ENCRYPTION_KEY": key,
                "MERCADOPAGO_ACCESS_TOKEN": "legacy",
            }
            service = PaymentProviderAccountService(
                setup, feature_enabled=True, environ=environ
            )
            account_ids = []
            for number in (1, 2):
                account_id = service.create_account(
                    display_name=f"Conta {number}",
                    access_token=f"token-{number}",
                    webhook_secret=f"webhook-{number}",
                    actor_user_id=actor_id,
                )
                service.record_identity_validation(
                    account_id,
                    actor_user_id=actor_id,
                    success=True,
                    provider_user_id=f"provider-{number}",
                )
                service.record_webhook_verification(
                    account_id, actor_user_id=actor_id, success=True
                )
                service.record_operational_test(
                    account_id, actor_user_id=actor_id, success=True
                )
                account_ids.append(account_id)
            setup.close()

            barrier = threading.Barrier(2)
            errors = []

            def activate(account_id):
                db = connect_sqlite(path)
                try:
                    barrier.wait()
                    PaymentProviderAccountService(
                        db, feature_enabled=True, environ=environ
                    ).activate_account(account_id, actor_user_id=actor_id)
                except Exception as exc:  # asserted below without leaking secrets
                    errors.append(type(exc).__name__)
                finally:
                    db.close()

            threads = [
                threading.Thread(target=activate, args=(account_id,))
                for account_id in account_ids
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

            verify = connect_sqlite(path)
            try:
                active = verify.execute(
                    """SELECT COUNT(*) AS total FROM payment_provider_accounts
                       WHERE status='active'"""
                ).fetchone()["total"]
                historical = verify.execute(
                    """SELECT COUNT(*) AS total FROM payment_provider_accounts
                       WHERE status='historical'"""
                ).fetchone()["total"]
                self.assertEqual(errors, [])
                self.assertEqual(active, 1)
                self.assertEqual(historical, 1)
            finally:
                verify.close()

    def test_charge_binding_is_consistent_with_concurrent_activation(self):
        with tempfile.TemporaryDirectory() as tempdir:
            path = str(Path(tempdir) / "binding.db")
            setup = connect_sqlite(path)
            setup.conn.executescript(SCHEMA)
            actor_id = setup.execute(
                "INSERT INTO users(username,name,password_hash,role) VALUES('binder','Binder','x','manager')"
            ).lastrowid
            player_id = setup.execute(
                "INSERT INTO players(name,email) VALUES('Pagador','payer@example.com')"
            ).lastrowid
            sale_id = setup.execute(
                """INSERT INTO sales(player_id,payment_method,total_cents,paid,payment_status)
                   VALUES(?,'Pix',300,0,'creating')""", (player_id,)
            ).lastrowid
            setup.commit()
            environ = {
                "PAYMENT_CREDENTIALS_ENCRYPTION_KEY": generate_key(),
                "MERCADOPAGO_ACCESS_TOKEN": "legacy",
            }
            service = PaymentProviderAccountService(setup, feature_enabled=True, environ=environ)
            accounts = []
            for number in (1, 2):
                account_id = service.create_account(
                    display_name=f"Conta {number}", access_token=f"token-{number}",
                    webhook_secret=f"webhook-{number}", actor_user_id=actor_id,
                )
                service.record_identity_validation(
                    account_id, actor_user_id=actor_id, success=True,
                    provider_user_id=f"provider-{number}",
                )
                service.record_webhook_verification(account_id, actor_user_id=actor_id, success=True)
                service.record_operational_test(account_id, actor_user_id=actor_id, success=True)
                accounts.append(account_id)
            service.activate_account(accounts[0], actor_user_id=actor_id)
            setup.close()
            barrier = threading.Barrier(2)
            errors = []

            def activate():
                db = connect_sqlite(path)
                try:
                    barrier.wait()
                    PaymentProviderAccountService(db, feature_enabled=True, environ=environ).activate_account(
                        accounts[1], actor_user_id=actor_id
                    )
                except Exception as exc:
                    errors.append(type(exc).__name__)
                finally:
                    db.close()

            def bind():
                db = connect_sqlite(path)
                try:
                    barrier.wait()
                    PaymentProviderAccountService(db, feature_enabled=True, environ=environ).bind_new_charge(
                        "sale", sale_id
                    )
                except Exception as exc:
                    errors.append(type(exc).__name__)
                finally:
                    db.close()

            threads = [threading.Thread(target=activate), threading.Thread(target=bind)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

            verify = connect_sqlite(path)
            try:
                bound = verify.execute(
                    "SELECT provider_account_id FROM sales WHERE id=?", (sale_id,)
                ).fetchone()[0]
                self.assertEqual(errors, [])
                self.assertIn(bound, accounts)
                resolved = PaymentProviderAccountService(
                    verify, feature_enabled=True, environ=environ
                ).resolve_for_existing_charge(bound)
                self.assertEqual(resolved.account_id, bound)
            finally:
                verify.close()


if __name__ == "__main__":
    unittest.main()
