import sqlite3
import unittest

from src.db import DbWrapper
from src.services.mercadopago_webhook import (
    WebhookCandidateAmbiguous,
    WebhookCandidateNotFound,
    resolve_authenticated_charge,
    select_candidate,
)


class MercadoPagoWebhookRoutingTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.db = DbWrapper(self.conn, is_postgres=False)
        self.conn.executescript("""
            CREATE TABLE payment_provider_accounts(
                id INTEGER PRIMARY KEY, provider TEXT, provider_user_id TEXT, status TEXT);
            CREATE TABLE sales(
                id INTEGER PRIMARY KEY, mercadopago_order_id TEXT,
                mercadopago_payment_id TEXT, external_reference TEXT,
                provider_account_id INTEGER);
            CREATE TABLE bar_credit_topups(
                id INTEGER PRIMARY KEY, mercadopago_order_id TEXT,
                mercadopago_payment_id TEXT, external_reference TEXT,
                provider_account_id INTEGER);
            CREATE TABLE bar_installment_payment_attempts(
                id INTEGER PRIMARY KEY, mercado_pago_order_id TEXT,
                mercado_pago_payment_id TEXT, external_reference TEXT,
                provider_account_id INTEGER);
            CREATE TABLE sports_installment_payment_attempts(
                id INTEGER PRIMARY KEY, mercado_pago_order_id TEXT,
                mercado_pago_payment_id TEXT, external_reference TEXT,
                provider_account_id INTEGER);
            CREATE TABLE membership_pix_charges(
                id INTEGER PRIMARY KEY, mercadopago_order_id TEXT,
                mercadopago_payment_id TEXT, external_reference TEXT,
                provider_account_id INTEGER);
            INSERT INTO payment_provider_accounts VALUES(1,'mercadopago','seller-old','historical');
            INSERT INTO payment_provider_accounts VALUES(2,'mercadopago','seller-new','active');
        """)

    def tearDown(self):
        self.conn.close()

    def test_local_association_selects_historical_account(self):
        self.conn.execute(
            "INSERT INTO sales VALUES(1,'ORDER-OLD',NULL,'sale-old',1)"
        )
        candidate = select_candidate(
            self.db,
            {"user_id": "seller-new", "data": {"id": "ORDER-OLD"}},
            "ORDER-OLD",
        )
        self.assertEqual(candidate, 1)

    def test_unknown_account_is_not_routed_to_active_or_legacy(self):
        with self.assertRaises(WebhookCandidateNotFound):
            select_candidate(self.db, {"data": {"id": "UNKNOWN"}}, "UNKNOWN")

    def test_coincident_identifier_requires_matching_receiver_identity(self):
        self.conn.execute("INSERT INTO sales VALUES(1,'COLLISION',NULL,'sale',1)")
        self.conn.execute("INSERT INTO bar_credit_topups VALUES(1,'COLLISION',NULL,'topup',2)")
        with self.assertRaises(WebhookCandidateAmbiguous):
            select_candidate(self.db, {"data": {"id": "COLLISION"}}, "COLLISION")
        self.assertEqual(
            select_candidate(
                self.db,
                {"user_id": "seller-old", "data": {"id": "COLLISION"}},
                "COLLISION",
            ),
            1,
        )

    def test_disabled_duplicate_is_ignored(self):
        self.conn.execute(
            "INSERT INTO payment_provider_accounts "
            "VALUES(3,'mercadopago','seller-new','disabled')"
        )
        candidate = select_candidate(
            self.db,
            {"user_id": "seller-new"},
            "UNKNOWN",
        )
        self.assertEqual(candidate, 2)

    def test_only_disabled_account_is_not_routed(self):
        self.conn.execute(
            "INSERT INTO payment_provider_accounts "
            "VALUES(3,'mercadopago','seller-disabled','disabled')"
        )
        with self.assertRaises(WebhookCandidateNotFound):
            select_candidate(
                self.db,
                {"user_id": "seller-disabled"},
                "UNKNOWN",
            )

    def test_disabled_account_preserves_existing_association(self):
        self.conn.execute(
            "INSERT INTO payment_provider_accounts "
            "VALUES(3,'mercadopago','seller-new','disabled')"
        )
        self.conn.execute(
            "INSERT INTO sales VALUES"
            "(1,'ORDER-DISABLED',NULL,'sale-disabled',3)"
        )
        candidate = select_candidate(
            self.db,
            {"user_id": "seller-new"},
            "ORDER-DISABLED",
        )
        self.assertEqual(candidate, 3)

    def test_enabled_duplicate_remains_ambiguous(self):
        self.conn.execute(
            "INSERT INTO payment_provider_accounts "
            "VALUES(3,'mercadopago','seller-new','validated')"
        )
        with self.assertRaises(WebhookCandidateAmbiguous):
            select_candidate(
                self.db,
                {"user_id": "seller-new"},
                "UNKNOWN",
            )

    def test_unvalidated_account_is_not_routed(self):
        for account_id, status in (
            (3, "validating"),
            (4, "validation_failed"),
        ):
            seller = f"seller-{account_id}"
            self.conn.execute(
                "INSERT INTO payment_provider_accounts "
                "VALUES(?,?,?,?)",
                (account_id, "mercadopago", seller, status),
            )
            with self.assertRaises(WebhookCandidateNotFound):
                select_candidate(
                    self.db,
                    {"user_id": seller},
                    "UNKNOWN",
                )

    def test_authenticated_order_rejects_cross_entity_collision(self):
        self.conn.execute("INSERT INTO sales VALUES(1,'SAME',NULL,'same-sale',1)")
        self.conn.execute("INSERT INTO bar_credit_topups VALUES(1,'SAME',NULL,'same-topup',1)")
        with self.assertRaises(WebhookCandidateAmbiguous):
            resolve_authenticated_charge(self.db, {"id": "SAME"}, 1)

    def test_authenticated_order_must_belong_to_candidate_account(self):
        self.conn.execute("INSERT INTO sales VALUES(1,'ORDER-1',NULL,'sale-1',1)")
        with self.assertRaises(WebhookCandidateNotFound):
            resolve_authenticated_charge(self.db, {"id": "ORDER-1"}, 2)

    def test_authenticated_order_rejects_divergent_external_reference(self):
        self.conn.execute("INSERT INTO sales VALUES(1,'ORDER-1',NULL,'sale-1',1)")
        with self.assertRaises(WebhookCandidateAmbiguous):
            resolve_authenticated_charge(
                self.db,
                {"id": "ORDER-1", "external_reference": "another-sale"},
                1,
            )



    def test_membership_routes_active_account(self):
        self.conn.execute(
            "INSERT INTO membership_pix_charges VALUES"
            "(1,'MEM-ORDER','MEM-PAY','membership_1_test',2)"
        )
        candidate = select_candidate(
            self.db, {"data": {"id": "MEM-ORDER"}}, "MEM-ORDER"
        )
        self.assertEqual(candidate, 2)
        charge = resolve_authenticated_charge(
            self.db,
            {
                "id": "MEM-ORDER",
                "external_reference": "membership_1_test",
                "transactions": {"payments": [{"id": "MEM-PAY"}]},
            },
            candidate,
        )
        self.assertEqual(charge.entity, "membership")
        self.assertEqual(charge.entity_id, 1)
        self.assertEqual(charge.provider_account_id, 2)

    def test_membership_preserves_historical_account(self):
        self.conn.execute(
            "INSERT INTO membership_pix_charges VALUES"
            "(1,'MEM-OLD',NULL,'membership_1_old',1)"
        )
        candidate = select_candidate(
            self.db,
            {"user_id": "seller-old"},
            "MEM-OLD",
        )
        self.assertEqual(candidate, 1)
        charge = resolve_authenticated_charge(
            self.db,
            {
                "id": "MEM-OLD",
                "external_reference": "membership_1_old",
            },
            candidate,
        )
        self.assertEqual(charge.entity, "membership")
        self.assertEqual(charge.provider_account_id, 1)

    def test_membership_recovers_by_external_reference(self):
        self.conn.execute(
            "INSERT INTO membership_pix_charges VALUES"
            "(1,NULL,NULL,'membership_1_recovery',2)"
        )
        candidate = select_candidate(
            self.db,
            {
                "user_id": "seller-new",
                "data": {
                    "external_reference": "membership_1_recovery"
                },
            },
            "MEM-RECOVERY",
        )
        self.assertEqual(candidate, 2)
        charge = resolve_authenticated_charge(
            self.db,
            {
                "id": "MEM-RECOVERY",
                "external_reference": "membership_1_recovery",
            },
            candidate,
        )
        self.assertEqual(charge.entity, "membership")
        self.assertEqual(charge.entity_id, 1)

    def test_membership_rejects_wrong_account(self):
        self.conn.execute(
            "INSERT INTO membership_pix_charges VALUES"
            "(1,'MEM-ORDER',NULL,'membership_1_test',2)"
        )
        with self.assertRaises(WebhookCandidateNotFound):
            resolve_authenticated_charge(
                self.db,
                {"id": "MEM-ORDER"},
                1,
            )

    def test_membership_rejects_collision_with_sale(self):
        self.conn.execute(
            "INSERT INTO membership_pix_charges VALUES"
            "(1,'COLLISION',NULL,'membership_1_test',2)"
        )
        self.conn.execute(
            "INSERT INTO sales VALUES"
            "(1,'COLLISION',NULL,'sale-test',2)"
        )
        with self.assertRaises(WebhookCandidateAmbiguous):
            resolve_authenticated_charge(
                self.db,
                {"id": "COLLISION"},
                2,
            )


if __name__ == "__main__":
    unittest.main()
