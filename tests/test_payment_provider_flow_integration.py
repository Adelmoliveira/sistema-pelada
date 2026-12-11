import os
import tempfile
import unittest
import time
import hashlib
import hmac
from pathlib import Path
from unittest.mock import patch


os.environ["DATABASE_URL"] = ""
os.environ["SUPABASE_DB_URL"] = ""

from app import app
from src.db import get_db, initialize_sqlite_database
from src.routes.sales import pix_access_token
from src.services.mercadopago import MercadoPagoConnectionError
from src.services.payment_provider_accounts import PaymentProviderAccountService
from src.services.payment_provider_crypto import generate_key


class PaymentProviderFinancialFlowTests(unittest.TestCase):

    def test_early_admin_webhook_never_reconciles_financial_charge(self):
        self.enable_management()

        account_id = self.ready_account(
            "Webhook administrativo antecipado",
            "early-admin-token",
        )

        order = {
            "id": "ORDER-EARLY-ADMIN",
            "external_reference": "gpcta-verify-early-test",
            "type": "online",
            "status": "processed",
            "status_detail": "accredited",
            "total_paid_amount": "1.00",
            "currency_id": "BRL",
        }

        with patch(
            "src.routes.sales.get_order",
            return_value=order,
        ) as provider, patch(
            "src.routes.sales.resolve_authenticated_charge"
        ) as reconcile:

            response = self.client.post(
                "/webhooks/mercadopago?data.id=ORDER-EARLY-ADMIN&type=order",
                headers=self.webhook_headers(
                    "ORDER-EARLY-ADMIN",
                    "webhook-Webhook administrativo antecipado",
                ),
                json={
                    "type": "order",
                    "user_id": f"provider-{account_id}",
                    "data": {
                        "id": "ORDER-EARLY-ADMIN",
                        "type": "online",
                    },
                },
            )

            self.assertEqual(response.status_code, 503)

            provider.assert_called_once_with(
                "early-admin-token",
                "ORDER-EARLY-ADMIN",
            )

            reconcile.assert_not_called()

    def test_admin_webhook_retry_after_order_binding(self):
        self.enable_management()

        account_id = self.ready_account(
            "Webhook administrativo retry",
            "retry-admin-token",
        )

        order_id = "ORDER-ADMIN-RETRY"

        with patch(
            "src.routes.sales.PaymentProviderWebhookVerificationService.from_config"
        ) as factory, patch(
            "src.routes.sales.get_order",
            return_value={
                "id": order_id,
                "external_reference": "gpcta-verify-retry-test",
            },
        ), patch(
            "src.routes.sales.resolve_authenticated_charge"
        ) as reconcile:

            service = factory.return_value

            service.is_administrative_order.side_effect = [
                False,
                True,
            ]

            request_data = {
                "path": (
                    "/webhooks/mercadopago"
                    "?data.id=ORDER-ADMIN-RETRY&type=order"
                ),
                "headers": self.webhook_headers(
                    order_id,
                    "webhook-Webhook administrativo retry",
                ),
                "json": {
                    "type": "order",
                    "user_id": f"provider-{account_id}",
                    "data": {
                        "id": order_id,
                        "type": "online",
                    },
                },
            }

            first = self.client.post(**request_data)

            self.assertEqual(first.status_code, 503)

            service.confirm_notification.assert_not_called()

            second = self.client.post(**request_data)

            self.assertEqual(second.status_code, 200)

            service.confirm_notification.assert_called_once()

            reconcile.assert_not_called()

    def test_admin_webhook_valid_notification(self):
        with patch(
            "src.routes.sales.connect_db"
        ) as connect, patch(
            "src.routes.sales.PaymentProviderWebhookVerificationService.from_config"
        ) as factory:

            app.config[
                "MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED"
            ] = True

            service = factory.return_value
            service.is_administrative_order.return_value = True

            response = self.client.post(
                "/webhooks/mercadopago?data.id=ORD-ADMIN",
                json={
                    "data": {
                        "id": "ORD-ADMIN",
                        "type": "online",
                    }
                },
                headers={
                    "X-Signature": "test-signature",
                    "X-Request-Id": "test-request",
                },
            )

            self.assertEqual(response.status_code, 200)

            service.confirm_notification.assert_called_once()

            arguments = (
                service.confirm_notification.call_args.kwargs
            )

            self.assertEqual(
                arguments["order_id"],
                "ORD-ADMIN",
            )

            self.assertEqual(
                arguments["x_request_id"],
                "test-request",
            )

            connect.return_value.close.assert_called_once()

    def test_admin_webhook_invalid_signature(self):
        from src.services.payment_provider_webhook_verification import (
            WebhookVerificationSignatureError,
        )

        app.config[
            "MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED"
        ] = True

        with patch(
            "src.routes.sales.connect_db"
        ), patch(
            "src.routes.sales.PaymentProviderWebhookVerificationService.from_config"
        ) as factory:

            service = factory.return_value
            service.is_administrative_order.return_value = True

            service.confirm_notification.side_effect = (
                WebhookVerificationSignatureError(
                    "Invalid signature"
                )
            )

            response = self.client.post(
                "/webhooks/mercadopago?data.id=ORD-ADMIN",
                json={
                    "data": {
                        "id": "ORD-ADMIN",
                        "type": "online",
                    }
                },
            )

            self.assertEqual(response.status_code, 401)

    def test_admin_webhook_missing_query_identifier(self):
        app.config[
            "MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED"
        ] = True

        with patch(
            "src.routes.sales.connect_db"
        ), patch(
            "src.routes.sales.PaymentProviderWebhookVerificationService.from_config"
        ) as factory:

            service = factory.return_value
            service.is_administrative_order.return_value = True

            response = self.client.post(
                "/webhooks/mercadopago",
                json={
                    "data": {
                        "id": "ORD-ADMIN",
                        "type": "online",
                    }
                },
            )

            self.assertEqual(response.status_code, 401)

            service.confirm_notification.assert_not_called()

    def test_admin_webhook_duplicate_query_identifier(self):
        app.config[
            "MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED"
        ] = True

        with patch(
            "src.routes.sales.connect_db"
        ), patch(
            "src.routes.sales.PaymentProviderWebhookVerificationService.from_config"
        ) as factory:

            service = factory.return_value
            service.is_administrative_order.return_value = True

            response = self.client.post(
                "/webhooks/mercadopago?data.id=ORD-ADMIN&data.id=OTHER",
                json={
                    "data": {
                        "id": "ORD-ADMIN",
                        "type": "online",
                    }
                },
            )

            self.assertEqual(response.status_code, 401)

            service.confirm_notification.assert_not_called()

    def test_admin_webhook_state_conflict(self):
        from src.services.payment_provider_accounts import (
            PaymentProviderAccountStateError,
        )

        app.config[
            "MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED"
        ] = True

        with patch(
            "src.routes.sales.connect_db"
        ), patch(
            "src.routes.sales.PaymentProviderWebhookVerificationService.from_config"
        ) as factory:

            service = factory.return_value
            service.is_administrative_order.return_value = True

            service.confirm_notification.side_effect = (
                PaymentProviderAccountStateError(
                    "State conflict"
                )
            )

            response = self.client.post(
                "/webhooks/mercadopago?data.id=ORD-ADMIN",
                json={
                    "data": {
                        "id": "ORD-ADMIN",
                        "type": "online",
                    }
                },
            )

            self.assertEqual(response.status_code, 409)

    def test_admin_webhook_temporary_api_failure(self):
        app.config[
            "MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED"
        ] = True

        with patch(
            "src.routes.sales.connect_db"
        ), patch(
            "src.routes.sales.PaymentProviderWebhookVerificationService.from_config"
        ) as factory:

            service = factory.return_value
            service.is_administrative_order.return_value = True

            service.confirm_notification.side_effect = (
                MercadoPagoConnectionError(
                    "Temporary failure"
                )
            )

            response = self.client.post(
                "/webhooks/mercadopago?data.id=ORD-ADMIN",
                json={
                    "data": {
                        "id": "ORD-ADMIN",
                        "type": "online",
                    }
                },
            )

            self.assertEqual(response.status_code, 503)

    def test_admin_webhook_disabled_feature(self):
        from src.routes.sales import (
            _handle_administrative_webhook,
        )

        app.config[
            "MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED"
        ] = False

        with app.test_request_context():
            with patch(
                "src.routes.sales.connect_db"
            ) as connect:

                result = _handle_administrative_webhook(
                    "ORD-LEGACY"
                )

                self.assertIsNone(result)
                connect.assert_not_called()

    def test_admin_webhook_unknown_order_preserves_routing(self):
        from src.routes.sales import (
            _handle_administrative_webhook,
        )

        app.config[
            "MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED"
        ] = True

        with app.test_request_context():
            with patch(
                "src.routes.sales.connect_db"
            ) as connect, patch(
                "src.routes.sales.PaymentProviderWebhookVerificationService.from_config"
            ) as factory:

                service = factory.return_value
                service.is_administrative_order.return_value = False

                result = _handle_administrative_webhook(
                    "ORD-FINANCIAL"
                )

                self.assertIsNone(result)

                service.confirm_notification.assert_not_called()

                connect.return_value.close.assert_called_once()


    def test_sales_pwa_keeps_idempotency_key_only_in_page_memory(self):
        source = Path("templates/sale.html").read_text(encoding="utf-8")
        self.assertIn("let pixIdempotencyKey=null", source)
        self.assertIn("'Idempotency-Key':pixIdempotencyKey", source)
        self.assertIn("pixIdempotencyKey=null;if(data.paid)", source)
        self.assertNotIn("localStorage.setItem('pixIdempotencyKey'", source)
        self.assertNotIn("sessionStorage.setItem('pixIdempotencyKey'", source)

    def setUp(self):
        original_config = dict(app.config)
        self.addCleanup(lambda: (app.config.clear(), app.config.update(original_config)))
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        app.config.update(
            TESTING=True,
            DATABASE=str(Path(self.tempdir.name) / "stage4.db"),
            DATABASE_URL=None,
            WTF_CSRF_ENABLED=False,
            SECRET_KEY="stage4-test-only",
            EXTERNAL_PAYMENTS_ENABLED=True,
            MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED=False,
            MERCADOPAGO_ACCESS_TOKEN="legacy-access-token",
            MERCADOPAGO_WEBHOOK_SECRET="legacy-webhook-secret",
            PAYMENT_CREDENTIALS_ENCRYPTION_KEY=None,
            GMAIL_SMTP_USER="financeiro@example.com",
        )
        initialize_sqlite_database(app.config["DATABASE"])
        with app.app_context():
            db = get_db()
            db.conn.executescript(
                """CREATE TABLE sports_sale_item_details (
                       sale_item_id INTEGER PRIMARY KEY, variant_id INTEGER NOT NULL,
                       order_mode TEXT NOT NULL, fulfillment_status TEXT NOT NULL
                   );
                   CREATE TABLE sports_product_variants (
                       id INTEGER PRIMARY KEY, stock INTEGER NOT NULL DEFAULT 0,
                       updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                   );
                   CREATE TABLE sports_stock_reservations (
                       id INTEGER PRIMARY KEY, sale_item_id INTEGER NOT NULL UNIQUE,
                       variant_id INTEGER NOT NULL, quantity INTEGER NOT NULL,
                       status TEXT NOT NULL DEFAULT 'reserved',
                       updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                   );"""
            )
            self.user_id = db.execute(
                "INSERT INTO users(username,name,password_hash,role) VALUES('stage4','Stage 4','x','manager')"
            ).lastrowid
            self.player_id = db.execute(
                "INSERT INTO players(name,email) VALUES('Pagador','payer@example.com')"
            ).lastrowid
            self.product_id = db.execute(
                """INSERT INTO products(name,category,price_cents,cost_cents,stock)
                   VALUES('Água','Bebida',300,100,5)"""
            ).lastrowid
            db.commit()
            self.pix_token = pix_access_token(
                db.execute("SELECT * FROM users WHERE id=?", (self.user_id,)).fetchone()
            )
        self.client = app.test_client()

    def sale_headers(self, key):
        return {
            "Accept": "application/json",
            "X-Pix-Token": self.pix_token,
            "Idempotency-Key": key,
        }

    def sale_body(self):
        return {
            "player_id": self.player_id,
            "items": [{"product_id": self.product_id, "quantity": 1}],
        }

    def login_client(self):
        with app.app_context():
            db = get_db()
            db.execute(
                "UPDATE users SET role='client',player_id=? WHERE id=?",
                (self.player_id, self.user_id),
            )
            db.commit()
        with self.client.session_transaction() as session:
            session["user_id"] = self.user_id

    def login_manager(self):
        with app.app_context():
            db = get_db()
            db.execute(
                "UPDATE users SET role='manager',player_id=NULL WHERE id=?", (self.user_id,)
            )
            db.commit()
        with self.client.session_transaction() as session:
            session["user_id"] = self.user_id

    def sports_backorder(self):
        with app.app_context():
            db = get_db()
            sale_id = db.execute(
                """INSERT INTO sales(player_id,payment_method,total_cents,paid,payment_status)
                   VALUES(?,'Dinheiro',300,0,'pending_cash')""",
                (self.player_id,),
            ).lastrowid
            item_id = db.execute(
                """INSERT INTO sale_items(sale_id,product_id,quantity,unit_price_cents,unit_cost_cents)
                   VALUES(?,?,?,?,?)""",
                (sale_id, self.product_id, 1, 300, 100),
            ).lastrowid
            db.execute(
                """INSERT INTO sports_sale_item_details
                   (sale_item_id,variant_id,order_mode,fulfillment_status)
                   VALUES(?,1,'backorder','available')""",
                (item_id,),
            )
            db.commit()
        return sale_id, item_id

    @staticmethod
    def order(order_id, reference=None):
        value = {
            "id": order_id,
            "transactions": {
                "payments": [{
                    "id": f"PAY-{order_id}",
                    "payment_method": {"qr_code": f"000201-{order_id}"},
                }]
            },
        }
        if reference is not None:
            value["external_reference"] = reference
        return value

    def ready_account(self, name, token):
        with app.app_context():
            service = PaymentProviderAccountService.from_config(get_db(), app.config)
            account_id = service.create_account(
                display_name=name,
                access_token=token,
                webhook_secret=f"webhook-{name}",
                actor_user_id=self.user_id,
            )
            service.record_identity_validation(
                account_id,
                actor_user_id=self.user_id,
                success=True,
                provider_user_id=f"provider-{account_id}",
            )
            service.record_webhook_verification(
                account_id, actor_user_id=self.user_id, success=True
            )
            service.record_operational_test(
                account_id, actor_user_id=self.user_id, success=True
            )
            service.activate_account(account_id, actor_user_id=self.user_id)
            return account_id

    def enable_management(self):
        app.config.update(
            MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED=True,
            PAYMENT_CREDENTIALS_ENCRYPTION_KEY=generate_key(),
        )

    def webhook_headers(self, data_id, secret, request_id="stage6-webhook"):
        timestamp = "1742505638683"
        manifest = f"id:{data_id.lower()};request-id:{request_id};ts:{timestamp};"
        digest = hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()
        return {
            "X-Request-Id": request_id,
            "X-Signature": f"ts={timestamp},v1={digest}",
        }

    def test_legacy_sale_and_topup_keep_null_account_association(self):
        with patch("src.routes.sales.create_pix_order", return_value=self.order("SALE-LEGACY")) as sale_create:
            sale = self.client.post(
                "/pix/mercadopago/orders",
                headers=self.sale_headers("legacy-sale"),
                json=self.sale_body(),
            )
        self.assertEqual(sale.status_code, 201, sale.get_json())
        self.assertEqual(sale_create.call_args.args[0], "legacy-access-token")

        self.login_client()
        with patch("src.routes.credits.create_pix_order", return_value=self.order("TOPUP-LEGACY")) as topup_create:
            topup = self.client.post(
                "/creditos/comprar",
                headers={"Idempotency-Key": "legacy-topup"},
                json={"amount_cents": 5000},
            )
        self.assertEqual(topup.status_code, 201, topup.get_json())
        self.assertEqual(topup_create.call_args.args[0], "legacy-access-token")
        with app.app_context():
            db = get_db()
            self.assertIsNone(db.execute("SELECT provider_account_id FROM sales").fetchone()[0])
            self.assertIsNone(db.execute("SELECT provider_account_id FROM bar_credit_topups").fetchone()[0])
            self.assertEqual(db.execute("SELECT stock FROM products WHERE id=?", (self.product_id,)).fetchone()[0], 4)

    def test_managed_account_is_persisted_for_sale_and_topup(self):
        self.enable_management()
        account_id = self.ready_account("Diretoria", "managed-access-token")
        with patch("src.routes.sales.create_pix_order", return_value=self.order("SALE-MANAGED")) as sale_create:
            sale = self.client.post(
                "/pix/mercadopago/orders",
                headers=self.sale_headers("managed-sale"),
                json=self.sale_body(),
            )
        self.login_client()
        with patch("src.routes.credits.create_pix_order", return_value=self.order("TOPUP-MANAGED")) as topup_create:
            topup = self.client.post(
                "/creditos/comprar",
                headers={"Idempotency-Key": "managed-topup"},
                json={"amount_cents": 5000},
            )
        self.assertEqual((sale.status_code, topup.status_code), (201, 201))
        self.assertEqual(sale_create.call_args.args[0], "managed-access-token")
        self.assertEqual(topup_create.call_args.args[0], "managed-access-token")
        with app.app_context():
            db = get_db()
            self.assertEqual(db.execute("SELECT provider_account_id FROM sales").fetchone()[0], account_id)
            self.assertEqual(db.execute("SELECT provider_account_id FROM bar_credit_topups").fetchone()[0], account_id)


    def prepare_membership_player(self, db):
        db.execute(
            """UPDATE players
               SET active=1,
                   membership_type='regular',
                   football_join_date='2025-01-01'
               WHERE id=?""",
            (self.player_id,),
        )

        if not db.execute(
            "SELECT 1 FROM finance_accounts WHERE id=1"
        ).fetchone():
            db.execute(
                "INSERT INTO finance_accounts(id) VALUES(1)"
            )

        db.commit()

    def test_membership_pix_binds_active_account_before_api(self):
        from datetime import date
        from src.services.membership_payments import (
            create_membership_pix_charge,
        )

        self.enable_management()
        account_id = self.ready_account(
            "Mensalidades", "managed-membership-token"
        )

        app.config["MEMBERSHIP_PIX_ENABLED"] = True

        with app.app_context():
            db = get_db()
            self.prepare_membership_player(db)

            def fake_order(token, reference, amount, key, email):
                self.assertEqual(token, "managed-membership-token")
                self.assertEqual(amount, 1500)
                self.assertFalse(db.conn.in_transaction)

                charge = db.execute(
                    """SELECT provider_account_id
                       FROM membership_pix_charges
                       WHERE external_reference=?""",
                    (reference,),
                ).fetchone()

                self.assertEqual(charge[0], account_id)

                return {
                    "id": "MEMBERSHIP-ORDER",
                    "external_reference": reference,
                    "total_amount": "15.00",
                    "status": "action_required",
                    "transactions": {
                        "payments": [{
                            "id": "MEMBERSHIP-PAYMENT",
                            "amount": "15.00",
                            "payment_method": {
                                "id": "pix",
                                "qr_code": "PIX_SIMULADO"
                            }
                        }]
                    }
                }

            with patch(
                "src.services.mercadopago.create_pix_order",
                side_effect=fake_order,
            ) as api:
                charge = create_membership_pix_charge(
                    db, app.config, self.player_id,
                    ["2026-01"], date(2026, 12, 11)
                )

            api.assert_called_once()

            self.assertEqual(charge["status"], "pending")
            self.assertEqual(
                charge["provider_account_id"], account_id
            )
            self.assertIsNotNone(charge["expires_at"])

            self.assertEqual(
                db.execute(
                    "SELECT COUNT(*) FROM membership_payments"
                ).fetchone()[0],
                0,
            )

    def test_membership_preserves_historical_account(self):
        from datetime import date
        from src.services.membership_payments import (
            reserve_membership_pix_charge,
        )

        self.enable_management()

        old_id = self.ready_account(
            "Diretoria anterior", "old-membership-token"
        )

        with app.app_context():
            db = get_db()
            self.prepare_membership_player(db)

            charge = reserve_membership_pix_charge(
                db, self.player_id,
                ["2026-01"], date(2026, 12, 11)
            )

            service = PaymentProviderAccountService.from_config(
                db, app.config
            )

            service.bind_new_charge(
                "membership_pix_charge", charge["id"]
            )

        new_id = self.ready_account(
            "Nova diretoria", "new-membership-token"
        )

        with app.app_context():
            db = get_db()

            service = PaymentProviderAccountService.from_config(
                db, app.config
            )

            original = service.bind_new_charge(
                "membership_pix_charge", charge["id"]
            )

            self.assertEqual(original.account_id, old_id)
            self.assertEqual(
                original.access_token, "old-membership-token"
            )

            new_charge = reserve_membership_pix_charge(
                db, self.player_id,
                ["2026-02"], date(2026, 12, 11)
            )

            current = service.bind_new_charge(
                "membership_pix_charge", new_charge["id"]
            )

            self.assertEqual(current.account_id, new_id)
            self.assertEqual(
                current.access_token, "new-membership-token"
            )

    def test_membership_pix_never_uses_legacy_account(self):
        from datetime import date
        from src.services.membership_payments import (
            create_membership_pix_charge,
        )
        from src.services.payment_provider_accounts import (
            PaymentProviderConfigurationError,
        )

        app.config["MEMBERSHIP_PIX_ENABLED"] = True

        with app.app_context():
            db = get_db()
            self.prepare_membership_player(db)

            with patch(
                "src.services.mercadopago.create_pix_order"
            ) as api:

                with self.assertRaises(
                    PaymentProviderConfigurationError
                ):
                    create_membership_pix_charge(
                        db, app.config, self.player_id,
                        ["2026-01"], date(2026, 12, 11)
                    )

                api.assert_not_called()

            charge = db.execute(
                "SELECT * FROM membership_pix_charges"
            ).fetchone()

            self.assertIsNone(charge["provider_account_id"])
            self.assertIsNone(charge["creation_attempted_at"])

    def test_existing_charges_use_historical_or_legacy_origin(self):
        self.enable_management()
        old_id = self.ready_account("Antiga", "old-access-token")
        with patch("src.routes.sales.create_pix_order", return_value=self.order("SALE-OLD")):
            sale_response = self.client.post(
                "/pix/mercadopago/orders",
                headers=self.sale_headers("old-sale"),
                json=self.sale_body(),
            )
        sale_id = sale_response.get_json()["sale_id"]
        new_id = self.ready_account("Nova", "new-access-token")
        self.assertNotEqual(old_id, new_id)
        provider_order = {
            "id": "SALE-OLD",
            "status": "action_required",
            "transactions": {"payments": []},
        }
        with patch("src.routes.sales.get_order", return_value=provider_order) as get_order:
            status = self.client.get(
                f"/pix/mercadopago/orders/{sale_id}/status",
                headers=self.sale_headers("unused"),
            )
        self.assertEqual(status.status_code, 200)
        self.assertEqual(get_order.call_args.args[0], "old-access-token")

        with app.app_context():
            db = get_db()
            legacy_id = db.execute(
                """INSERT INTO sales(player_id,payment_method,total_cents,paid,payment_status,
                                      mercadopago_order_id,provider_account_id)
                   VALUES(?,'Pix',300,0,'pending','SALE-LEGACY-HISTORY',NULL)""",
                (self.player_id,),
            ).lastrowid
            historical_topup_id = db.execute(
                """INSERT INTO bar_credit_topups
                   (player_id,amount_cents,payment_status,mercadopago_order_id,
                    external_reference,idempotency_key,provider_account_id)
                   VALUES(?,5000,'pending','TOPUP-OLD','credit-old','credit-old-key',?)""",
                (self.player_id, old_id),
            ).lastrowid
            legacy_topup_id = db.execute(
                """INSERT INTO bar_credit_topups
                   (player_id,amount_cents,payment_status,mercadopago_order_id,
                    external_reference,idempotency_key,provider_account_id)
                   VALUES(?,5000,'pending','TOPUP-LEGACY','credit-legacy','credit-legacy-key',NULL)""",
                (self.player_id,),
            ).lastrowid
            db.commit()
        with patch("src.routes.sales.get_order", return_value=provider_order) as legacy_get:
            legacy_status = self.client.get(
                f"/pix/mercadopago/orders/{legacy_id}/status",
                headers=self.sale_headers("unused-legacy"),
            )
        self.assertEqual(legacy_status.status_code, 200)
        self.assertEqual(legacy_get.call_args.args[0], "legacy-access-token")

        self.login_client()
        with patch("src.routes.credits.get_order", return_value=provider_order) as historical_get:
            historical_status = self.client.get(f"/creditos/status/{historical_topup_id}")
        self.assertEqual(historical_status.status_code, 200)
        self.assertEqual(historical_get.call_args.args[0], "old-access-token")
        with patch("src.routes.credits.get_order", return_value=provider_order) as legacy_topup_get:
            legacy_topup_status = self.client.get(f"/creditos/status/{legacy_topup_id}")
        self.assertEqual(legacy_topup_status.status_code, 200)
        self.assertEqual(legacy_topup_get.call_args.args[0], "legacy-access-token")

    def test_timeout_retry_reuses_sale_and_topup_without_duplicate_effects(self):
        key = "retry-same-sale"
        recovered_order = self.order("SALE-RECOVERED")
        with patch(
            "src.routes.sales.create_pix_order",
            side_effect=[MercadoPagoConnectionError("timeout"), recovered_order],
        ) as create_sale:
            first = self.client.post(
                "/pix/mercadopago/orders", headers=self.sale_headers(key), json=self.sale_body()
            )
            second = self.client.post(
                "/pix/mercadopago/orders", headers=self.sale_headers(key), json=self.sale_body()
            )
        self.assertEqual((first.status_code, second.status_code), (502, 200))
        self.assertEqual(create_sale.call_count, 2)
        self.assertEqual(create_sale.call_args_list[0].args[:4], create_sale.call_args_list[1].args[:4])
        with app.app_context():
            db = get_db()
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sales").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT stock FROM products WHERE id=?", (self.product_id,)).fetchone()[0], 4)

        self.login_client()
        topup_key = "retry-same-topup"
        with patch(
            "src.routes.credits.create_pix_order",
            side_effect=[MercadoPagoConnectionError("timeout"), self.order("TOPUP-RECOVERED")],
        ) as create_topup:
            first_topup = self.client.post(
                "/creditos/comprar",
                headers={"Idempotency-Key": topup_key},
                json={"amount_cents": 5000},
            )
            second_topup = self.client.post(
                "/creditos/comprar",
                headers={"Idempotency-Key": topup_key},
                json={"amount_cents": 5000},
            )
        self.assertEqual((first_topup.status_code, second_topup.status_code), (502, 200))
        self.assertEqual(create_topup.call_args_list[0].args[:4], create_topup.call_args_list[1].args[:4])
        with app.app_context():
            self.assertEqual(get_db().execute("SELECT COUNT(*) FROM bar_credit_topups").fetchone()[0], 1)

    def test_invalid_managed_credential_fails_closed_and_preserves_completed_sale(self):
        self.enable_management()
        account_id = self.ready_account("Corrompida", "managed-only-token")
        with app.app_context():
            db = get_db()
            completed_id = db.execute(
                """INSERT INTO sales(player_id,payment_method,total_cents,paid,payment_status,paid_at)
                   VALUES(?,'Pix',300,1,'approved',CURRENT_TIMESTAMP)""",
                (self.player_id,),
            ).lastrowid
            db.execute(
                "UPDATE payment_provider_credentials SET access_token_ciphertext=? WHERE account_id=?",
                (b"invalid-authenticated-ciphertext", account_id),
            )
            db.commit()
        with patch("src.routes.sales.create_pix_order") as create_order:
            failed = self.client.post(
                "/pix/mercadopago/orders",
                headers=self.sale_headers("invalid-managed"),
                json=self.sale_body(),
            )
        self.assertEqual(failed.status_code, 502)
        create_order.assert_not_called()
        self.login_client()
        with patch("src.routes.credits.create_pix_order") as create_topup:
            failed_topup = self.client.post(
                "/creditos/comprar",
                headers={"Idempotency-Key": "invalid-managed-topup"},
                json={"amount_cents": 5000},
            )
        self.assertEqual(failed_topup.status_code, 502)
        create_topup.assert_not_called()
        with app.app_context():
            db = get_db()
            completed = db.execute("SELECT paid,payment_status,provider_account_id FROM sales WHERE id=?", (completed_id,)).fetchone()
            self.assertEqual((completed["paid"], completed["payment_status"], completed["provider_account_id"]), (1, "approved", None))

    def test_sports_backorder_pix_binds_managed_account_before_provider_call(self):
        self.enable_management()
        account_id = self.ready_account("Encomendas", "backorder-managed-token")
        self.login_manager()
        sale_id, item_id = self.sports_backorder()

        def provider(token, reference, amount, key, email):
            self.assertEqual(token, "backorder-managed-token")
            with app.app_context():
                intent = get_db().execute(
                    """SELECT provider_account_id,payment_status,external_reference,idempotency_key
                       FROM sales WHERE id=?""",
                    (sale_id,),
                ).fetchone()
                self.assertEqual(intent["provider_account_id"], account_id)
                self.assertEqual(intent["payment_status"], "creating")
                self.assertEqual((intent["external_reference"], intent["idempotency_key"]), (reference, key))
            return self.order("BACKORDER-MANAGED", reference)

        with patch("src.routes.sales.create_pix_order", side_effect=provider) as create:
            response = self.client.post(
                f"/material-esportivo/vendas/{item_id}/pagamento",
                json={"payment_method": "Pix"},
            )
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(create.call_count, 1)
        with app.app_context():
            sale = get_db().execute("SELECT * FROM sales WHERE id=?", (sale_id,)).fetchone()
            self.assertEqual((sale["paid"], sale["payment_status"]), (0, "pending"))

    def test_sports_backorder_timeout_reuses_original_account_and_intent(self):
        self.enable_management()
        old_id = self.ready_account("Encomenda antiga", "backorder-old-token")
        self.login_manager()
        sale_id, item_id = self.sports_backorder()
        recovered = self.order("BACKORDER-RECOVERED")
        with patch(
            "src.routes.sales.create_pix_order",
            side_effect=[MercadoPagoConnectionError("timeout"), recovered],
        ) as create:
            first = self.client.post(
                f"/material-esportivo/vendas/{item_id}/pagamento",
                json={"payment_method": "Pix"},
            )
            new_id = self.ready_account("Encomenda nova", "backorder-new-token")
            second = self.client.post(
                f"/material-esportivo/vendas/{item_id}/pagamento",
                json={"payment_method": "Pix"},
            )
        self.assertNotEqual(old_id, new_id)
        self.assertEqual((first.status_code, second.status_code), (502, 200))
        self.assertEqual(create.call_count, 2)
        self.assertEqual(create.call_args_list[0].args[:4], create.call_args_list[1].args[:4])
        self.assertEqual(create.call_args_list[1].args[0], "backorder-old-token")
        with app.app_context():
            sale = get_db().execute("SELECT * FROM sales WHERE id=?", (sale_id,)).fetchone()
            self.assertEqual(sale["provider_account_id"], old_id)
            self.assertEqual((sale["paid"], sale["payment_status"]), (0, "pending"))

    def test_historical_account_webhook_uses_original_secret_and_token(self):
        self.enable_management()
        old_id = self.ready_account("Webhook antiga", "old-webhook-token")
        with patch("src.routes.sales.create_pix_order", return_value=self.order("ORDER-HISTORICAL")):
            created = self.client.post(
                "/pix/mercadopago/orders",
                headers=self.sale_headers("historical-webhook-sale"),
                json=self.sale_body(),
            )
        sale_id = created.get_json()["sale_id"]
        new_id = self.ready_account("Webhook nova", "new-webhook-token")
        self.assertNotEqual(old_id, new_id)
        confirmed = {
            "id": "ORDER-HISTORICAL",
            "status": "processed",
            "status_detail": "accredited",
            "total_paid_amount": "3.00",
            "currency_id": "BRL",
            "transactions": {"payments": [{"id": "PAY-ORDER-HISTORICAL"}]},
        }
        with patch("src.routes.sales.get_order", return_value=confirmed) as provider:
            response = self.client.post(
                "/webhooks/mercadopago?data.id=ORDER-HISTORICAL&type=order",
                headers=self.webhook_headers("ORDER-HISTORICAL", "webhook-Webhook antiga"),
                json={"type": "order", "user_id": f"provider-{old_id}",
                      "data": {"id": "ORDER-HISTORICAL", "type": "online"}},
            )
        self.assertEqual(response.status_code, 200)
        provider.assert_called_once_with("old-webhook-token", "ORDER-HISTORICAL")
        with app.app_context():
            sale = get_db().execute("SELECT * FROM sales WHERE id=?", (sale_id,)).fetchone()
            self.assertEqual((sale["paid"], sale["payment_status"], sale["provider_account_id"]),
                             (1, "approved", old_id))

    def test_webhook_never_falls_back_to_another_account_secret(self):
        self.enable_management()
        old_id = self.ready_account("Assinatura antiga", "old-signature-token")
        with patch("src.routes.sales.create_pix_order", return_value=self.order("ORDER-SIGNED-OLD")):
            self.client.post(
                "/pix/mercadopago/orders",
                headers=self.sale_headers("signed-old-sale"), json=self.sale_body(),
            )
        self.ready_account("Assinatura nova", "new-signature-token")
        with patch("src.routes.sales.get_order") as provider:
            response = self.client.post(
                "/webhooks/mercadopago?data.id=ORDER-SIGNED-OLD&type=order",
                headers=self.webhook_headers("ORDER-SIGNED-OLD", "webhook-Assinatura nova"),
                json={"type": "order", "user_id": f"provider-{old_id}",
                      "data": {"id": "ORDER-SIGNED-OLD", "type": "online"}},
            )
        self.assertEqual(response.status_code, 401)
        provider.assert_not_called()

    def test_early_webhook_recovers_by_persisted_reference_and_original_account(self):
        self.enable_management()
        account_id = self.ready_account("Webhook antecipado", "early-webhook-token")
        with patch(
            "src.routes.sales.create_pix_order",
            side_effect=MercadoPagoConnectionError("timeout"),
        ):
            created = self.client.post(
                "/pix/mercadopago/orders",
                headers=self.sale_headers("early-webhook-sale"),
                json=self.sale_body(),
            )
        self.assertEqual(created.status_code, 502)
        with app.app_context():
            sale = get_db().execute("SELECT * FROM sales").fetchone()
            self.assertEqual(sale["provider_account_id"], account_id)
            self.assertIsNone(sale["mercadopago_order_id"])
            reference = sale["external_reference"]
            sale_id = sale["id"]

        confirmed = {
            "id": "ORDER-EARLY",
            "external_reference": reference,
            "status": "processed",
            "status_detail": "accredited",
            "total_paid_amount": "3.00",
            "currency_id": "BRL",
            "transactions": {"payments": [{"id": "PAY-EARLY"}]},
        }
        with patch("src.routes.sales.get_order", return_value=confirmed) as provider:
            response = self.client.post(
                "/webhooks/mercadopago?data.id=ORDER-EARLY&type=order",
                headers=self.webhook_headers("ORDER-EARLY", "webhook-Webhook antecipado"),
                json={"type": "order", "user_id": f"provider-{account_id}",
                      "data": {"id": "ORDER-EARLY", "type": "online"}},
            )
        self.assertEqual(response.status_code, 200)
        provider.assert_called_once_with("early-webhook-token", "ORDER-EARLY")
        with app.app_context():
            sale = get_db().execute("SELECT * FROM sales WHERE id=?", (sale_id,)).fetchone()
            self.assertEqual((sale["paid"], sale["provider_account_id"]), (1, account_id))

    def test_duplicate_webhook_is_idempotent_and_receiver_mismatch_is_rejected(self):
        self.enable_management()
        account_id = self.ready_account("Replay", "replay-token")
        with patch("src.routes.sales.create_pix_order", return_value=self.order("ORDER-REPLAY")):
            created = self.client.post(
                "/pix/mercadopago/orders",
                headers=self.sale_headers("replay-sale"), json=self.sale_body(),
            )
        sale_id = created.get_json()["sale_id"]
        confirmed = {
            "id": "ORDER-REPLAY", "status": "processed", "status_detail": "accredited",
            "total_paid_amount": "3.00", "currency_id": "BRL",
            "transactions": {"payments": [{"id": "PAY-ORDER-REPLAY"}]},
        }
        request = dict(
            path="/webhooks/mercadopago?data.id=ORDER-REPLAY&type=order",
            headers=self.webhook_headers("ORDER-REPLAY", "webhook-Replay"),
        )
        with patch("src.routes.sales.get_order", return_value=confirmed):
            first = self.client.post(request["path"], headers=request["headers"],
                                     json={"type": "order", "user_id": f"provider-{account_id}",
                                           "data": {"id": "ORDER-REPLAY", "type": "online"}})
            second = self.client.post(request["path"], headers=request["headers"],
                                      json={"type": "order", "user_id": f"provider-{account_id}",
                                            "data": {"id": "ORDER-REPLAY", "type": "online"}})
            mismatch = self.client.post(request["path"], headers=request["headers"],
                                        json={"type": "order", "user_id": "another-receiver",
                                              "data": {"id": "ORDER-REPLAY", "type": "online"}})
        self.assertEqual((first.status_code, second.status_code, mismatch.status_code),
                         (200, 200, 409))
        with app.app_context():
            sale = get_db().execute("SELECT * FROM sales WHERE id=?", (sale_id,)).fetchone()
            self.assertEqual((sale["paid"], sale["mercadopago_payment_id"]),
                             (1, "PAY-ORDER-REPLAY"))

    def test_sale_webhook_rejects_fractional_cent_amount(self):
        with patch("src.routes.sales.create_pix_order", return_value=self.order("ORDER-FRACTION")):
            created = self.client.post(
                "/pix/mercadopago/orders",
                headers=self.sale_headers("fraction-sale"), json=self.sale_body(),
            )
        sale_id = created.get_json()["sale_id"]
        confirmed = {
            "id": "ORDER-FRACTION", "status": "processed", "status_detail": "accredited",
            "total_paid_amount": "3.0000000000000001", "currency_id": "BRL",
            "transactions": {"payments": [{"id": "PAY-ORDER-FRACTION"}]},
        }
        with patch("src.routes.sales.get_order", return_value=confirmed):
            response = self.client.post(
                "/webhooks/mercadopago?data.id=ORDER-FRACTION&type=order",
                headers=self.webhook_headers("ORDER-FRACTION", "legacy-webhook-secret"),
                json={"type": "order", "data": {"id": "ORDER-FRACTION", "type": "online"}},
            )
        self.assertEqual(response.status_code, 409)
        with app.app_context():
            sale = get_db().execute("SELECT * FROM sales WHERE id=?", (sale_id,)).fetchone()
            self.assertEqual((sale["paid"], sale["payment_status"]), (0, "pending"))


if __name__ == "__main__":
    unittest.main()
