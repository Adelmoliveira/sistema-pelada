"""Account and credential resolution for payment providers.

This module does not create payments.  It centralizes which Mercado Pago
account a caller must use and deliberately fails closed once a managed account
is active.
"""

import json
import os
from contextlib import contextmanager
from dataclasses import dataclass, field

from src.services.payment_provider_crypto import (
    CredentialEncryptionError,
    EncryptedSecret,
    PaymentCredentialCipher,
)


PROVIDER = "mercadopago"
LEGACY_ACCESS_TOKEN = "MERCADOPAGO_ACCESS_TOKEN"
LEGACY_WEBHOOK_SECRET = "MERCADOPAGO_WEBHOOK_SECRET"


class PaymentProviderAccountError(RuntimeError):
    """Base error that never includes credential material."""


class PaymentProviderConfigurationError(PaymentProviderAccountError):
    """Raised when the selected account cannot be used safely."""


class PaymentProviderAccountStateError(PaymentProviderAccountError):
    """Raised when an administrative state transition is invalid."""


@dataclass(frozen=True)
class ResolvedPaymentProvider:
    provider: str
    account_id: int | None
    credential_version: int | None
    access_token: str = field(repr=False)
    webhook_secret: str | None = field(repr=False)
    source: str

    @property
    def is_legacy(self):
        return self.source == "legacy_environment"


def _row_value(row, key):
    try:
        return row[key]
    except (KeyError, TypeError):
        return getattr(row, key)


def _bytes(value):
    return bytes(value) if isinstance(value, memoryview) else value


