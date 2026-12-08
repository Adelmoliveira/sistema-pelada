import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import app
from src.db import (
    get_db,
    initialize_sqlite_database,
)
from src.routes.auth import make_password_hash
from src.services.mercadopago import MercadoPagoError
from src.services.payment_provider_crypto import generate_key
from src.services.user_permissions import (
    PAYMENT_PROVIDER_ACCOUNTS_ADMIN,
    assign_initial_or_recovery_permission,
)


class PaymentProviderAccountAdminTests(unittest.TestCase):
    def setUp(self):
        self.original_config = {
            key: app.config.get(key)
            for key in (
                "TESTING",
                "DATABASE",
                "DATABASE_URL",
                "WTF_CSRF_ENABLED",
                "MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED",
                "PAYMENT_CREDENTIALS_ENCRYPTION_KEY",
                "MERCADOPAGO_ACCESS_TOKEN",
                "MERCADOPAGO_WEBHOOK_SECRET",
            )
        }
        self.tempdir = tempfile.TemporaryDirectory()
        self.database = str(Path(self.tempdir.name) / "admin.db")
        initialize_sqlite_database(self.database)
        app.config.update(
            TESTING=True,
            DATABASE=self.database,
            DATABASE_URL=None,
            WTF_CSRF_ENABLED=True,
            MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED=True,
            PAYMENT_CREDENTIALS_ENCRYPTION_KEY=generate_key(),
            MERCADOPAGO_ACCESS_TOKEN="legacy-token",
            MERCADOPAGO_WEBHOOK_SECRET="legacy-webhook",
        )
        with app.app_context():
            db = get_db()
            self.manager_id = db.execute(
                """INSERT INTO users(username,name,password_hash,role)
                   VALUES(?,?,?,'manager')""",
                ("authorized.manager", "Gestor autorizado", make_password_hash("senha-segura")),
            ).lastrowid
            self.other_manager_id = db.execute(
                """INSERT INTO users(username,name,password_hash,role)
                   VALUES(?,?,?,'manager')""",
                ("other.manager", "Outro gestor", make_password_hash("outra-senha")),
            ).lastrowid
            self.staff_id = db.execute(
                """INSERT INTO users(username,name,password_hash,role)
                   VALUES(?,?,?,'staff')""",
                ("staff.user", "Atendimento", make_password_hash("senha-staff")),
            ).lastrowid
            db.execute(
                """INSERT INTO user_permissions(user_id,permission,granted_by)
                   VALUES(?,'payment_provider_accounts_admin',NULL)""",
                (self.manager_id,),
            )
            db.commit()
        self.client = app.test_client()
        self.login(self.manager_id)

    def tearDown(self):
        app.config.update(self.original_config)
        self.tempdir.cleanup()

    def login(self, user_id):
        with self.client.session_transaction() as session:
            session.clear()
            session["user_id"] = user_id

    def csrf(self):
        response = self.client.get("/administracao/mercado-pago")
        self.assertEqual(response.status_code, 200)
        match = re.search(r'name="csrf_token" value="([^"]+)"', response.get_data(as_text=True))
        self.assertIsNotNone(match)
        return match.group(1)

    def query_one(self, sql, params=()):
        with app.app_context():
            return get_db().execute(sql, params).fetchone()

    def valid_form(self, csrf_token=None):
        data = {
            "display_name": "Diretoria futura",
            "access_token": "APP_USR-production-token",
            "webhook_secret": "webhook-production-secret",
            "current_password": "senha-segura",
        }
        if csrf_token:
            data["csrf_token"] = csrf_token
        return data

    def test_authorized_page_is_no_store_responsive_and_contains_official_domain_only(self):
        response = self.client.get("/administracao/mercado-pago")
        html = response.get_data(as_text=True)

        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertIn('data-responsive-admin="true"', html)
        self.assertIn("https://gpcta.com.br/webhooks/mercadopago", html)
        self.assertNotIn("vercel.app", html.lower())
        self.assertNotIn("supabase.co", html.lower())
        self.assertIn("Pagamentos concluídos permanecem", html)
        self.assertNotIn("Ativar conta recebedora", html)
        self.assertNotIn("Ativa\u00e7\u00e3o bloqueada nesta etapa", html)
        self.assertIn("Requisitos para ativa\u00e7\u00e3o", html)
        self.assertNotIn('name="operation" value="activate"', html)
        admin_template = Path("templates/payment_provider_accounts.html").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("localStorage", admin_template)
        self.assertNotIn("sessionStorage", admin_template)
        self.assertNotIn("indexedDB", admin_template)
        self.assertNotIn('name="access_token" value=', html)
        self.assertNotIn('name="webhook_secret" value=', html)
        self.assertEqual(html.count('class="mp-help"'), 6)
        self.assertIn('https://www.mercadopago.com.br/developers/panel/app', html)
        self.assertIn('id="copy-webhook-url"', html)
        self.assertIn('Order (Mercado Pago)', html)
        self.assertIn('id="display-name" name="display_name" maxlength="120" required placeholder="Ex.: Diretoria 2027" autocomplete="off"', html)
        self.assertIn('id="current-password" name="current_password" type="password" required autocomplete="current-password"', html)
        self.assertNotIn('aria-label="Ajuda sobre ativação da conta recebedora"', html)
        self.assertIn('aria-label="Ajuda sobre transferência de autorização"', html)

    def test_manager_without_specific_permission_and_non_manager_are_forbidden(self):
        self.login(self.other_manager_id)
        manager = self.client.get(
            "/administracao/mercado-pago", headers={"Accept": "application/json"}
        )
        self.assertEqual(manager.status_code, 403)
        self.assertIn("no-store", manager.headers["Cache-Control"])

        self.login(self.staff_id)
        staff = self.client.get(
            "/administracao/mercado-pago", headers={"Accept": "application/json"}
        )
        self.assertEqual(staff.status_code, 403)

    def test_feature_flag_disabled_hides_page_and_operations(self):
        app.config["MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED"] = False
        self.assertEqual(self.client.get("/administracao/mercado-pago").status_code, 404)

    def test_csrf_is_required(self):
        response = self.client.post(
            "/administracao/mercado-pago/validar", data=self.valid_form()
        )
        self.assertEqual(response.status_code, 303)
        count = self.query_one(
            "SELECT COUNT(*) AS total FROM payment_provider_accounts"
        )["total"]
        self.assertEqual(count, 0)

    def test_reauthentication_failure_is_audited_without_storing_credentials(self):
        data = self.valid_form(self.csrf())
        data["current_password"] = "senha-incorreta"
        response = self.client.post("/administracao/mercado-pago/validar", data=data)
        self.assertEqual(response.status_code, 303)
        audit = self.query_one(
            """SELECT action,success,details_json FROM payment_provider_audit
               ORDER BY id DESC LIMIT 1"""
        )
        self.assertEqual((audit["action"], audit["success"]), ("change_attempt", 0))
        self.assertIn("reauthenticate", audit["details_json"])
        self.assertNotIn("APP_USR-production-token", audit["details_json"])

    @patch("src.routes.payment_provider_accounts.get_current_user")
    def test_valid_account_is_encrypted_and_identity_is_masked(self, identity):
        identity.return_value = {"id": 987654, "email": "director@example.com"}
        response = self.client.post(
            "/administracao/mercado-pago/validar", data=self.valid_form(self.csrf())
        )
        self.assertEqual(response.status_code, 303)
        account = self.query_one(
            "SELECT * FROM payment_provider_accounts ORDER BY id DESC LIMIT 1"
        )
        credential = self.query_one(
            "SELECT * FROM payment_provider_credentials WHERE account_id=?",
            (account["id"],),
        )
        self.assertEqual(account["status"], "validated")
        self.assertEqual(account["provider_user_id"], "987654")
        self.assertEqual(account["provider_email_masked"], "d***@example.com")
        self.assertIsNone(account["webhook_verified_at"])
        self.assertIsNone(account["operational_tested_at"])
        self.assertNotIn(b"APP_USR-production-token", credential["access_token_ciphertext"])
        self.assertNotIn(b"webhook-production-secret", credential["webhook_secret_ciphertext"])
        page = self.client.get("/administracao/mercado-pago").get_data(as_text=True)
        self.assertNotIn("APP_USR-production-token", page)
        self.assertNotIn("webhook-production-secret", page)
        self.assertIn("d***@example.com", page)

    @patch("src.routes.payment_provider_accounts.get_current_user")
    def test_invalid_token_records_failed_validation_without_exposing_provider_error(self, identity):
        identity.side_effect = MercadoPagoError("provider detail must remain private")
        response = self.client.post(
            "/administracao/mercado-pago/validar", data=self.valid_form(self.csrf())
        )
        self.assertEqual(response.status_code, 303)
        account = self.query_one(
            "SELECT status,last_validation_error FROM payment_provider_accounts ORDER BY id DESC LIMIT 1"
        )
        self.assertEqual(account["status"], "validation_failed")
        self.assertEqual(account["last_validation_error"], "identity_validation_failed")
        page = self.client.get("/administracao/mercado-pago").get_data(as_text=True)
        self.assertNotIn("provider detail must remain private", page)

    @patch("src.routes.payment_provider_accounts.get_current_user")
    def test_validation_attempts_are_rate_limited(self, identity):
        with app.app_context():
            db = get_db()
            for _ in range(5):
                db.execute(
                    """INSERT INTO payment_provider_audit
                       (provider,action,success,actor_user_id)
                       VALUES('mercadopago','validation_failed',0,?)""",
                    (self.manager_id,),
                )
            db.commit()
        response = self.client.post(
            "/administracao/mercado-pago/validar", data=self.valid_form(self.csrf())
        )
        self.assertEqual(response.status_code, 429)
        identity.assert_not_called()

    @patch("src.routes.payment_provider_accounts.get_current_user")
    def test_direct_activation_is_blocked_and_audited(self, identity):
        identity.return_value = {"id": 123, "email": "new@example.com"}
        self.client.post(
            "/administracao/mercado-pago/validar", data=self.valid_form(self.csrf())
        )
        account = self.query_one(
            "SELECT id,status FROM payment_provider_accounts ORDER BY id DESC LIMIT 1"
        )
        response = self.client.post(
            f"/administracao/mercado-pago/{account['id']}/ativar",
            data={"csrf_token": self.csrf()},
        )
        self.assertEqual(response.status_code, 409)
        current = self.query_one(
            "SELECT status FROM payment_provider_accounts WHERE id=?", (account["id"],)
        )
        self.assertEqual(current["status"], "validated")
        audit = self.query_one(
            "SELECT action,success,details_json FROM payment_provider_audit ORDER BY id DESC LIMIT 1"
        )
        self.assertEqual((audit["action"], audit["success"]), ("change_attempt", 0))
        self.assertIn("activate_blocked", audit["details_json"])

    def test_authority_transfer_requires_password_and_moves_permission(self):
        token = self.csrf()
        denied = self.client.post(
            "/administracao/mercado-pago/transferir-autorizacao",
            data={
                "csrf_token": token,
                "target_manager_id": self.other_manager_id,
                "current_password": "wrong",
            },
        )
        self.assertEqual(denied.status_code, 303)
        self.assertIsNotNone(
            self.query_one(
                "SELECT 1 FROM user_permissions WHERE user_id=?", (self.manager_id,)
            )
        )

        accepted = self.client.post(
            "/administracao/mercado-pago/transferir-autorizacao",
            data={
                "csrf_token": self.csrf(),
                "target_manager_id": self.other_manager_id,
                "current_password": "senha-segura",
            },
        )
        self.assertEqual(accepted.status_code, 303)
        self.assertIsNone(
            self.query_one(
                "SELECT 1 FROM user_permissions WHERE user_id=?", (self.manager_id,)
            )
        )
        self.assertIsNotNone(
            self.query_one(
                "SELECT 1 FROM user_permissions WHERE user_id=?", (self.other_manager_id,)
            )
        )
        audit = self.query_one(
            "SELECT * FROM user_permission_audit ORDER BY id DESC LIMIT 1"
        )
        self.assertEqual(audit["action"], "transfer")
        self.assertEqual(audit["actor_user_id"], self.manager_id)
        self.assertEqual(audit["target_user_id"], self.other_manager_id)

    def test_authority_transfer_rejects_non_manager_and_inactive_manager(self):
        for target_id in (self.staff_id, self.other_manager_id):
            if target_id == self.other_manager_id:
                with app.app_context():
                    db = get_db()
                    db.execute("UPDATE users SET active=0 WHERE id=?", (target_id,))
                    db.commit()
            response = self.client.post(
                "/administracao/mercado-pago/transferir-autorizacao",
                data={
                    "csrf_token": self.csrf(),
                    "target_manager_id": target_id,
                    "current_password": "senha-segura",
                },
            )
            self.assertEqual(response.status_code, 303)
            self.assertIsNotNone(
                self.query_one(
                    "SELECT 1 FROM user_permissions WHERE user_id=?", (self.manager_id,)
                )
            )

    def test_database_initialization_never_grants_initial_permission(self):
        isolated = str(Path(self.tempdir.name) / "no-automatic-grant.db")
        initialize_sqlite_database(isolated)
        app.config["DATABASE"] = isolated
        with app.app_context():
            db = get_db()
            db.execute(
                """INSERT INTO users(username,name,password_hash,role)
                   VALUES('oldest','Gestor antigo','x','manager')"""
            )
            db.commit()
        initialize_sqlite_database(isolated)
        with app.app_context():
            total = get_db().execute(
                "SELECT COUNT(*) AS total FROM user_permissions"
            ).fetchone()["total"]
            self.assertEqual(total, 0)
        app.config["DATABASE"] = self.database

    def test_explicit_bootstrap_is_audited_and_refuses_automatic_reassignment(self):
        with app.app_context():
            db = get_db()
            db.execute("DELETE FROM user_permissions")
            action = assign_initial_or_recovery_permission(
                db,
                permission=PAYMENT_PROVIDER_ACCOUNTS_ADMIN,
                target_user_id=self.other_manager_id,
                deployment_reference="CHANGE-1234",
            )
            self.assertEqual(action, "bootstrap")
            audit = db.execute(
                "SELECT * FROM user_permission_audit ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(audit["target_user_id"], self.other_manager_id)
            self.assertEqual(audit["deployment_reference"], "CHANGE-1234")
            with self.assertRaises(PermissionError):
                assign_initial_or_recovery_permission(
                    db,
                    permission=PAYMENT_PROVIDER_ACCOUNTS_ADMIN,
                    target_user_id=self.manager_id,
                    deployment_reference="CHANGE-1235",
                )

    def test_recovery_requires_no_active_holder_and_preserves_other_users(self):
        with app.app_context():
            db = get_db()
            db.execute("UPDATE users SET active=0 WHERE id=?", (self.manager_id,))
            action = assign_initial_or_recovery_permission(
                db,
                permission=PAYMENT_PROVIDER_ACCOUNTS_ADMIN,
                target_user_id=self.other_manager_id,
                deployment_reference="INCIDENT-99",
            )
            self.assertEqual(action, "recovery")
            holder = db.execute(
                "SELECT user_id FROM user_permissions WHERE permission=?",
                (PAYMENT_PROVIDER_ACCOUNTS_ADMIN,),
            ).fetchone()
            self.assertEqual(holder["user_id"], self.other_manager_id)
            audit = db.execute(
                "SELECT action,previous_user_id FROM user_permission_audit ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertEqual((audit["action"], audit["previous_user_id"]), ("recovery", self.manager_id))


    def create_validated_test_account(self):
        with patch(
            "src.routes.payment_provider_accounts.get_current_user"
        ) as identity:
            identity.return_value = {
                "id": 987654,
                "email": "director@example.com",
            }
            response = self.client.post(
                "/administracao/mercado-pago/validar",
                data=self.valid_form(self.csrf()),
            )
            self.assertEqual(response.status_code, 303)

        account = self.query_one(
            "SELECT id,status FROM payment_provider_accounts "
            "ORDER BY id DESC LIMIT 1"
        )
        self.assertEqual(account["status"], "validated")
        return account["id"]

    def test_admin_can_disable_account(self):
        account_id = self.create_validated_test_account()
        response = self.client.post(
            f"/administracao/mercado-pago/{account_id}/excluir",
            data={
                "csrf_token": self.csrf(),
                "current_password": "senha-segura",
            },
        )
        self.assertEqual(response.status_code, 303)
        account = self.query_one(
            "SELECT status FROM payment_provider_accounts WHERE id=?",
            (account_id,),
        )
        self.assertEqual(account["status"], "disabled")

    def test_disable_requires_correct_password(self):
        account_id = self.create_validated_test_account()
        response = self.client.post(
            f"/administracao/mercado-pago/{account_id}/excluir",
            data={
                "csrf_token": self.csrf(),
                "current_password": "wrong",
            },
        )
        self.assertEqual(response.status_code, 303)
        account = self.query_one(
            "SELECT status FROM payment_provider_accounts WHERE id=?",
            (account_id,),
        )
        self.assertEqual(account["status"], "validated")

    def test_disable_requires_csrf(self):
        account_id = self.create_validated_test_account()
        self.client.post(
            f"/administracao/mercado-pago/{account_id}/excluir",
            data={"current_password": "senha-segura"},
        )
        account = self.query_one(
            "SELECT status FROM payment_provider_accounts WHERE id=?",
            (account_id,),
        )
        self.assertEqual(account["status"], "validated")

    def test_disable_requires_specific_permission(self):
        account_id = self.create_validated_test_account()
        self.login(self.other_manager_id)
        with self.client.session_transaction() as session:
            session["csrf_token"] = "test-csrf-token"

        from flask_wtf.csrf import generate_csrf

        with app.test_request_context():
            from flask import session
            session["csrf_token"] = "test-csrf-token"
            token = generate_csrf()

        response = self.client.post(
            f"/administracao/mercado-pago/{account_id}/excluir",
            data={
                "csrf_token": token,
                "current_password": "outra-senha",
            },
            headers={"Accept": "application/json"},
        )
        self.assertEqual(response.status_code, 403)
        account = self.query_one(
            "SELECT status FROM payment_provider_accounts WHERE id=?",
            (account_id,),
        )
        self.assertEqual(account["status"], "validated")

    def test_disabled_account_is_hidden_by_default(self):
        account_id = self.create_validated_test_account()
        self.client.post(
            f"/administracao/mercado-pago/{account_id}/excluir",
            data={
                "csrf_token": self.csrf(),
                "current_password": "senha-segura",
            },
        )
        normal = self.client.get(
            "/administracao/mercado-pago"
        ).get_data(as_text=True)
        excluded = self.client.get(
            "/administracao/mercado-pago?excluidas=1"
        ).get_data(as_text=True)

        self.assertNotIn("Diretoria futura", normal)
        self.assertIn("Diretoria futura", excluded)

    def test_duplicate_registration_leaves_no_pending_account(self):
        self.create_validated_test_account()

        with patch(
            "src.routes.payment_provider_accounts.get_current_user"
        ) as identity:
            identity.return_value = {
                "id": 987654,
                "email": "director@example.com",
            }
            data = self.valid_form(self.csrf())
            data["display_name"] = "Cadastro duplicado"
            response = self.client.post(
                "/administracao/mercado-pago/validar",
                data=data,
            )
            self.assertEqual(response.status_code, 303)

        count = self.query_one(
            "SELECT COUNT(*) AS total FROM payment_provider_accounts"
        )["total"]
        self.assertEqual(count, 1)


    def test_duplicate_registration_is_audited(self):
        self.login(self.manager_id)
        self.create_validated_test_account()

        with patch(
            "src.routes.payment_provider_accounts.get_current_user",
            return_value={
                "id": 987654,
                "email": "director@example.com",
            },
        ):
            response = self.client.post(
                "/administracao/mercado-pago/validar",
                data=self.valid_form(self.csrf()),
            )

        self.assertEqual(response.status_code, 303)

        audit = self.query_one(
            """SELECT success FROM payment_provider_audit
               WHERE action='change_attempt'
                 AND CAST(details_json AS TEXT)
                     LIKE '%"registration_rejected"%'
               ORDER BY id DESC LIMIT 1"""
        )

        self.assertIsNotNone(audit)
        self.assertFalse(audit["success"])

    def test_nonexistent_account_exclusion_is_audited(self):
        self.login(self.manager_id)

        response = self.client.post(
            "/administracao/mercado-pago/999999/excluir",
            data={
                "csrf_token": self.csrf(),
                "current_password": "senha-segura",
            },
        )

        self.assertEqual(response.status_code, 303)

        audit = self.query_one(
            """SELECT success,account_id
               FROM payment_provider_audit
               WHERE action='change_attempt'
                 AND CAST(details_json AS TEXT)
                     LIKE '%"disable_account"%'
               ORDER BY id DESC LIMIT 1"""
        )

        self.assertIsNotNone(audit)
        self.assertFalse(audit["success"])
        self.assertIsNone(audit["account_id"])

    def test_rejected_registrations_are_rate_limited(self):
        self.login(self.manager_id)
        self.create_validated_test_account()

        with patch(
            "src.routes.payment_provider_accounts.get_current_user",
            return_value={
                "id": 987654,
                "email": "director@example.com",
            },
        ) as provider:
            responses = []

            for _ in range(6):
                response = self.client.post(
                    "/administracao/mercado-pago/validar",
                    data=self.valid_form(self.csrf()),
                )

                responses.append(response.status_code)

                if response.status_code == 429:
                    break

        self.assertIn(429, responses)
        self.assertLess(provider.call_count, len(responses))


    def webhook_form(self, **overrides):
        data = {
            "csrf_token": self.csrf(),
            "operation": "start",
            "current_password": "senha-segura",
            "payer_email": "payer@example.com",
        }
        data.update(overrides)
        return data

    def webhook_post(self, account_id, data):
        return self.client.post(
            f"/administracao/mercado-pago/{account_id}/verificar-webhook",
            data=data,
        )

    def webhook_session(self, account_id):
        return self.query_one(
            """SELECT *
               FROM payment_provider_webhook_verifications
               WHERE account_id=?
               ORDER BY id DESC LIMIT 1""",
            (account_id,),
        )

    def webhook_order_response(
        self, token, reference, amount, key, email
    ):
        self.assertEqual(amount, 100)
        self.assertEqual(reference, key)

        return {
            "id": "ORD-ADMIN-TEST",
            "external_reference": reference,
            "type": "online",
            "currency_id": "BRL",
            "total_amount": "1.00",
            "status": "action_required",
            "transactions": {
                "payments": [{
                    "id": "PAY-ADMIN-TEST",
                    "amount": "1.00",
                    "payment_method": {
                        "id": "pix",
                        "type": "bank_transfer",
                    },
                }],
            },
        }

    def start_webhook_test(self, account_id, **overrides):
        with patch(
            "src.services.payment_provider_webhook_verification.get_current_user",
            return_value={"id": 987654},
        ), patch(
            "src.services.mercadopago.create_pix_order",
            side_effect=self.webhook_order_response,
        ) as provider:

            response = self.webhook_post(
                account_id,
                self.webhook_form(**overrides),
            )

            return response, provider.call_count

    def test_webhook_admin_start(self):
        account_id = self.create_validated_test_account()

        response, calls = self.start_webhook_test(account_id)

        self.assertEqual(response.status_code, 303)
        self.assertEqual(calls, 1)

        session = self.webhook_session(account_id)

        self.assertIsNotNone(session)
        self.assertEqual(session["status"], "pending")
        self.assertEqual(
            session["provider_order_id"],
            "ORD-ADMIN-TEST",
        )

        account = self.query_one(
            "SELECT * FROM payment_provider_accounts WHERE id=?",
            (account_id,),
        )

        self.assertEqual(account["status"], "validated")
        self.assertIsNone(account["webhook_verified_at"])
        self.assertIsNone(account["operational_tested_at"])

    def test_webhook_admin_wrong_password(self):
        account_id = self.create_validated_test_account()

        response, calls = self.start_webhook_test(
            account_id,
            current_password="wrong",
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(calls, 0)
        self.assertIsNone(self.webhook_session(account_id))

        audit = self.query_one(
            """SELECT success,details_json
               FROM payment_provider_audit
               ORDER BY id DESC LIMIT 1"""
        )

        self.assertFalse(audit["success"])
        self.assertIn(
            "webhook_admin_start",
            audit["details_json"],
        )
        self.assertNotIn("wrong", audit["details_json"])

    def test_webhook_admin_requires_csrf(self):
        account_id = self.create_validated_test_account()

        data = self.webhook_form()
        data.pop("csrf_token")

        with patch(
            "src.services.mercadopago.create_pix_order"
        ) as provider:
            self.webhook_post(account_id, data)
            provider.assert_not_called()

        self.assertIsNone(self.webhook_session(account_id))

    def test_webhook_admin_requires_permission(self):
        account_id = self.create_validated_test_account()

        self.login(self.other_manager_id)

        with self.client.session_transaction() as session:
            session["csrf_token"] = "test-csrf-token"

        from flask_wtf.csrf import generate_csrf

        with app.test_request_context():
            from flask import session
            session["csrf_token"] = "test-csrf-token"
            token = generate_csrf()

        with patch(
            "src.services.mercadopago.create_pix_order"
        ) as provider:
            response = self.client.post(
                f"/administracao/mercado-pago/{account_id}/verificar-webhook",
                data={
                    "csrf_token": token,
                    "operation": "start",
                    "current_password": "outra-senha",
                    "payer_email": "payer@example.com",
                },
                headers={"Accept": "application/json"},
            )

            self.assertEqual(response.status_code, 403)
            provider.assert_not_called()

        self.assertIsNone(self.webhook_session(account_id))

    def test_webhook_admin_rate_limit(self):
        account_id = self.create_validated_test_account()

        with patch(
            "src.services.mercadopago.create_pix_order"
        ) as provider:

            for _ in range(5):
                response = self.webhook_post(
                    account_id,
                    self.webhook_form(
                        current_password="wrong",
                    ),
                )
                self.assertEqual(response.status_code, 303)

            response = self.webhook_post(
                account_id,
                self.webhook_form(),
            )

            self.assertEqual(response.status_code, 429)
            provider.assert_not_called()

        self.assertIsNone(self.webhook_session(account_id))

    def test_webhook_admin_rejects_verified_account(self):
        account_id = self.create_validated_test_account()

        with app.app_context():
            db = get_db()
            db.execute(
                """UPDATE payment_provider_accounts
                   SET webhook_verified_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (account_id,),
            )
            db.commit()

        response, calls = self.start_webhook_test(account_id)

        self.assertEqual(response.status_code, 303)
        self.assertEqual(calls, 0)
        self.assertIsNone(self.webhook_session(account_id))

    def test_webhook_admin_prevents_duplicate_order(self):
        account_id = self.create_validated_test_account()

        first, first_calls = self.start_webhook_test(account_id)
        second, second_calls = self.start_webhook_test(account_id)

        self.assertEqual(first.status_code, 303)
        self.assertEqual(second.status_code, 303)
        self.assertEqual(first_calls, 1)
        self.assertEqual(second_calls, 0)

        count = self.query_one(
            """SELECT COUNT(*) AS total
               FROM payment_provider_webhook_verifications
               WHERE account_id=?""",
            (account_id,),
        )

        self.assertEqual(count["total"], 1)

    def test_webhook_admin_timeout_preserves_session(self):
        from src.services.mercadopago import MercadoPagoConnectionError

        account_id = self.create_validated_test_account()

        with patch(
            "src.services.payment_provider_webhook_verification.get_current_user",
            return_value={"id": 987654},
        ), patch(
            "src.services.mercadopago.create_pix_order",
            side_effect=MercadoPagoConnectionError("timeout"),
        ) as provider:

            response = self.webhook_post(
                account_id,
                self.webhook_form(),
            )

            self.assertEqual(response.status_code, 303)
            provider.assert_called_once()

        session = self.webhook_session(account_id)

        self.assertIsNotNone(session)
        self.assertEqual(session["status"], "pending")
        self.assertIsNone(session["provider_order_id"])
        self.assertEqual(
            session["payer_email"],
            "payer@example.com",
        )

    def test_webhook_admin_recovers_original_order(self):
        self.test_webhook_admin_timeout_preserves_session()

        account = self.query_one(
            """SELECT id FROM payment_provider_accounts
               ORDER BY id DESC LIMIT 1"""
        )

        account_id = account["id"]
        session = self.webhook_session(account_id)

        order = self.webhook_order_response(
            "test-token",
            session["external_reference"],
            100,
            session["external_reference"],
            "payer@example.com",
        )

        with patch(
            "src.services.payment_provider_webhook_verification.get_current_user",
            return_value={"id": 987654},
        ), patch(
            "src.services.payment_provider_webhook_verification.get_order",
            return_value=order,
        ), patch(
            "src.services.mercadopago.create_pix_order"
        ) as provider:

            response = self.webhook_post(
                account_id,
                self.webhook_form(
                    operation="recover",
                    session_id=session["id"],
                    provider_order_id=order["id"],
                ),
            )

            self.assertEqual(response.status_code, 303)
            provider.assert_not_called()

        recovered = self.webhook_session(account_id)

        self.assertEqual(
            recovered["provider_order_id"],
            order["id"],
        )
        self.assertEqual(recovered["status"], "pending")

    def test_webhook_admin_rejects_unrelated_session(self):
        account_id = self.create_validated_test_account()

        with patch(
            "src.services.payment_provider_webhook_verification.get_order"
        ) as provider:

            response = self.webhook_post(
                account_id,
                self.webhook_form(
                    operation="recover",
                    session_id=999999,
                    provider_order_id="ORD-UNKNOWN",
                ),
            )

            self.assertEqual(response.status_code, 303)
            provider.assert_not_called()

        self.assertIsNone(self.webhook_session(account_id))

    def test_webhook_admin_activation_remains_blocked(self):
        account_id = self.create_validated_test_account()

        response, calls = self.start_webhook_test(account_id)

        self.assertEqual(response.status_code, 303)
        self.assertEqual(calls, 1)

        activation = self.client.post(
            f"/administracao/mercado-pago/{account_id}/ativar",
            data={"csrf_token": self.csrf()},
        )

        self.assertEqual(activation.status_code, 409)

        account = self.query_one(
            "SELECT status FROM payment_provider_accounts WHERE id=?",
            (account_id,),
        )

        self.assertEqual(account["status"], "validated")

    def test_webhook_admin_feature_disabled(self):
        account_id = self.create_validated_test_account()
        data = self.webhook_form()

        app.config[
            "MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED"
        ] = False

        with patch(
            "src.services.mercadopago.create_pix_order"
        ) as provider:

            response = self.webhook_post(account_id, data)

            self.assertEqual(response.status_code, 404)
            provider.assert_not_called()

        self.assertIsNone(self.webhook_session(account_id))


if __name__ == "__main__":
    unittest.main()
