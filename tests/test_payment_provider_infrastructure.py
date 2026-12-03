import sqlite3
import unittest
from pathlib import Path

from src.db import SCHEMA, ensure_payment_provider_schema_sqlite
from src.environment import sanitize_local_environment
from src.services.payment_provider_crypto import (
    ALGORITHM,
    CredentialEncryptionError,
    EncryptedSecret,
    PaymentCredentialCipher,
    generate_key,
)


MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261123090000_payment_provider_accounts.sql"
)
PERMISSIONS_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "supabase"
    / "migrations"
    / "20261130100000_user_permissions.sql"
)
VERCEL_CONFIG = Path(__file__).resolve().parents[1] / "vercel.json"


class PaymentProviderSchemaTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        self.user_id = self.db.execute(
            "INSERT INTO users(username,name,password_hash,role) VALUES(?,?,?,'manager')",
            ("payment.manager", "Gestor", "hash"),
        ).lastrowid

    def tearDown(self):
        self.db.close()

    def account(self, name="Conta", status="validated"):
        return self.db.execute(
            """INSERT INTO payment_provider_accounts
               (provider,display_name,status,created_by) VALUES('mercadopago',?,?,?)""",
            (name, status, self.user_id),
        ).lastrowid

    def test_sqlite_creates_accounts_credentials_and_audit(self):
        tables = {
            row[0]
            for row in self.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        self.assertTrue(
            {
                "payment_provider_accounts",
                "payment_provider_credentials",
                "payment_provider_audit",
            }.issubset(tables)
        )
        for table in ("sales", "bar_credit_topups", "sports_installment_payment_attempts"):
            columns = {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}
            self.assertIn("provider_account_id", columns)

    def test_only_one_active_account_per_provider(self):
        self.account("Diretoria A", "active")
        with self.assertRaises(sqlite3.IntegrityError):
            self.account("Diretoria B", "active")
        self.account("Diretoria anterior", "historical")

    def test_only_one_current_credential_version_per_account(self):
        account_id = self.account()
        values = (b"x" * 17, b"n" * 12, b"y" * 17, b"m" * 12)
        self.db.execute(
            """INSERT INTO payment_provider_credentials
               (account_id,version,access_token_ciphertext,access_token_nonce,
                webhook_secret_ciphertext,webhook_secret_nonce,encryption_key_id,created_by)
               VALUES(?,?,?,?,?,?,?,?)""",
            (account_id, 1, *values, "key-a", self.user_id),
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                """INSERT INTO payment_provider_credentials
                   (account_id,version,access_token_ciphertext,access_token_nonce,
                    webhook_secret_ciphertext,webhook_secret_nonce,encryption_key_id,created_by)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (account_id, 2, *values, "key-a", self.user_id),
            )

    def test_financial_associations_are_optional_and_enforce_foreign_keys(self):
        player_id = self.db.execute(
            "INSERT INTO players(name) VALUES('Legado')"
        ).lastrowid
        legacy_sale = self.db.execute(
            """INSERT INTO sales(player_id,payment_method,total_cents)
               VALUES(?,'Pix',1000)""",
            (player_id,),
        ).lastrowid
        self.assertIsNone(
            self.db.execute(
                "SELECT provider_account_id FROM sales WHERE id=?", (legacy_sale,)
            ).fetchone()[0]
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                "UPDATE sales SET provider_account_id=999999 WHERE id=?", (legacy_sale,)
            )
        account_id = self.account()
        self.db.execute(
            "UPDATE sales SET provider_account_id=? WHERE id=?",
            (account_id, legacy_sale),
        )

    def test_sqlite_adapter_adds_link_to_fixture_created_bar_attempts(self):
        self.db.executescript(
            """CREATE TABLE bar_installment_payment_attempts (
                   id INTEGER PRIMARY KEY,
                   external_reference TEXT NOT NULL UNIQUE
               );"""
        )
        ensure_payment_provider_schema_sqlite(self.db)
        columns = {
            row[1]
            for row in self.db.execute(
                "PRAGMA table_info(bar_installment_payment_attempts)"
            )
        }
        self.assertIn("provider_account_id", columns)
        account_id = self.account()
        self.db.execute(
            """INSERT INTO bar_installment_payment_attempts
               (id,external_reference,provider_account_id) VALUES(1,'bar-ref',?)""",
            (account_id,),
        )

    def test_audit_rejects_invalid_actions_and_missing_actor(self):
        account_id = self.account()
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                """INSERT INTO payment_provider_audit
                   (account_id,provider,action,success,actor_user_id)
                   VALUES(?,'mercadopago','secret_dump',1,?)""",
                (account_id, self.user_id),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                """INSERT INTO payment_provider_audit
                   (account_id,provider,action,success,actor_user_id)
                   VALUES(?,'mercadopago','create',1,999999)""",
                (account_id,),
            )


class PaymentProviderPostgresMigrationTests(unittest.TestCase):
    def test_account_management_feature_flag_is_disabled_by_default(self):
        from app import app

        self.assertFalse(app.config["MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED"])

    def test_local_environment_discards_dedicated_encryption_key(self):
        environ = {
            "APP_ENV": "local",
            "PAYMENT_CREDENTIALS_ENCRYPTION_KEY": generate_key(),
        }
        sanitize_local_environment(environ)
        self.assertNotIn("PAYMENT_CREDENTIALS_ENCRYPTION_KEY", environ)

    def test_migration_is_additive_and_preserves_legacy_rows(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS payment_provider_accounts", sql)
        self.assertIn("CREATE TABLE IF NOT EXISTS payment_provider_credentials", sql)
        self.assertIn("CREATE TABLE IF NOT EXISTS payment_provider_audit", sql)
        self.assertEqual(sql.count("ADD COLUMN IF NOT EXISTS provider_account_id"), 4)
        self.assertNotIn("UPDATE sales SET provider_account_id", sql)
        self.assertNotIn("UPDATE bar_credit_topups SET provider_account_id", sql)
        self.assertNotIn("DROP TABLE", sql.upper())
        self.assertIn("BYTEA", sql)
        self.assertIn("JSONB", sql)

    def test_sensitive_postgres_tables_are_private_to_backend(self):
        account_sql = MIGRATION.read_text(encoding="utf-8")
        permission_sql = PERMISSIONS_MIGRATION.read_text(encoding="utf-8")
        for table in (
            "payment_provider_accounts",
            "payment_provider_credentials",
            "payment_provider_audit",
        ):
            self.assertIn(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY", account_sql)
        for table in ("user_permissions", "user_permission_audit"):
            self.assertIn(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY", permission_sql)
        for sql in (account_sql, permission_sql):
            self.assertIn("FROM PUBLIC", sql)
            self.assertIn("rolname = 'anon'", sql)
            self.assertIn("FROM anon", sql)
            self.assertIn("rolname = 'authenticated'", sql)
            self.assertIn("FROM authenticated", sql)
            self.assertNotIn("CREATE POLICY", sql.upper())

    def test_feature_branch_cannot_create_vercel_deployments(self):
        import json

        config = json.loads(VERCEL_CONFIG.read_text(encoding="utf-8"))
        deployments = config["git"]["deploymentEnabled"]
        self.assertIs(deployments["feat/mercadopago-account-management"], False)
        self.assertNotIn("master", deployments)


class PaymentProviderCryptoTests(unittest.TestCase):
    def setUp(self):
        self.cipher = PaymentCredentialCipher(generate_key())
        self.context = {
            "provider": "mercadopago",
            "account_id": 7,
            "credential_version": 1,
            "secret_kind": "access_token",
        }

    def test_authenticated_round_trip_and_random_nonce(self):
        first = self.cipher.encrypt("token-confidencial", **self.context)
        second = self.cipher.encrypt("token-confidencial", **self.context)
        self.assertEqual(first.algorithm, ALGORITHM)
        self.assertEqual(len(first.nonce), 12)
        self.assertNotEqual(first.nonce, second.nonce)
        self.assertNotEqual(first.ciphertext, second.ciphertext)
        self.assertNotIn(b"token-confidencial", first.ciphertext)
        self.assertEqual(
            self.cipher.decrypt(first, **self.context), "token-confidencial"
        )

    def test_tampering_and_wrong_context_are_rejected(self):
        encrypted = self.cipher.encrypt("token-confidencial", **self.context)
        tampered = EncryptedSecret(
            encrypted.ciphertext[:-1] + bytes([encrypted.ciphertext[-1] ^ 1]),
            encrypted.nonce,
            encrypted.algorithm,
            encrypted.key_id,
        )
        with self.assertRaises(CredentialEncryptionError):
            self.cipher.decrypt(tampered, **self.context)
        with self.assertRaises(CredentialEncryptionError):
            self.cipher.decrypt(encrypted, **{**self.context, "account_id": 8})

    def test_missing_invalid_and_session_style_keys_fail_closed(self):
        for key in (None, "", "session-secret", generate_key()[:-4]):
            with self.subTest(key=bool(key)), self.assertRaises(CredentialEncryptionError):
                PaymentCredentialCipher(key)


if __name__ == "__main__":
    unittest.main()
