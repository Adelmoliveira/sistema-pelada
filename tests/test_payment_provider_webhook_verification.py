import hashlib
import hmac
import time
import json

from unittest.mock import patch
import sqlite3
import unittest

from src.db import DbWrapper, SCHEMA

from src.services.payment_provider_accounts import (
    PaymentProviderAccountService,
    PaymentProviderAccountStateError,
)

from src.services.payment_provider_crypto import generate_key

from src.services.payment_provider_webhook_verification import (
    PaymentProviderWebhookVerificationService,
)


class WebhookVerificationTests(unittest.TestCase):

    def setUp(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.executescript(SCHEMA)

        self.db = DbWrapper(
            connection,
            is_postgres=False,
        )

        self.actor_id = self.db.execute(
            """INSERT INTO users
               (username,name,password_hash,role)
               VALUES('manager.test','Gestor','hash','manager')"""
        ).lastrowid

        self.other_id = self.db.execute(
            """INSERT INTO users
               (username,name,password_hash,role)
               VALUES('other.test','Outro gestor','hash','manager')"""
        ).lastrowid

        self.db.execute(
            """INSERT INTO user_permissions
               (user_id,permission)
               VALUES(?,'payment_provider_accounts_admin')""",
            (self.actor_id,),
        )

        self.environ = {
            "PAYMENT_CREDENTIALS_ENCRYPTION_KEY": generate_key(),
            "MERCADOPAGO_ACCESS_TOKEN": "legacy-token",
            "MERCADOPAGO_WEBHOOK_SECRET": "legacy-secret",
        }

        self.accounts = PaymentProviderAccountService(
            self.db,
            feature_enabled=True,
            environ=self.environ,
        )

        self.service = (
            PaymentProviderWebhookVerificationService(
                self.accounts
            )
        )

        self.db.commit()

        self.account_id = self.accounts.create_account(
            display_name="Diretoria teste",
            access_token="test-token",
            webhook_secret="test-secret",
            actor_user_id=self.actor_id,
        )

        self.accounts.record_identity_validation(
            self.account_id,
            actor_user_id=self.actor_id,
            success=True,
            provider_user_id="123456",
        )

        self.db.commit()

    def tearDown(self):
        self.db.close()

    def start(self):
        return self.service.start_verification(
            self.account_id,
            actor_user_id=self.actor_id,
        )

    def test_schema_contains_expected_columns_and_indexes(self):
        columns = self.db.execute(
            "PRAGMA table_info(payment_provider_webhook_verifications)"
        ).fetchall()

        indexes = self.db.execute(
            "PRAGMA index_list(payment_provider_webhook_verifications)"
        ).fetchall()

        self.assertEqual(len(columns), 12)
        self.assertEqual(len(indexes), 5)

    def test_start_creates_pending_session(self):
        session = self.start()

        self.assertEqual(session["status"], "pending")
        self.assertEqual(session["account_id"], self.account_id)
        self.assertEqual(session["requested_by"], self.actor_id)

        self.assertTrue(
            session["external_reference"].startswith(
                "gpcta-verify-"
            )
        )

        self.assertGreater(
            session["expires_at"],
            session["created_at"],
        )

    def test_session_does_not_verify_or_activate_account(self):
        self.start()

        account = self.db.execute(
            """SELECT status,webhook_verified_at,
                      operational_tested_at,activated_at
               FROM payment_provider_accounts
               WHERE id=?""",
            (self.account_id,),
        ).fetchone()

        self.assertEqual(account["status"], "validated")
        self.assertIsNone(account["webhook_verified_at"])
        self.assertIsNone(account["operational_tested_at"])
        self.assertIsNone(account["activated_at"])

    def test_unauthorized_manager_cannot_start(self):
        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.service.start_verification(
                self.account_id,
                actor_user_id=self.other_id,
            )

    def test_inactive_manager_cannot_start(self):
        self.db.execute(
            "UPDATE users SET active=0 WHERE id=?",
            (self.actor_id,),
        )
        self.db.commit()

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.start()

    def test_duplicate_pending_session_is_rejected(self):
        self.start()

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.start()

    def test_expired_session_can_be_replaced(self):
        first = self.start()

        self.db.execute(
            """UPDATE payment_provider_webhook_verifications
               SET created_at='2000-01-01 00:00:00',
                   expires_at='2000-01-01 00:15:00'
               WHERE id=?""",
            (first["id"],),
        )
        self.db.commit()

        second = self.start()

        old = self.db.execute(
            """SELECT status
               FROM payment_provider_webhook_verifications
               WHERE id=?""",
            (first["id"],),
        ).fetchone()

        self.assertEqual(old["status"], "expired")
        self.assertEqual(second["status"], "pending")

        self.assertNotEqual(
            first["external_reference"],
            second["external_reference"],
        )

    def test_disabled_account_cannot_start(self):
        self.accounts.disable_account(
            self.account_id,
            actor_user_id=self.actor_id,
        )

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.start()

    def test_disabled_feature_cannot_start(self):
        accounts = PaymentProviderAccountService(
            self.db,
            feature_enabled=False,
            environ=self.environ,
        )

        service = (
            PaymentProviderWebhookVerificationService(accounts)
        )

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            service.start_verification(
                self.account_id,
                actor_user_id=self.actor_id,
            )

    def test_session_is_bound_to_current_credential(self):
        session = self.start()

        credential = self.db.execute(
            """SELECT id
               FROM payment_provider_credentials
               WHERE account_id=? AND retired_at IS NULL""",
            (self.account_id,),
        ).fetchone()

        self.assertEqual(
            session["credential_id"],
            credential["id"],
        )

    def test_start_is_audited_without_credentials(self):
        session = self.start()

        audit = self.db.execute(
            """SELECT action,success,actor_user_id,details_json
               FROM payment_provider_audit
               WHERE account_id=?
               ORDER BY id DESC LIMIT 1""",
            (self.account_id,),
        ).fetchone()

        details = json.loads(audit["details_json"])

        self.assertEqual(audit["action"], "change_attempt")
        self.assertTrue(audit["success"])
        self.assertEqual(audit["actor_user_id"], self.actor_id)

        self.assertEqual(
            details["operation"],
            "webhook_verification_started",
        )

        self.assertEqual(
            details["verification_id"],
            session["id"],
        )

        self.assertNotIn(
            "test-token",
            audit["details_json"],
        )

        self.assertNotIn(
            "test-secret",
            audit["details_json"],
        )

    def test_legacy_receiver_remains_unchanged(self):
        self.start()

        resolved = self.accounts.resolve_for_new_charge()

        self.assertTrue(resolved.is_legacy)
        self.assertIsNone(resolved.account_id)
        self.assertEqual(
            resolved.access_token,
            "legacy-token",
        )

    def test_no_financial_records_are_created(self):
        self.start()

        for table in (
            "sales",
            "bar_credit_topups",
            "sports_installment_payment_attempts",
        ):
            with self.subTest(table=table):
                count = self.db.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]

                self.assertEqual(count, 0)



    def prepare_confirmation(self):
        session = self.start()

        order_id = "ORD-ADMIN-TEST"

        self.db.execute(
            """UPDATE payment_provider_webhook_verifications
               SET provider_order_id=?
               WHERE id=?""",
            (order_id, session["id"]),
        )

        self.db.commit()

        request_id = "request-admin-test"
        timestamp = str(int(time.time() * 1000))

        manifest = (
            f"id:{order_id.lower()};"
            f"request-id:{request_id};"
            f"ts:{timestamp};"
        )

        signature = hmac.new(
            b"test-secret",
            manifest.encode(),
            hashlib.sha256,
        ).hexdigest()

        notification = {
            "order_id": order_id,
            "x_signature": f"ts={timestamp},v1={signature}",
            "x_request_id": request_id,
        }

        order = {
            "id": order_id,
            "external_reference": session["external_reference"],
            "type": "online",
            "currency_id": "BRL",
            "total_amount": "1.00",
            "transactions": {
                "payments": [{
                    "id": "PAY-ADMIN-TEST",
                    "amount": "1.00",
                    "payment_method": {
                        "id": "pix",
                        "type": "bank_transfer",
                    },
                }]
            },
            "status": "action_required",
        }

        return session, notification, order

    def confirm(self, notification, order, receiver_id="123456"):
        module = (
            "src.services.payment_provider_webhook_verification"
        )

        with patch(
            module + ".get_current_user",
            return_value={"id": receiver_id},
        ), patch(
            module + ".get_order",
            return_value=order,
        ):
            return self.service.confirm_notification(
                **notification
            )

    def assert_not_verified(self):
        account = self.db.execute(
            """SELECT webhook_verified_at
               FROM payment_provider_accounts
               WHERE id=?""",
            (self.account_id,),
        ).fetchone()

        self.assertIsNone(account["webhook_verified_at"])

    def test_confirm_valid_notification(self):
        session, notification, order = (
            self.prepare_confirmation()
        )

        result = self.confirm(notification, order)

        self.assertEqual(result["status"], "verified")
        self.assertIsNotNone(result["verified_at"])

        self.assertEqual(
            result["provider_request_id"],
            notification["x_request_id"],
        )

        account = self.db.execute(
            """SELECT status,webhook_verified_at,
                      operational_tested_at,activated_at
               FROM payment_provider_accounts
               WHERE id=?""",
            (self.account_id,),
        ).fetchone()

        self.assertEqual(account["status"], "validated")
        self.assertIsNotNone(account["webhook_verified_at"])
        self.assertIsNone(account["operational_tested_at"])
        self.assertIsNone(account["activated_at"])

    def test_confirm_wrong_signature(self):
        _, notification, order = self.prepare_confirmation()

        notification["x_signature"] = "invalid"

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

        self.assert_not_verified()

    def test_confirm_wrong_receiver(self):
        _, notification, order = self.prepare_confirmation()

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(
                notification,
                order,
                receiver_id="999999",
            )

        self.assert_not_verified()

    def test_confirm_wrong_external_reference(self):
        _, notification, order = self.prepare_confirmation()

        order["external_reference"] = "unrelated-order"

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

        self.assert_not_verified()

    def test_confirm_wrong_order_id(self):
        _, notification, order = self.prepare_confirmation()

        order["id"] = "ORD-OTHER"

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

        self.assert_not_verified()

    def test_confirm_wrong_order_type(self):
        _, notification, order = self.prepare_confirmation()

        order["type"] = "point"

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

        self.assert_not_verified()

    def test_confirm_wrong_currency(self):
        _, notification, order = self.prepare_confirmation()

        order["currency_id"] = "USD"

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

        self.assert_not_verified()

    def test_confirm_expired_session(self):
        session, notification, order = (
            self.prepare_confirmation()
        )

        self.db.execute(
            """UPDATE payment_provider_webhook_verifications
               SET created_at='2000-01-01 00:00:00',
                   expires_at='2000-01-01 00:15:00'
               WHERE id=?""",
            (session["id"],),
        )

        self.db.commit()

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

        self.assert_not_verified()

    def test_confirm_disabled_account(self):
        _, notification, order = self.prepare_confirmation()

        # Simulate an inconsistent administrative state directly
        # in the isolated test database.
        self.db.execute(
            """UPDATE payment_provider_accounts
               SET status='disabled'
               WHERE id=?""",
            (self.account_id,),
        )
        self.db.commit()

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

        self.assert_not_verified()

    def test_security_blocks_disable_pending_verification(self):
        self.prepare_confirmation()

        with self.assertRaisesRegex(
            PaymentProviderAccountStateError,
            "verificacao administrativa nao resolvida",
        ):
            self.accounts.disable_account(
                self.account_id,
                actor_user_id=self.actor_id,
            )

        account = self.db.execute(
            "SELECT status FROM payment_provider_accounts WHERE id=?",
            (self.account_id,),
        ).fetchone()

        self.assertEqual(account["status"], "validated")
        self.assert_not_verified()

    def test_security_blocks_transfer_pending_verification(self):
        from src.services.user_permissions import (
            transfer_permission,
            PAYMENT_PROVIDER_ACCOUNTS_ADMIN,
            has_permission,
        )

        self.prepare_confirmation()

        target = self.db.execute(
            """SELECT id FROM users
               WHERE id<>? AND active=1 AND role='manager'
               ORDER BY id LIMIT 1""",
            (self.actor_id,),
        ).fetchone()

        self.assertIsNotNone(target)

        target_id = target["id"]

        with self.assertRaisesRegex(
            PermissionError,
            "Conclua a verificacao pendente",
        ):
            transfer_permission(
                self.db,
                permission=PAYMENT_PROVIDER_ACCOUNTS_ADMIN,
                from_user_id=self.actor_id,
                to_user_id=target_id,
            )

        self.assertTrue(
            has_permission(
                self.db,
                self.actor_id,
                PAYMENT_PROVIDER_ACCOUNTS_ADMIN,
            )
        )

        self.assert_not_verified()

    def test_security_blocks_repeated_verification(self):
        _, notification, order = self.prepare_confirmation()

        self.confirm(notification, order)

        with self.assertRaisesRegex(
            PaymentProviderAccountStateError,
            "Webhook ja verificado",
        ):
            self.start()

        count = self.db.execute(
            """SELECT COUNT(*) AS total
               FROM payment_provider_webhook_verifications
               WHERE account_id=?""",
            (self.account_id,),
        ).fetchone()

        self.assertEqual(count["total"], 1)

    def test_security_blocks_cancel_financial_link(self):
        from unittest.mock import patch

        session, order = self.prepare_expired_order()

        self.create_financial_payment()

        order["status"] = "action_required"
        order["transactions"]["payments"][0]["id"] = "PAY-CONFLICT"

        with patch(
            "src.services.payment_provider_webhook_verification.get_current_user",
            return_value={"id": 123456},
        ), patch(
            "src.services.payment_provider_webhook_verification.get_order",
            return_value=order,
        ), patch(
            "src.services.mercadopago.cancel_order",
        ) as cancel:

            with self.assertRaisesRegex(
                PaymentProviderAccountStateError,
                "Pagamento possui vinculo financeiro",
            ):
                self.accounts.db.commit()

                from src.services.payment_provider_webhook_verification import (
                    PaymentProviderWebhookVerificationService,
                )

                service = PaymentProviderWebhookVerificationService(
                    self.accounts
                )

                service.close_expired_verification(
                    session["id"],
                    actor_user_id=self.actor_id,
                    cancel_pending=True,
                )

            cancel.assert_not_called()

        current = self.db.execute(
            """SELECT status
               FROM payment_provider_webhook_verifications
               WHERE id=?""",
            (session["id"],),
        ).fetchone()

        self.assertEqual(current["status"], "pending")

    def test_confirm_revoked_permission(self):
        _, notification, order = self.prepare_confirmation()

        self.db.execute(
            """DELETE FROM user_permissions
               WHERE user_id=?""",
            (self.actor_id,),
        )

        self.db.commit()

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

        self.assert_not_verified()

    def test_confirm_repeated_notification(self):
        _, notification, order = self.prepare_confirmation()

        first = self.confirm(notification, order)
        second = self.confirm(notification, order)

        self.assertEqual(first["id"], second["id"])
        self.assertEqual(second["status"], "verified")

        self.assertEqual(
            first["verified_at"],
            second["verified_at"],
        )

        self.assertEqual(
            first["provider_request_id"],
            second["provider_request_id"],
        )

        count = self.db.execute(
            """SELECT COUNT(*)
               FROM payment_provider_audit
               WHERE account_id=?
                 AND action='webhook_verify'
                 AND success=TRUE""",
            (self.account_id,),
        ).fetchone()[0]

        self.assertEqual(count, 1)

    def test_repeated_notification_invalid_signature(self):
        _, notification, order = self.prepare_confirmation()

        self.confirm(notification, order)

        notification["x_signature"] = "invalid"

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

    def test_repeated_notification_without_external_calls(self):
        _, notification, order = self.prepare_confirmation()

        first = self.confirm(notification, order)

        module = (
            "src.services.payment_provider_webhook_verification"
        )

        with patch(
            module + ".get_current_user"
        ) as receiver, patch(
            module + ".get_order"
        ) as fetch_order:

            second = self.service.confirm_notification(
                **notification
            )

            receiver.assert_not_called()
            fetch_order.assert_not_called()

        self.assertEqual(
            first["verified_at"],
            second["verified_at"],
        )

    def test_repeated_notification_after_session_expiration(self):
        session, notification, order = (
            self.prepare_confirmation()
        )

        first = self.confirm(notification, order)

        self.db.execute(
            """UPDATE payment_provider_webhook_verifications
               SET created_at='2000-01-01 00:00:00',
                   expires_at='2000-01-01 00:15:00'
               WHERE id=?""",
            (session["id"],),
        )

        self.db.commit()

        second = self.confirm(notification, order)

        self.assertEqual(second["status"], "verified")

        self.assertEqual(
            first["verified_at"],
            second["verified_at"],
        )

    def test_confirm_is_atomic_when_audit_fails(self):
        session, notification, order = (
            self.prepare_confirmation()
        )

        with patch.object(
            self.accounts,
            "_audit",
            side_effect=RuntimeError("simulated failure"),
        ):
            with self.assertRaises(RuntimeError):
                self.confirm(notification, order)

        current = self.service.find_by_order(
            notification["order_id"]
        )

        self.assertEqual(current["status"], "pending")
        self.assertIsNone(current["verified_at"])
        self.assertIsNone(current["provider_request_id"])

        self.assert_not_verified()

    def test_confirmation_preserves_legacy_receiver(self):
        _, notification, order = self.prepare_confirmation()

        self.confirm(notification, order)

        resolved = self.accounts.resolve_for_new_charge()

        self.assertTrue(resolved.is_legacy)
        self.assertIsNone(resolved.account_id)

    def test_confirmation_creates_no_financial_records(self):
        _, notification, order = self.prepare_confirmation()

        self.confirm(notification, order)

        for table in (
            "sales",
            "bar_credit_topups",
            "sports_installment_payment_attempts",
        ):
            with self.subTest(table=table):
                count = self.db.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]

                self.assertEqual(count, 0)



    def prepare_binding(self):
        session = self.start()

        order = {
            "id": "ORD-BIND-TEST",
            "external_reference": session["external_reference"],
            "type": "online",
            "currency_id": "BRL",
            "total_amount": "1.00",
            "transactions": {
                "payments": [{
                    "id": "PAY-ADMIN-TEST",
                    "amount": "1.00",
                    "payment_method": {
                        "id": "pix",
                        "type": "bank_transfer",
                    },
                }]
            },
            "status": "action_required",
        }

        return session, order

    def bind(self, session, order, **overrides):
        values = {
            "order": order,
            "actor_user_id": self.actor_id,
            "credential_id": session["credential_id"],
        }

        values.update(overrides)

        return self.service.bind_created_order(
            session["id"],
            **values,
        )

    def test_bind_rejects_non_pix_payment(self):
        session, order = self.prepare_binding()

        order["transactions"]["payments"][0][
            "payment_method"
        ]["id"] = "visa"

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.bind(session, order)

    def test_bind_rejects_multiple_payments(self):
        session, order = self.prepare_binding()

        payments = order["transactions"]["payments"]
        payments.append(dict(payments[0]))

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.bind(session, order)

    def test_confirm_rejects_wrong_total_amount(self):
        _, notification, order = self.prepare_confirmation()

        order["total_amount"] = "2.00"

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

        self.assert_not_verified()

    def test_confirm_rejects_non_pix_payment(self):
        _, notification, order = self.prepare_confirmation()

        order["transactions"]["payments"][0][
            "payment_method"
        ]["id"] = "visa"

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

        self.assert_not_verified()

    def test_confirm_rejects_wrong_payment_amount(self):
        _, notification, order = self.prepare_confirmation()

        order["transactions"]["payments"][0][
            "amount"
        ] = "0.50"

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

        self.assert_not_verified()

    def test_confirm_rejects_missing_payments(self):
        _, notification, order = self.prepare_confirmation()

        order.pop("transactions")

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

        self.assert_not_verified()

    def create_admin_order(self, session, **overrides):
        values = {
            "actor_user_id": self.actor_id,
            "payer_email": "payer@example.com",
        }

        values.update(overrides)

        return self.service.create_verification_order(
            session["id"],
            **values,
        )

    def test_create_order_retry_rejects_changed_email(self):
        from src.services.mercadopago import MercadoPagoConnectionError

        session, order = self.prepare_binding()

        module = (
            "src.services.payment_provider_webhook_verification"
        )

        with patch(
            module + ".get_current_user",
            return_value={"id": "123456"},
        ), patch(
            "src.services.mercadopago.create_pix_order",
            side_effect=MercadoPagoConnectionError("timeout"),
        ) as create:

            with self.assertRaises(MercadoPagoConnectionError):
                self.create_admin_order(session)

            with self.assertRaises(PaymentProviderAccountStateError):
                self.create_admin_order(
                    session,
                    payer_email="another@example.com",
                )

            self.assertEqual(create.call_count, 1)

        row = self.db.execute(
            """SELECT payer_email
               FROM payment_provider_webhook_verifications
               WHERE id=?""",
            (session["id"],),
        ).fetchone()

        self.assertEqual(
            row["payer_email"],
            "payer@example.com",
        )

        self.assert_not_verified()

    def test_expired_session_with_external_attempt_blocks_new_session(self):
        from src.services.mercadopago import MercadoPagoConnectionError

        session, order = self.prepare_binding()

        module = (
            "src.services.payment_provider_webhook_verification"
        )

        with patch(
            module + ".get_current_user",
            return_value={"id": "123456"},
        ), patch(
            "src.services.mercadopago.create_pix_order",
            side_effect=MercadoPagoConnectionError("timeout"),
        ):

            with self.assertRaises(MercadoPagoConnectionError):
                self.create_admin_order(session)

        self.db.execute(
            """UPDATE payment_provider_webhook_verifications
               SET created_at='2000-01-01 00:00:00',
                   expires_at='2000-01-01 00:15:00'
               WHERE id=?""",
            (session["id"],),
        )

        self.db.commit()

        with self.assertRaises(PaymentProviderAccountStateError):
            self.start()

        row = self.db.execute(
            """SELECT status,payer_email
               FROM payment_provider_webhook_verifications
               WHERE id=?""",
            (session["id"],),
        ).fetchone()

        self.assertEqual(row["status"], "pending")
        self.assertEqual(
            row["payer_email"],
            "payer@example.com",
        )

        self.assert_not_verified()

    def test_expired_bound_order_blocks_new_session(self):
        session, order = self.prepare_binding()

        self.bind(session, order)

        self.db.execute(
            """UPDATE payment_provider_webhook_verifications
               SET created_at='2000-01-01 00:00:00',
                   expires_at='2000-01-01 00:15:00'
               WHERE id=?""",
            (session["id"],),
        )

        self.db.commit()

        with self.assertRaises(PaymentProviderAccountStateError):
            self.start()

        result = self.service.find_by_order(order["id"])

        self.assertEqual(result["status"], "pending")
        self.assert_not_verified()

    def test_create_verification_order_success(self):
        session, order = self.prepare_binding()

        module = (
            "src.services.payment_provider_webhook_verification"
        )

        with patch(
            module + ".get_current_user",
            return_value={"id": "123456"},
        ), patch(
            "src.services.mercadopago.create_pix_order",
            return_value=order,
        ) as create:

            result = self.create_admin_order(session)

            arguments = create.call_args.args

            self.assertEqual(arguments[1], session["external_reference"])
            self.assertEqual(arguments[2], 100)
            self.assertEqual(arguments[3], session["external_reference"])
            self.assertEqual(arguments[4], "payer@example.com")

        self.assertEqual(result["provider_order_id"], order["id"])
        self.assertEqual(result["status"], "pending")
        self.assert_not_verified()

    def test_create_verification_order_timeout_and_retry(self):
        from src.services.mercadopago import MercadoPagoConnectionError

        session, order = self.prepare_binding()

        module = (
            "src.services.payment_provider_webhook_verification"
        )

        with patch(
            module + ".get_current_user",
            return_value={"id": "123456"},
        ), patch(
            "src.services.mercadopago.create_pix_order",
            side_effect=[
                MercadoPagoConnectionError("timeout"),
                order,
            ],
        ) as create:

            with self.assertRaises(MercadoPagoConnectionError):
                self.create_admin_order(session)

            self.assertFalse(
                self.accounts._connection_in_transaction()
            )

            result = self.create_admin_order(session)

            self.assertEqual(create.call_count, 2)

            self.assertEqual(
                create.call_args_list[0],
                create.call_args_list[1],
            )

        self.assertEqual(result["provider_order_id"], order["id"])
        self.assert_not_verified()

    def test_create_verification_order_recovers_bound_order(self):
        session, order = self.prepare_binding()

        self.bind(session, order)

        module = (
            "src.services.payment_provider_webhook_verification"
        )

        with patch(
            module + ".get_current_user",
            return_value={"id": "123456"},
        ), patch(
            module + ".get_order",
            return_value=order,
        ) as fetch, patch(
            "src.services.mercadopago.create_pix_order"
        ) as create:

            result = self.create_admin_order(session)

            create.assert_not_called()
            fetch.assert_called_once()

        self.assertEqual(result["provider_order_id"], order["id"])

    def test_create_verification_order_wrong_receiver(self):
        session, order = self.prepare_binding()

        module = (
            "src.services.payment_provider_webhook_verification"
        )

        with patch(
            module + ".get_current_user",
            return_value={"id": "999999"},
        ), patch(
            "src.services.mercadopago.create_pix_order"
        ) as create:

            with self.assertRaises(PaymentProviderAccountStateError):
                self.create_admin_order(session)

            create.assert_not_called()

    def test_create_verification_order_wrong_actor(self):
        session, order = self.prepare_binding()

        with patch(
            "src.services.mercadopago.create_pix_order"
        ) as create:

            with self.assertRaises(PaymentProviderAccountStateError):
                self.create_admin_order(
                    session,
                    actor_user_id=self.actor_id + 999,
                )

            create.assert_not_called()

    def test_create_verification_order_invalid_email(self):
        session, order = self.prepare_binding()

        with patch(
            "src.services.mercadopago.create_pix_order"
        ) as create:

            with self.assertRaises(PaymentProviderAccountStateError):
                self.create_admin_order(
                    session,
                    payer_email="invalid-email",
                )

            create.assert_not_called()

    def test_create_verification_order_without_external_transaction(self):
        session, order = self.prepare_binding()

        module = (
            "src.services.payment_provider_webhook_verification"
        )

        def receiver(*args, **kwargs):
            self.assertFalse(
                self.accounts._connection_in_transaction()
            )
            return {"id": "123456"}

        def create(*args, **kwargs):
            self.assertFalse(
                self.accounts._connection_in_transaction()
            )
            return order

        with patch(
            module + ".get_current_user",
            side_effect=receiver,
        ), patch(
            "src.services.mercadopago.create_pix_order",
            side_effect=create,
        ):

            self.create_admin_order(session)

    def test_create_verification_order_invalid_provider_response(self):
        session, order = self.prepare_binding()

        order["total_amount"] = "10.00"

        module = (
            "src.services.payment_provider_webhook_verification"
        )

        with patch(
            module + ".get_current_user",
            return_value={"id": "123456"},
        ), patch(
            "src.services.mercadopago.create_pix_order",
            return_value=order,
        ):

            with self.assertRaises(PaymentProviderAccountStateError):
                self.create_admin_order(session)

        self.assertIsNone(
            self.service.find_by_order(order["id"])
        )

        self.assert_not_verified()

    def prepare_expired_order(self):
        session, order = self.prepare_binding()

        self.bind(session, order)

        self.db.execute(
            """UPDATE payment_provider_webhook_verifications
               SET created_at='2000-01-01 00:00:00',
                   expires_at='2000-01-01 00:15:00'
               WHERE id=?""",
            (session["id"],),
        )

        self.db.commit()

        order["status"] = "expired"
        order["total_paid_amount"] = "0.00"

        return session, order

    def close_admin_order(self, session, order):
        module = (
            "src.services.payment_provider_webhook_verification"
        )

        with patch(
            module + ".get_current_user",
            return_value={"id": "123456"},
        ), patch(
            module + ".get_order",
            return_value=order,
        ), patch(
            "src.services.mercadopago.create_pix_order"
        ) as create, patch(
            "src.services.mercadopago.cancel_order"
        ) as cancel:

            try:
                return self.service.close_expired_verification(
                    session["id"],
                    actor_user_id=self.actor_id,
                )
            finally:
                create.assert_not_called()
                cancel.assert_not_called()

    def cancel_admin_order(
        self,
        session,
        responses,
        cancel_error=None,
    ):
        module = (
            "src.services.payment_provider_webhook_verification"
        )

        with patch(
            module + ".get_current_user",
            return_value={"id": "123456"},
        ), patch(
            module + ".get_order",
            side_effect=responses,
        ), patch(
            "src.services.mercadopago.cancel_order",
            side_effect=cancel_error,
        ) as cancel, patch(
            "src.services.mercadopago.create_pix_order"
        ) as create:

            try:
                result = self.service.close_expired_verification(
                    session["id"],
                    actor_user_id=self.actor_id,
                    cancel_pending=True,
                )

                return result, cancel.call_count

            finally:
                create.assert_not_called()

    def test_cancel_admin_order_confirmed(self):
        session, order = self.prepare_expired_order()

        pending = dict(order, status="action_required")
        canceled = dict(order, status="canceled")

        result, calls = self.cancel_admin_order(
            session,
            [pending, canceled],
        )

        self.assertEqual(calls, 1)
        self.assertEqual(result["status"], "canceled")
        self.assert_not_verified()

    def test_cancel_admin_order_timeout_preserves_session(self):
        from src.services.mercadopago import MercadoPagoConnectionError

        session, order = self.prepare_expired_order()

        pending = dict(order, status="action_required")

        with self.assertRaises(MercadoPagoConnectionError):
            self.cancel_admin_order(
                session,
                [pending],
                cancel_error=MercadoPagoConnectionError("timeout"),
            )

        result = self.service.find_by_order(order["id"])

        self.assertEqual(result["status"], "pending")
        self.assert_not_verified()

    def test_cancel_admin_order_not_confirmed(self):
        session, order = self.prepare_expired_order()

        pending = dict(order, status="action_required")

        with self.assertRaises(PaymentProviderAccountStateError):
            self.cancel_admin_order(
                session,
                [pending, pending],
            )

        result = self.service.find_by_order(order["id"])

        self.assertEqual(result["status"], "pending")

    def test_cancel_admin_order_already_expired(self):
        session, order = self.prepare_expired_order()

        result, calls = self.cancel_admin_order(
            session,
            [order],
        )

        self.assertEqual(calls, 0)
        self.assertEqual(result["status"], "expired")

    def test_cancel_admin_order_paid_during_cancellation(self):
        session, order = self.prepare_expired_order()

        pending = dict(order, status="action_required")

        paid = dict(
            order,
            status="processed",
            status_detail="accredited",
            total_paid_amount="1.00",
        )

        with self.assertRaises(PaymentProviderAccountStateError):
            self.cancel_admin_order(
                session,
                [pending, paid],
            )

        result = self.service.find_by_order(order["id"])

        self.assertEqual(result["status"], "pending")
        self.assert_not_verified()

    def test_close_expired_order(self):
        session, order = self.prepare_expired_order()

        result = self.close_admin_order(session, order)

        self.assertEqual(result["status"], "expired")

        new_session = self.start()

        self.assertNotEqual(
            new_session["id"],
            session["id"],
        )

        self.assert_not_verified()

    def test_close_canceled_order(self):
        session, order = self.prepare_expired_order()

        order["status"] = "canceled"

        result = self.close_admin_order(session, order)

        self.assertEqual(result["status"], "canceled")

    def test_close_rejects_pending_order(self):
        session, order = self.prepare_expired_order()

        order["status"] = "action_required"

        with self.assertRaises(PaymentProviderAccountStateError):
            self.close_admin_order(session, order)

        result = self.service.find_by_order(order["id"])

        self.assertEqual(result["status"], "pending")

    def test_close_rejects_paid_order(self):
        session, order = self.prepare_expired_order()

        order["status"] = "processed"
        order["status_detail"] = "accredited"
        order["total_paid_amount"] = "1.00"

        with self.assertRaises(PaymentProviderAccountStateError):
            self.close_admin_order(session, order)

        self.assert_not_verified()

    def test_close_rejects_divergent_reference(self):
        session, order = self.prepare_expired_order()

        order["external_reference"] = "another-reference"

        with self.assertRaises(PaymentProviderAccountStateError):
            self.close_admin_order(session, order)

    def test_close_rejects_nonzero_paid_amount(self):
        session, order = self.prepare_expired_order()

        order["total_paid_amount"] = "1.00"

        with self.assertRaises(PaymentProviderAccountStateError):
            self.close_admin_order(session, order)

        result = self.service.find_by_order(order["id"])

        self.assertEqual(result["status"], "pending")

    def prepare_recovery(self):
        from src.services.mercadopago import MercadoPagoConnectionError

        session, order = self.prepare_binding()

        module = (
            "src.services.payment_provider_webhook_verification"
        )

        with patch(
            module + ".get_current_user",
            return_value={"id": "123456"},
        ), patch(
            "src.services.mercadopago.create_pix_order",
            side_effect=MercadoPagoConnectionError("timeout"),
        ):
            with self.assertRaises(MercadoPagoConnectionError):
                self.create_admin_order(session)

        return session, order

    def recover_admin_order(self, session, order, **overrides):
        module = (
            "src.services.payment_provider_webhook_verification"
        )

        values = {
            "actor_user_id": self.actor_id,
            "order_id": order["id"],
        }

        values.update(overrides)

        with patch(
            module + ".get_current_user",
            return_value={"id": "123456"},
        ), patch(
            module + ".get_order",
            return_value=order,
        ), patch(
            "src.services.mercadopago.create_pix_order"
        ) as create:

            try:
                return self.service.recover_verification_order(
                    session["id"],
                    **values,
                )
            finally:
                create.assert_not_called()

    def test_recover_order_after_timeout(self):
        session, order = self.prepare_recovery()

        result = self.recover_admin_order(session, order)

        self.assertEqual(result["provider_order_id"], order["id"])
        self.assertEqual(result["status"], "pending")
        self.assert_not_verified()

    def test_recover_order_after_session_expiration(self):
        session, order = self.prepare_recovery()

        self.db.execute(
            """UPDATE payment_provider_webhook_verifications
               SET created_at='2000-01-01 00:00:00',
                   expires_at='2000-01-01 00:15:00'
               WHERE id=?""",
            (session["id"],),
        )

        self.db.commit()

        result = self.recover_admin_order(session, order)

        self.assertEqual(result["provider_order_id"], order["id"])
        self.assert_not_verified()

    def test_recover_order_rejects_wrong_reference(self):
        session, order = self.prepare_recovery()

        order["external_reference"] = "another-reference"

        with self.assertRaises(PaymentProviderAccountStateError):
            self.recover_admin_order(session, order)

    def test_recover_order_rejects_wrong_actor(self):
        session, order = self.prepare_recovery()

        with self.assertRaises(PaymentProviderAccountStateError):
            self.recover_admin_order(
                session,
                order,
                actor_user_id=self.actor_id + 999,
            )

    def test_recover_order_without_external_attempt(self):
        session, order = self.prepare_binding()

        with self.assertRaises(PaymentProviderAccountStateError):
            self.recover_admin_order(session, order)

    def test_recover_order_rejects_wrong_amount(self):
        session, order = self.prepare_recovery()

        order["total_amount"] = "50.00"

        with self.assertRaises(PaymentProviderAccountStateError):
            self.recover_admin_order(session, order)

        self.assert_not_verified()

    def test_bind_valid_order(self):
        session, order = self.prepare_binding()

        result = self.bind(session, order)

        self.assertEqual(
            result["provider_order_id"],
            order["id"],
        )

        self.assertEqual(result["status"], "pending")
        self.assertIsNone(result["verified_at"])

        self.assert_not_verified()

    def test_bind_same_order_is_idempotent(self):
        session, order = self.prepare_binding()

        first = self.bind(session, order)
        second = self.bind(session, order)

        self.assertEqual(first["id"], second["id"])

        count = self.db.execute(
            """SELECT COUNT(*) FROM payment_provider_audit
               WHERE account_id=?
                 AND details_json LIKE
                     '%webhook_verification_order_bound%'""",
            (self.account_id,),
        ).fetchone()[0]

        self.assertEqual(count, 1)

    def test_bind_different_order_is_rejected(self):
        session, order = self.prepare_binding()

        self.bind(session, order)

        order["id"] = "ORD-DIFFERENT"

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.bind(session, order)

    def test_bind_wrong_reference(self):
        session, order = self.prepare_binding()

        order["external_reference"] = "unrelated"

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.bind(session, order)

    def test_bind_wrong_actor(self):
        session, order = self.prepare_binding()

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.bind(
                session,
                order,
                actor_user_id=self.other_id,
            )

    def test_bind_wrong_credential(self):
        session, order = self.prepare_binding()

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.bind(
                session,
                order,
                credential_id=999999,
            )

    def test_bind_wrong_amount(self):
        session, order = self.prepare_binding()

        for amount in ("0.01", "2.00", "NaN", "invalid"):
            with self.subTest(amount=amount):
                order["total_amount"] = amount

                with self.assertRaises(
                    PaymentProviderAccountStateError
                ):
                    self.bind(session, order)

    def test_bind_wrong_currency(self):
        session, order = self.prepare_binding()

        order["currency_id"] = "USD"

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.bind(session, order)

    def test_bind_wrong_type(self):
        session, order = self.prepare_binding()

        order["type"] = "point"

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.bind(session, order)

    def test_bind_invalid_order_id(self):
        session, order = self.prepare_binding()

        for order_id in ("", "../orders", "a/b", "a?b"):
            with self.subTest(order_id=order_id):
                order["id"] = order_id

                with self.assertRaises(
                    PaymentProviderAccountStateError
                ):
                    self.bind(session, order)

    def test_bind_expired_session(self):
        session, order = self.prepare_binding()

        self.db.execute(
            """UPDATE payment_provider_webhook_verifications
               SET created_at='2000-01-01 00:00:00',
                   expires_at='2000-01-01 00:15:00'
               WHERE id=?""",
            (session["id"],),
        )

        self.db.commit()

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.bind(session, order)

    def test_bind_existing_financial_order_is_rejected(self):
        session, order = self.prepare_binding()

        player_id = self.db.execute(
            """INSERT INTO players(name,email)
               VALUES('Pagador','payer@example.com')"""
        ).lastrowid

        self.db.execute(
            """INSERT INTO sales
               (player_id,payment_method,total_cents,
                paid,payment_status,mercadopago_order_id)
               VALUES(?,'Pix',100,0,'pending',?)""",
            (player_id, order["id"]),
        )

        self.db.commit()

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.bind(session, order)

        self.assertIsNone(
            self.service.find_by_order(order["id"])
        )

    def test_bind_audit_failure_rolls_back(self):
        session, order = self.prepare_binding()

        with patch.object(
            self.accounts,
            "_audit",
            side_effect=RuntimeError("simulated failure"),
        ):
            with self.assertRaises(RuntimeError):
                self.bind(session, order)

        self.assertIsNone(
            self.service.find_by_order(order["id"])
        )

        self.assert_not_verified()



    def create_financial_payment(self):
        player_id = self.db.execute(
            """INSERT INTO players(name,email)
               VALUES('Pagador','payer@example.com')"""
        ).lastrowid

        self.db.execute(
            """INSERT INTO sales
               (player_id,payment_method,total_cents,
                paid,payment_status,mercadopago_payment_id)
               VALUES(?,'Pix',100,0,'pending','PAY-CONFLICT')""",
            (player_id,),
        )

        self.db.commit()

    def test_bind_existing_payment_id(self):
        session, order = self.prepare_binding()

        self.create_financial_payment()

        order["transactions"] = {
            "payments": [{"id": "PAY-CONFLICT"}]
        }

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.bind(session, order)

        self.assertIsNone(
            self.service.find_by_order(order["id"])
        )

    def test_confirm_existing_payment_id(self):
        _, notification, order = self.prepare_confirmation()

        self.create_financial_payment()

        order["transactions"] = {
            "payments": [{"id": "PAY-CONFLICT"}]
        }

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

        self.assert_not_verified()

    def test_confirm_existing_financial_order(self):
        _, notification, order = self.prepare_confirmation()

        player_id = self.db.execute(
            """INSERT INTO players(name,email)
               VALUES('Pagador','payer@example.com')"""
        ).lastrowid

        self.db.execute(
            """INSERT INTO sales
               (player_id,payment_method,total_cents,
                paid,payment_status,mercadopago_order_id)
               VALUES(?,'Pix',100,0,'pending',?)""",
            (player_id, order["id"]),
        )

        self.db.commit()

        with self.assertRaises(
            PaymentProviderAccountStateError
        ):
            self.confirm(notification, order)

        self.assert_not_verified()



    def test_routing_bound_order(self):
        session, order = self.prepare_binding()

        self.bind(session, order)

        self.assertTrue(
            self.service.is_administrative_order(order["id"])
        )

    def test_routing_unknown_order(self):
        self.assertFalse(
            self.service.is_administrative_order("ORD-UNKNOWN")
        )

    def test_routing_unbound_session(self):
        session, order = self.prepare_binding()

        self.assertFalse(
            self.service.is_administrative_order(order["id"])
        )

    def test_routing_without_migration(self):
        self.db.execute(
            "DROP TABLE payment_provider_webhook_verifications"
        )

        self.db.commit()

        self.assertFalse(self.service.schema_available())

        self.assertFalse(
            self.service.is_administrative_order("ORD-LEGACY")
        )

    def test_routing_invalid_identifiers(self):
        for order_id in (None, "", 123, "A" * 201):
            with self.subTest(order_id=order_id):
                self.assertFalse(
                    self.service.is_administrative_order(order_id)
                )



    def test_confirm_without_external_transaction(self):
        _, notification, order = self.prepare_confirmation()

        module = (
            "src.services.payment_provider_webhook_verification"
        )

        def fetch_receiver(*args, **kwargs):
            self.assertFalse(
                self.accounts._connection_in_transaction()
            )
            return {"id": "123456"}

        def fetch_order(*args, **kwargs):
            self.assertFalse(
                self.accounts._connection_in_transaction()
            )
            return order

        with patch(
            module + ".get_current_user",
            side_effect=fetch_receiver,
        ), patch(
            module + ".get_order",
            side_effect=fetch_order,
        ):
            result = self.service.confirm_notification(
                **notification
            )

        self.assertEqual(result["status"], "verified")

        self.assertFalse(
            self.accounts._connection_in_transaction()
        )

    def test_confirm_rejects_existing_transaction(self):
        _, notification, order = self.prepare_confirmation()

        self.db.execute("BEGIN")

        try:
            with self.assertRaises(
                PaymentProviderAccountStateError
            ):
                self.confirm(notification, order)

            self.assertTrue(
                self.accounts._connection_in_transaction()
            )

            self.assert_not_verified()
        finally:
            self.db.rollback()

    def test_confirm_external_failure_preserves_pending(self):
        _, notification, order = self.prepare_confirmation()

        module = (
            "src.services.payment_provider_webhook_verification"
        )

        with patch(
            module + ".get_current_user",
            return_value={"id": "123456"},
        ), patch(
            module + ".get_order",
            side_effect=RuntimeError("simulated API failure"),
        ):
            with self.assertRaises(RuntimeError):
                self.service.confirm_notification(
                    **notification
                )

        self.assertFalse(
            self.accounts._connection_in_transaction()
        )

        session = self.service.find_by_order(
            notification["order_id"]
        )

        self.assertEqual(session["status"], "pending")
        self.assertIsNone(session["verified_at"])

        self.assert_not_verified()


if __name__ == "__main__":
    unittest.main()