class PaymentProviderAccountService:
    """Resolve credentials and perform audited account state transitions."""

    def __init__(self, db, *, feature_enabled=False, environ=None):
        self.db = db
        self.feature_enabled = feature_enabled is True
        self.environ = os.environ if environ is None else environ

    @classmethod
    def from_config(cls, db, config):
        """Build a resolver from application config without Flask secrets."""
        keys = (
            LEGACY_ACCESS_TOKEN,
            LEGACY_WEBHOOK_SECRET,
            "PAYMENT_CREDENTIALS_ENCRYPTION_KEY",
            "PAYMENT_CREDENTIALS_ENCRYPTION_KEY_ID",
        )
        environ = {key: config.get(key) for key in keys if config.get(key) is not None}
        return cls(
            db,
            feature_enabled=config.get("MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED", False),
            environ=environ,
        )

    def resolve_for_new_charge(self):
        """Resolve the only account allowed to receive a new charge."""
        row = self.db.execute(
            """SELECT * FROM payment_provider_accounts
               WHERE provider=? AND status='active'""",
            (PROVIDER,),
        ).fetchone()
        if row is None:
            activated_before = self.db.execute(
                """SELECT 1 FROM payment_provider_audit
                   WHERE provider=? AND action='activate' AND success=TRUE LIMIT 1""",
                (PROVIDER,),
            ).fetchone()
            if activated_before:
                raise PaymentProviderConfigurationError(
                    "A gestão de contas já foi ativada e não há conta recebedora ativa."
                )
            return self._legacy_credentials()
        if not self.feature_enabled:
            raise PaymentProviderConfigurationError(
                "Existe uma conta gerenciada ativa, mas a funcionalidade está desabilitada."
            )
        return self._managed_credentials(row)

    def resolve_for_existing_charge(self, provider_account_id):
        """Resolve the immutable receiver association of an existing charge."""
        if provider_account_id is None:
            return self._legacy_credentials()
        row = self.db.execute(
            "SELECT * FROM payment_provider_accounts WHERE id=? AND provider=?",
            (provider_account_id, PROVIDER),
        ).fetchone()
        if row is None:
            raise PaymentProviderConfigurationError(
                "A conta recebedora vinculada à cobrança não existe."
            )
        return self._managed_credentials(row)

    def bind_new_charge(self, entity, entity_id):
        """Select and persist a receiver atomically before provider I/O."""
        tables = {
            "sale": "sales",
            "credit_topup": "bar_credit_topups",
            "bar_installment_attempt": "bar_installment_payment_attempts",
            "sports_installment_attempt": "sports_installment_payment_attempts",
            "membership_pix_charge": "membership_pix_charges",
        }
        table = tables.get(entity)
        if table is None:
            raise ValueError("Entidade financeira desconhecida.")
        with self._transaction():
            self._lock_provider()
            suffix = " FOR UPDATE" if self.db.is_postgres else ""
            charge = self.db.execute(
                f"SELECT id,provider_account_id FROM {table} WHERE id=?" + suffix,
                (entity_id,),
            ).fetchone()
            if charge is None:
                raise PaymentProviderConfigurationError(
                    "A intencao financeira nao existe."
                )
            bound_account_id = _row_value(charge, "provider_account_id")
            if bound_account_id is not None:
                return self.resolve_for_existing_charge(bound_account_id)
            resolved = self.resolve_for_new_charge()
            if entity == "membership_pix_charge" and resolved.account_id is None:
                raise PaymentProviderConfigurationError(
                    "Mensalidades exigem uma conta Mercado Pago gerenciada ativa."
                )
            self.db.execute(
                f"UPDATE {table} SET provider_account_id=? WHERE id=? "
                "AND provider_account_id IS NULL",
                (resolved.account_id, entity_id),
            )
            return resolved

    def record_administrative_attempt(
        self,
        *,
        actor_user_id,
        operation,
        success,
        account_id=None,
        request_id="",
        source_ip="",
    ):
        """Audit a UI authorization or blocked-operation decision safely."""
        allowed = {
            "reauthenticate",
            "transfer_permission",
            "activate_blocked",
            "unauthorized_access",
            "disable_account",
            "registration_rejected",
            "webhook_admin_start",
            "webhook_admin_recover",
            "webhook_admin_close",
            "webhook_admin_pix",
            "webhook_admin_activate",
            "webhook_admin_static_pix",
        }
        if operation not in allowed:
            raise ValueError("Operação administrativa desconhecida.")
        with self._transaction():
            self._audit(
                account_id,
                "change_attempt",
                success,
                actor_user_id,
                request_id=request_id,
                source_ip=source_ip,
                details={"operation": operation},
            )

    def create_account(
        self,
        *,
        display_name,
        access_token,
        webhook_secret,
        actor_user_id,
        request_id="",
        source_ip="",
    ):
        """Create a validating account and its first encrypted credential."""
        self._require_enabled()
        name = str(display_name or "").strip()
        if not name:
            raise PaymentProviderAccountStateError("Nome da conta obrigatório.")
        cipher = self._cipher()
        with self._transaction():
            cursor = self.db.execute(
                """INSERT INTO payment_provider_accounts
                   (provider,display_name,status,credential_source,created_by)
                   VALUES(?,?,'validating','encrypted_database',?)""",
                (PROVIDER, name, actor_user_id),
            )
            account_id = cursor.lastrowid
            try:
                token = cipher.encrypt(
                    access_token,
                    provider=PROVIDER,
                    account_id=account_id,
                    credential_version=1,
                    secret_kind="access_token",
                )
                webhook = cipher.encrypt(
                    webhook_secret,
                    provider=PROVIDER,
                    account_id=account_id,
                    credential_version=1,
                    secret_kind="webhook_secret",
                )
            except CredentialEncryptionError as exc:
                raise PaymentProviderConfigurationError(
                    "As credenciais fornecidas não puderam ser protegidas."
                ) from exc
            self.db.execute(
                """INSERT INTO payment_provider_credentials
                   (account_id,version,access_token_ciphertext,access_token_nonce,
                    webhook_secret_ciphertext,webhook_secret_nonce,algorithm,
                    encryption_key_id,created_by)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    account_id,
                    1,
                    token.ciphertext,
                    token.nonce,
                    webhook.ciphertext,
                    webhook.nonce,
                    token.algorithm,
                    token.key_id,
                    actor_user_id,
                ),
            )
            self._audit(
                account_id,
                "create",
                True,
                actor_user_id,
                request_id=request_id,
                source_ip=source_ip,
                details={"credential_version": 1},
            )
        return account_id

    def record_identity_validation(
        self,
        account_id,
        *,
        actor_user_id,
        success,
        provider_user_id=None,
        provider_email_masked="",
        request_id="",
        source_ip="",
    ):
        """Record receiver identity validation without storing secret data."""
        self._require_enabled()
        with self._transaction():
            self._lock_provider()
            account = self._locked_account(account_id)
            if _row_value(account, "status") in {"active", "historical", "disabled"}:
                raise PaymentProviderAccountStateError(
                    "O estado atual da conta não permite nova validação."
                )
            if success:
                if not str(provider_user_id or "").strip():
                    raise PaymentProviderAccountStateError(
                        "A identidade do recebedor é obrigatória."
                    )
                provider_user_id = str(provider_user_id).strip()

                duplicate = self.db.execute(
                    """SELECT id FROM payment_provider_accounts
                       WHERE provider=?
                         AND provider_user_id=?
                         AND id<>?
                         AND status IN (
                             'validated','active','historical'
                         )
                       LIMIT 1""",
                    (PROVIDER, provider_user_id, account_id),
                ).fetchone()

                if duplicate is not None:
                    raise PaymentProviderAccountStateError(
                        "Esta conta Mercado Pago ja esta cadastrada. "
                        "Utilize o cadastro existente ou exclua "
                        "o cadastro anterior, quando permitido."
                    )

                self.db.execute(
                    """UPDATE payment_provider_accounts
                       SET provider_user_id=?,provider_email_masked=?,
                           status='validated',identity_verified_at=CURRENT_TIMESTAMP,
                           validated_by=?,last_validation_error='',
                           updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                    (
                        str(provider_user_id),
                        str(provider_email_masked or ""),
                        actor_user_id,
                        account_id,
                    ),
                )
                action = "validate"
            else:
                # Provider responses may contain request headers or credential
                # fragments. Persist only a stable, non-sensitive category.
                safe_error = "identity_validation_failed"
                self.db.execute(
                    """UPDATE payment_provider_accounts
                       SET status='validation_failed',last_validation_error=?,
                           updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                    (safe_error, account_id),
                )
                action = "validation_failed"
            self._audit(
                account_id,
                action,
                success,
                actor_user_id,
                request_id=request_id,
                source_ip=source_ip,
            )

    def record_webhook_verification(
        self, account_id, *, actor_user_id, success, request_id="", source_ip=""
    ):
        self._require_enabled()
        self._record_readiness(
            account_id,
            column="webhook_verified_at",
            action="webhook_verify",
            actor_user_id=actor_user_id,
            success=success,
            request_id=request_id,
            source_ip=source_ip,
        )

    def record_operational_test(
        self, account_id, *, actor_user_id, success, request_id="", source_ip=""
    ):
        self._require_enabled()
        self._record_readiness(
            account_id,
            column="operational_tested_at",
            action="operational_test",
            actor_user_id=actor_user_id,
            success=success,
            request_id=request_id,
            source_ip=source_ip,
        )

    def assert_no_pending_webhook_verification(
        self, *, account_id=None, actor_user_id=None
    ):
        """Require provider lock before checking unresolved sessions."""

        if account_id is None and actor_user_id is None:
            raise ValueError("Informe o escopo da verificacao.")

        if self.db.is_postgres:
            schema = self.db.execute(
                "SELECT to_regclass(?) AS relation",
                ("public.payment_provider_webhook_verifications",),
            ).fetchone()

            available = bool(schema and schema["relation"])

        else:
            available = self.db.execute(
                """SELECT 1 FROM sqlite_master
                   WHERE type='table' AND name=?""",
                ("payment_provider_webhook_verifications",),
            ).fetchone() is not None

        if not available:
            return

        clauses = [
            "status='pending'",
            """(
                expires_at>CURRENT_TIMESTAMP
                OR payer_email IS NOT NULL
                OR provider_order_id IS NOT NULL
            )""",
        ]

        params = []

        if account_id is not None:
            clauses.append("account_id=?")
            params.append(account_id)

        if actor_user_id is not None:
            clauses.append("requested_by=?")
            params.append(actor_user_id)

        pending = self.db.execute(
            "SELECT id FROM payment_provider_webhook_verifications "
            "WHERE " + " AND ".join(clauses) + " LIMIT 1",
            tuple(params),
        ).fetchone()

        if pending is not None:
            raise PaymentProviderAccountStateError(
                "Existe uma verificacao administrativa nao resolvida."
            )

    def disable_account(
        self, account_id, *, actor_user_id,
        request_id="", source_ip=""
    ):
        """Logically delete an unused receiver account."""
        self._require_enabled()

        with self._transaction():
            self._lock_provider()
            account = self._locked_account(account_id)
            status = _row_value(account, "status")

            allowed_statuses = {
                "validating",
                "validated",
                "validation_failed",
            }

            if status not in allowed_statuses:
                raise PaymentProviderAccountStateError(
                    "O estado atual da conta nao permite exclusao."
                )

            if _row_value(account, "activated_at") is not None:
                raise PaymentProviderAccountStateError(
                    "Uma conta anteriormente ativa nao pode ser excluida."
                )

            self.assert_no_pending_webhook_verification(
                account_id=account_id,
            )

            financial_tables = (
                "sales",
                "bar_credit_topups",
                "bar_installment_payment_attempts",
                "sports_installment_payment_attempts",
                "membership_pix_charges",
            )

            for table in financial_tables:
                if (
                    not self.db.is_postgres
                    and table == "bar_installment_payment_attempts"
                ):
                    exists = self.db.execute(
                        "SELECT 1 FROM sqlite_master "
                        "WHERE type='table' AND name=?",
                        (table,),
                    ).fetchone()

                    if exists is None:
                        continue

                linked = self.db.execute(
                    f"SELECT 1 FROM {table} "
                    "WHERE provider_account_id=? LIMIT 1",
                    (account_id,),
                ).fetchone()

                if linked is not None:
                    raise PaymentProviderAccountStateError(
                        "A conta possui vinculos financeiros "
                        "e nao pode ser excluida."
                    )

            self.db.execute(
                """UPDATE payment_provider_accounts
                   SET status='disabled',
                       deactivated_at=CURRENT_TIMESTAMP,
                       deactivated_by=?,
                       updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND provider=?""",
                (actor_user_id, account_id, PROVIDER),
            )

            self._audit(
                account_id,
                "deactivate",
                True,
                actor_user_id,
                request_id=request_id,
                source_ip=source_ip,
                details={
                    "operation": "soft_delete",
                    "previous_status": status,
                },
            )

    def activate_account(
        self, account_id, *, actor_user_id, request_id="", source_ip=""
    ):
        """Atomically replace the active receiver after all readiness checks."""
        self._require_enabled()
        try:
            self._activate_account(
                account_id,
                actor_user_id=actor_user_id,
                request_id=request_id,
                source_ip=source_ip,
            )
        except PaymentProviderAccountError:
            self._audit_activation_attempt(
                account_id,
                actor_user_id=actor_user_id,
                request_id=request_id,
                source_ip=source_ip,
            )
            raise

    def _activate_account(
        self, account_id, *, actor_user_id, request_id="", source_ip=""
    ):
        with self._transaction():
            self._lock_provider()
            target = self._locked_account(account_id)
            if _row_value(target, "status") != "validated":
                raise PaymentProviderAccountStateError(
                    "Somente uma conta validada pode ser ativada."
                )
            required = (
                "identity_verified_at",
                "webhook_verified_at",
                "operational_tested_at",
            )
            if any(_row_value(target, field) is None for field in required):
                raise PaymentProviderAccountStateError(
                    "A conta ainda não concluiu todas as verificações."
                )
            # Decryption is part of activation, so unusable credentials cannot
            # replace a working receiver.
            self._managed_credentials(target)
            active = self.db.execute(
                """SELECT id FROM payment_provider_accounts
                   WHERE provider=? AND status='active' AND id<>?""",
                (PROVIDER, account_id),
            ).fetchall()
            for row in active:
                old_id = _row_value(row, "id")
                self.db.execute(
                    """UPDATE payment_provider_accounts
                       SET status='historical',deactivated_at=CURRENT_TIMESTAMP,
                           deactivated_by=?,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                    (actor_user_id, old_id),
                )
                self._audit(
                    old_id,
                    "deactivate",
                    True,
                    actor_user_id,
                    request_id=request_id,
                    source_ip=source_ip,
                    details={"replaced_by_account_id": account_id},
                )
            self.db.execute(
                """UPDATE payment_provider_accounts
                   SET status='active',activated_at=CURRENT_TIMESTAMP,
                       activated_by=?,updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                (actor_user_id, account_id),
            )
            self._audit(
                account_id,
                "activate",
                True,
                actor_user_id,
                request_id=request_id,
                source_ip=source_ip,
            )

    def _audit_activation_attempt(
        self, account_id, *, actor_user_id, request_id, source_ip
    ):
        with self._transaction():
            row = self.db.execute(
                "SELECT id FROM payment_provider_accounts WHERE id=? AND provider=?",
                (account_id, PROVIDER),
            ).fetchone()
            audited_account_id = _row_value(row, "id") if row is not None else None
            self._audit(
                audited_account_id,
                "change_attempt",
                False,
                actor_user_id,
                request_id=request_id,
                source_ip=source_ip,
                details={"operation": "activate"},
            )

    def _legacy_credentials(self):
        token = self.environ.get(LEGACY_ACCESS_TOKEN)
        if not isinstance(token, str) or not token:
            raise PaymentProviderConfigurationError(
                "A credencial legada do Mercado Pago não está configurada."
            )
        webhook = self.environ.get(LEGACY_WEBHOOK_SECRET)
        return ResolvedPaymentProvider(
            PROVIDER, None, None, token, webhook or None, "legacy_environment"
        )

    def _require_enabled(self):
        if not self.feature_enabled:
            raise PaymentProviderAccountStateError(
                "A gestão de contas de pagamento está desabilitada."
            )

    def _managed_credentials(self, account):
        account_id = int(_row_value(account, "id"))
        credential = self.db.execute(
            """SELECT * FROM payment_provider_credentials
               WHERE account_id=? AND retired_at IS NULL""",
            (account_id,),
        ).fetchone()
        if credential is None:
            raise PaymentProviderConfigurationError(
                "A conta recebedora selecionada não possui credencial utilizável."
            )
        try:
            cipher = self._cipher()
            version = int(_row_value(credential, "version"))
            common = {
                "provider": PROVIDER,
                "account_id": account_id,
                "credential_version": version,
            }
            token = cipher.decrypt(
                EncryptedSecret(
                    _bytes(_row_value(credential, "access_token_ciphertext")),
                    _bytes(_row_value(credential, "access_token_nonce")),
                    _row_value(credential, "algorithm"),
                    _row_value(credential, "encryption_key_id"),
                ),
                secret_kind="access_token",
                **common,
            )
            webhook = cipher.decrypt(
                EncryptedSecret(
                    _bytes(_row_value(credential, "webhook_secret_ciphertext")),
                    _bytes(_row_value(credential, "webhook_secret_nonce")),
                    _row_value(credential, "algorithm"),
                    _row_value(credential, "encryption_key_id"),
                ),
                secret_kind="webhook_secret",
                **common,
            )
        except (CredentialEncryptionError, TypeError, ValueError) as exc:
            raise PaymentProviderConfigurationError(
                "A credencial da conta recebedora não pôde ser validada."
            ) from exc
        return ResolvedPaymentProvider(
            PROVIDER, account_id, version, token, webhook, "managed_account"
        )

    def _cipher(self):
        try:
            return PaymentCredentialCipher.from_environment(self.environ)
        except CredentialEncryptionError as exc:
            raise PaymentProviderConfigurationError(
                "A chave dedicada das credenciais de pagamento não está disponível."
            ) from exc

    def _record_readiness(
        self,
        account_id,
        *,
        column,
        action,
        actor_user_id,
        success,
        request_id,
        source_ip,
    ):
        with self._transaction():
            account = self._locked_account(account_id)
            if _row_value(account, "status") != "validated":
                raise PaymentProviderAccountStateError(
                    "A conta precisa estar validada."
                )
            value = "CURRENT_TIMESTAMP" if success else "NULL"
            self.db.execute(
                f"UPDATE payment_provider_accounts SET {column}={value}, "
                "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (account_id,),
            )
            self._audit(
                account_id,
                action,
                success,
                actor_user_id,
                request_id=request_id,
                source_ip=source_ip,
            )

    def _locked_account(self, account_id):
        suffix = " FOR UPDATE" if self.db.is_postgres else ""
        row = self.db.execute(
            "SELECT * FROM payment_provider_accounts WHERE id=? AND provider=?" + suffix,
            (account_id, PROVIDER),
        ).fetchone()
        if row is None:
            raise PaymentProviderAccountStateError("Conta recebedora inexistente.")
        return row

    def _lock_provider(self):
        if self.db.is_postgres:
            self.db.execute(
                "SELECT pg_advisory_xact_lock(hashtext(?))",
                (f"payment-provider:{PROVIDER}",),
            )

    def _audit(
        self,
        account_id,
        action,
        success,
        actor_user_id,
        *,
        request_id="",
        source_ip="",
        details=None,
    ):
        self.db.execute(
            """INSERT INTO payment_provider_audit
               (account_id,provider,action,success,actor_user_id,request_id,
                source_ip,details_json) VALUES(?,?,?,?,?,?,?,?)""",
            (
                account_id,
                PROVIDER,
                action,
                bool(success),
                actor_user_id,
                str(request_id or "")[:200],
                str(source_ip or "")[:80],
                json.dumps(details or {}, separators=(",", ":"), sort_keys=True),
            ),
        )

    @contextmanager
    def _transaction(self):
        nested = self._connection_in_transaction()
        savepoint = "payment_provider_accounts_service"
        if nested:
            self.db.execute(f"SAVEPOINT {savepoint}")
        elif self.db.is_postgres:
            self.db.execute("BEGIN")
        else:
            self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except Exception:
            if nested:
                self.db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                self.db.execute(f"RELEASE SAVEPOINT {savepoint}")
            else:
                self.db.rollback()
            raise
        else:
            if nested:
                self.db.execute(f"RELEASE SAVEPOINT {savepoint}")
            else:
                self.db.commit()

    def _connection_in_transaction(self):
        sqlite_state = getattr(self.db.conn, "in_transaction", None)
        if sqlite_state is not None:
            return bool(sqlite_state)
        status_getter = getattr(self.db.conn, "get_transaction_status", None)
        if status_getter is not None:
            # psycopg2 TRANSACTION_STATUS_IDLE is zero.
            return int(status_getter()) != 0
        info = getattr(self.db.conn, "info", None)
        status = getattr(info, "transaction_status", 0)
        return int(status) != 0
