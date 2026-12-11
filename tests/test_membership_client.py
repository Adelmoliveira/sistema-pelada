import unittest
from datetime import date
from unittest.mock import patch

import test_mercadopago as fixtures

from app import app
from src.db import get_db


class MembershipClientTest(unittest.TestCase):
    setUp = fixtures.MercadoPagoFlowTest.setUp
    tearDown = fixtures.MercadoPagoFlowTest.tearDown
    create_sports_schema = fixtures.MercadoPagoFlowTest.create_sports_schema
    login_manager = fixtures.MercadoPagoFlowTest.login_manager
    headers = fixtures.MercadoPagoFlowTest.headers

    def setup_membership_client(self):
        app.config.update(
            MEMBERSHIP_PIX_ENABLED=True,
            EXTERNAL_PAYMENTS_ENABLED=True,
        )

        with app.app_context():
            db = get_db()

            db.execute(
                """UPDATE players
                   SET active=1,
                       membership_type='regular',
                       football_join_date='2025-01-01'
                   WHERE id=?""",
                (self.player_id,),
            )

            self.client_id = db.execute(
                """INSERT INTO users
                   (username,name,password_hash,role,player_id)
                   VALUES ('membershipclient','Cliente',
                           'hash','client',?)""",
                (self.player_id,),
            ).lastrowid

            db.commit()

        with self.client.session_transaction() as session:
            session.clear()
            session["user_id"] = self.client_id

    def test_sale_shows_membership_due_alert(self):
        self.setup_membership_client()

        with patch(
            "src.utils.local_today",
            return_value=date(2026, 2, 15),
        ):
            response = self.client.get("/sale")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'id="membership-due-alert"', response.data)
        self.assertIn(b"R$ 30,00", response.data)
        self.assertIn(b"Regularizar", response.data)
        self.assertIn(b'href="/mensalidades/"', response.data)

    def test_sale_hides_alert_for_manager(self):
        self.setup_membership_client()
        self.login_manager()

        response = self.client.get("/sale")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b'id="membership-due-alert"', response.data)

    def test_sale_hides_alert_for_exempt_player(self):
        self.setup_membership_client()

        with app.app_context():
            db = get_db()
            db.execute(
                "UPDATE players SET membership_type='exempt' WHERE id=?",
                (self.player_id,),
            )
            db.commit()

        response = self.client.get("/sale")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b'id="membership-due-alert"', response.data)

    def test_sale_alert_disappears_after_payment(self):
        self.setup_membership_client()

        with patch(
            "src.utils.local_today",
            return_value=date(2026, 1, 15),
        ):
            before = self.client.get("/sale")
            self.assertEqual(before.status_code, 200)
            self.assertIn(b'id="membership-due-alert"', before.data)

            with app.app_context():
                db = get_db()
                payment_id = db.execute(
                    """INSERT INTO membership_payments
                       (player_id,amount_cents,months_count,
                        start_month,payment_method)
                       VALUES (?,1500,1,'2026-01','Pix')""",
                    (self.player_id,),
                ).lastrowid

                db.execute(
                    """INSERT INTO membership_months
                       (payment_id,player_id,month)
                       VALUES (?,?,'2026-01')""",
                    (payment_id, self.player_id),
                )
                db.commit()

            after = self.client.get("/sale")

        self.assertEqual(after.status_code, 200)
        self.assertNotIn(b'id="membership-due-alert"', after.data)

    def test_sale_shows_membership_due_alert(self):
        self.setup_membership_client()

        with patch(
            "src.utils.local_today",
            return_value=date(2026, 2, 15),
        ):
            response = self.client.get("/sale")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b'id="membership-due-alert"', response.data)
        self.assertIn(b"R$ 30,00", response.data)
        self.assertIn(b"Regularizar", response.data)
        self.assertIn(b'href="/mensalidades/"', response.data)

    def test_sale_hides_alert_for_manager(self):
        self.setup_membership_client()
        self.login_manager()

        response = self.client.get("/sale")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b'id="membership-due-alert"', response.data)

    def test_sale_hides_alert_for_exempt_player(self):
        self.setup_membership_client()

        with app.app_context():
            db = get_db()
            db.execute(
                "UPDATE players SET membership_type='exempt' WHERE id=?",
                (self.player_id,),
            )
            db.commit()

        response = self.client.get("/sale")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(b'id="membership-due-alert"', response.data)

    def test_sale_alert_disappears_after_payment(self):
        self.setup_membership_client()

        with patch(
            "src.utils.local_today",
            return_value=date(2026, 1, 15),
        ):
            before = self.client.get("/sale")
            self.assertEqual(before.status_code, 200)
            self.assertIn(b'id="membership-due-alert"', before.data)

            with app.app_context():
                db = get_db()
                payment_id = db.execute(
                    """INSERT INTO membership_payments
                       (player_id,amount_cents,months_count,
                        start_month,payment_method)
                       VALUES (?,1500,1,'2026-01','Pix')""",
                    (self.player_id,),
                ).lastrowid

                db.execute(
                    """INSERT INTO membership_months
                       (payment_id,player_id,month)
                       VALUES (?,?,'2026-01')""",
                    (payment_id, self.player_id),
                )
                db.commit()

            after = self.client.get("/sale")

        self.assertEqual(after.status_code, 200)
        self.assertNotIn(b'id="membership-due-alert"', after.data)

    def test_client_can_view_memberships(self):
        self.setup_membership_client()

        response = self.client.get("/mensalidades/")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Minhas mensalidades", response.data)
        self.assertIn(b"membership-page", response.data)
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_disabled_feature_keeps_read_only_page(self):
        self.setup_membership_client()
        app.config["MEMBERSHIP_PIX_ENABLED"] = False

        page = self.client.get("/mensalidades/")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'data-pix-enabled="false"', page.data)

        with patch(
            "src.routes.memberships.create_membership_pix_charge"
        ) as service:
            response = self.client.post(
                "/mensalidades/pagar",
                json={"months": ["2026-01"]},
            )

        self.assertEqual(response.status_code, 403)
        service.assert_not_called()

    def test_manager_cannot_create_client_charge(self):
        self.setup_membership_client()
        self.login_manager()

        with patch(
            "src.routes.memberships.create_membership_pix_charge"
        ) as service:
            response = self.client.post(
                "/mensalidades/pagar",
                json={"months": ["2026-01"]},
                headers={"Accept": "application/json"},
            )

        self.assertEqual(response.status_code, 403)
        service.assert_not_called()

    def test_client_cannot_override_player_or_amount(self):
        self.setup_membership_client()

        for extra in (
            {"player_id": 999},
            {"amount_cents": 1},
            {"provider_account_id": 999},
        ):
            with patch(
                "src.routes.memberships.create_membership_pix_charge"
            ) as service:
                response = self.client.post(
                    "/mensalidades/pagar",
                    json={"months": ["2026-01"], **extra},
                )

            self.assertEqual(response.status_code, 400)
            service.assert_not_called()

    def test_unknown_charge_is_not_disclosed(self):
        self.setup_membership_client()

        response = self.client.get(
            "/mensalidades/status/999999",
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 404)
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_invalid_months_do_not_create_charges(self):
        self.setup_membership_client()

        with patch(
            "src.routes.memberships.local_today",
            return_value=date(2026, 12, 11),
        ):
            for months in (
                [],
                ["2026-13"],
                ["2025-01"],
                ["2026-01", "2026-01"],
            ):
                response = self.client.post(
                    "/mensalidades/pagar",
                    json={"months": months},
                )
                self.assertEqual(response.status_code, 400)

        with app.app_context():
            count = get_db().execute(
                "SELECT COUNT(*) FROM membership_pix_charges"
            ).fetchone()[0]

            self.assertEqual(count, 0)


    def reserve_charge(self, player_id=None):
        from src.services.membership_payments import (
            reserve_membership_pix_charge,
        )

        with app.app_context():
            db = get_db()

            db.execute(
                """INSERT INTO finance_accounts (id)
                   VALUES (1) ON CONFLICT(id) DO NOTHING"""
            )

            db.commit()

            return reserve_membership_pix_charge(
                db,
                player_id or self.player_id,
                ["2026-01", "2026-03"],
                date(2026, 12, 11),
                origin="app",
            )

    def test_exempt_player_cannot_pay(self):
        self.setup_membership_client()

        with app.app_context():
            db = get_db()
            db.execute(
                """UPDATE players SET membership_type='exempt'
                   WHERE id=?""",
                (self.player_id,),
            )
            db.commit()

        page = self.client.get("/mensalidades/")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'data-pix-enabled="false"', page.data)

        with patch(
            "src.routes.memberships.local_today",
            return_value=date(2026, 12, 11),
        ):
            response = self.client.post(
                "/mensalidades/pagar",
                json={"months": ["2026-01"]},
            )

        self.assertEqual(response.status_code, 400)

    def test_other_player_charge_is_private(self):
        self.setup_membership_client()

        with app.app_context():
            db = get_db()

            other_id = db.execute(
                """INSERT INTO players
                   (name,email,active,membership_type,
                    football_join_date)
                   VALUES ('Outro','outro@example.com',
                           1,'regular','2025-01-01')"""
            ).lastrowid

            db.commit()

        charge = self.reserve_charge(other_id)

        response = self.client.get(
            f"/mensalidades/status/{charge['id']}",
            headers={"Accept": "application/json"},
        )

        self.assertEqual(response.status_code, 404)

    def test_csrf_required_for_purchase(self):
        self.setup_membership_client()
        app.config["WTF_CSRF_ENABLED"] = True

        with patch(
            "src.routes.memberships.create_membership_pix_charge"
        ) as service:
            response = self.client.post(
                "/mensalidades/pagar",
                json={"months": ["2026-01"]},
                headers={"Accept": "application/json"},
            )

        service.assert_not_called()
        self.assertIn(response.status_code, (303, 400, 403))

        if response.status_code == 303:
            self.assertTrue(response.headers.get("Location"))

        with app.app_context():
            count = get_db().execute(
                "SELECT COUNT(*) FROM membership_pix_charges"
            ).fetchone()[0]

            self.assertEqual(count, 0)

    def test_pending_charge_can_be_resumed(self):
        from datetime import datetime, timedelta, timezone

        self.setup_membership_client()
        charge = self.reserve_charge()

        expires = (
            datetime.now(timezone.utc) + timedelta(minutes=20)
        ).isoformat()

        with app.app_context():
            db = get_db()

            db.execute(
                """UPDATE membership_pix_charges
                   SET status='pending',
                       qr_code='PIX-TEST-PAYLOAD',
                       expires_at=?
                   WHERE id=?""",
                (expires, charge["id"]),
            )

            db.commit()

        with patch(
            "src.routes.memberships.local_today",
            return_value=date(2026, 12, 11),
        ):
            page = self.client.get("/mensalidades/")

        self.assertEqual(page.status_code, 200)
        self.assertIn(b"membership-resume", page.data)

        with patch(
            "src.routes.memberships.create_membership_pix_charge"
        ) as service:
            response = self.client.get(
                f"/mensalidades/status/{charge['id']}"
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["status"], "pending")
        self.assertEqual(response.json["amount_cents"], 3000)
        self.assertEqual(
            response.json["payload"], "PIX-TEST-PAYLOAD"
        )
        self.assertTrue(
            response.json["image"].startswith(
                "data:image/png;base64,"
            )
        )
        self.assertFalse(response.json["paid"])
        service.assert_not_called()

    def test_expired_qr_is_not_returned(self):
        self.setup_membership_client()
        charge = self.reserve_charge()

        with app.app_context():
            db = get_db()

            db.execute(
                """UPDATE membership_pix_charges
                   SET status='pending',
                       qr_code='EXPIRED-PIX',
                       expires_at='2020-01-01T00:00:00+00:00'
                   WHERE id=?""",
                (charge["id"],),
            )

            db.commit()

        response = self.client.get(
            f"/mensalidades/status/{charge['id']}"
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("payload", response.json)
        self.assertNotIn("image", response.json)
        self.assertTrue(
            response.json["awaiting_reconciliation"]
        )

    def test_settled_charge_reports_payment(self):
        self.setup_membership_client()
        charge = self.reserve_charge()

        with app.app_context():
            db = get_db()

            db.execute(
                """UPDATE membership_pix_charges
                   SET status='settled'
                   WHERE id=?""",
                (charge["id"],),
            )

            db.commit()

        response = self.client.get(
            f"/mensalidades/status/{charge['id']}"
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["paid"])
        self.assertEqual(response.json["status"], "settled")
        self.assertNotIn("payload", response.json)


    def test_exempt_player_cannot_resume_qr(self):
        from datetime import datetime, timedelta, timezone

        self.setup_membership_client()
        charge = self.reserve_charge()

        expires = (
            datetime.now(timezone.utc) + timedelta(minutes=20)
        ).isoformat()

        with app.app_context():
            db = get_db()

            db.execute(
                """UPDATE membership_pix_charges
                   SET status='pending',
                       qr_code='PIX-TEST',
                       expires_at=?
                   WHERE id=?""",
                (expires, charge["id"]),
            )

            db.execute(
                """UPDATE players SET membership_type='exempt'
                   WHERE id=?""",
                (self.player_id,),
            )

            db.commit()

        response = self.client.get(
            f"/mensalidades/status/{charge['id']}"
        )

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("payload", response.json)
        self.assertNotIn("image", response.json)
        self.assertFalse(response.json["paid"])
