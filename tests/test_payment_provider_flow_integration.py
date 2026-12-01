import os
import tempfile
import unittest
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
                       status TEXT NOT NULL DEFAULT 'reserved'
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


if __name__ == "__main__":
    unittest.main()
