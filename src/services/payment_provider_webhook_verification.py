"""Administrative Mercado Pago webhook verification sessions."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from src.services.mercadopago_webhook import (
    TABLES,
    _matches,
)

from src.services.user_permissions import (
    PAYMENT_PROVIDER_ACCOUNTS_ADMIN,
    has_permission,
)


from src.services.payment_provider_accounts import (
    PaymentProviderAccountService,
    PaymentProviderAccountStateError,
)



from src.services.mercadopago import (
    validate_webhook_signature,
    get_order,
    get_current_user,
)


SIGNATURE_MAX_AGE_SECONDS = 300


def validate_verification_signature(
    x_signature,
    x_request_id,
    data_id,
    secret,
    *,
    now=None,
):
    """Authenticate a recent administrative webhook notification."""

    if not all(
        isinstance(value, str) and value.strip()
        for value in (
            x_signature,
            x_request_id,
            data_id,
            secret,
        )
    ):
        return False

    parts = {}

    for part in x_signature.split(","):
        key, separator, value = part.strip().partition("=")

        if not separator or not key or key in parts:
            return False

        parts[key] = value

    timestamp = parts.get("ts", "")
    signature = parts.get("v1", "")

    if not timestamp.isascii() or not timestamp.isdigit():
        return False

    if (
        len(signature) != 64
        or not signature.isascii()
        or any(
            char not in "0123456789abcdefABCDEF"
            for char in signature
        )
    ):
        return False

    if len(timestamp) == 13:
        timestamp_seconds = int(timestamp) / 1000
    elif len(timestamp) == 10:
        timestamp_seconds = int(timestamp)
    else:
        return False

    now = now or datetime.now(timezone.utc)

    age = now.timestamp() - timestamp_seconds

    if abs(age) > SIGNATURE_MAX_AGE_SECONDS:
        return False

    return validate_webhook_signature(
        x_signature,
        x_request_id,
        data_id,
        secret,
    )


class WebhookVerificationSignatureError(
    PaymentProviderAccountStateError
):
    """Invalid or expired administrative webhook signature."""


class PaymentProviderWebhookVerificationService:
    """Manage isolated administrative verification sessions."""

    SESSION_DURATION_MINUTES = 15

    def __init__(self, account_service):
        self.accounts = account_service
        self.db = account_service.db

    @classmethod
    def from_config(cls, db, config):
        return cls(
            PaymentProviderAccountService.from_config(db, config)
        )

    def _require_authorized_actor(self, actor_user_id):
        actor = self.db.execute(
            """SELECT id FROM users
               WHERE id=? AND active=1 AND role='manager'""",
            (actor_user_id,),
        ).fetchone()

        if actor is None or not has_permission(
            self.db,
            actor_user_id,
            PAYMENT_PROVIDER_ACCOUNTS_ADMIN,
        ):
            raise PaymentProviderAccountStateError(
                "Usuario sem autorizacao para verificar o Webhook."
            )

    def _current_credential(self, account_id):
        credential = self.db.execute(
            """SELECT id,version
               FROM payment_provider_credentials
               WHERE account_id=?
                 AND retired_at IS NULL""",
            (account_id,),
        ).fetchone()

        if credential is None:
            raise PaymentProviderAccountStateError(
                "Conta sem credencial vigente."
            )

        return credential

    def _expire_pending(self, account_id):
        self.db.execute(
            """UPDATE payment_provider_webhook_verifications
               SET status='expired'
               WHERE account_id=?
                 AND status='pending'
                 AND expires_at<=CURRENT_TIMESTAMP
                     AND payer_email IS NULL
                     AND provider_order_id IS NULL""",
            (account_id,),
        )

    def start_verification(
        self,
        account_id,
        *,
        actor_user_id,
        request_id="",
        source_ip="",
        previous_terminal_id=None,
    ):
        """Create an isolated, short-lived verification session."""

        self.accounts._require_enabled()

        with self.accounts._transaction():
            self.accounts._lock_provider()

            self._require_authorized_actor(actor_user_id)

            account = self.accounts._locked_account(account_id)

            if account["status"] != "validated":
                raise PaymentProviderAccountStateError(
                    "Somente contas validadas podem verificar o Webhook."
                )

            if (
                not account["identity_verified_at"]
                or not account["provider_user_id"]
            ):
                raise PaymentProviderAccountStateError(
                    "Identidade recebedora ainda nao validada."
                )

            if account["webhook_verified_at"] is not None:
                latest = self.db.execute(
                    """SELECT id,status FROM payment_provider_webhook_verifications
                       WHERE account_id=? ORDER BY id DESC LIMIT 1""", (account_id,)
                ).fetchone()
                if (previous_terminal_id is None or latest is None
                    or latest["id"] != previous_terminal_id
                    or latest["status"] not in ("verified", "expired", "canceled")
                    or account["operational_tested_at"]):
                    raise PaymentProviderAccountStateError("Webhook ja verificado.")
            elif previous_terminal_id is not None:
                raise PaymentProviderAccountStateError(
                    "Webhook ja verificado."
                )

            credential = self._current_credential(account_id)

            resolved = self.accounts._managed_credentials(account)

            if resolved.credential_version != credential["version"]:
                raise PaymentProviderAccountStateError(
                    "A credencial vigente foi alterada."
                )

            self._expire_pending(account_id)

            pending = self.db.execute(
                """SELECT id
                   FROM payment_provider_webhook_verifications
                   WHERE account_id=?
                     AND status='pending'""",
                (account_id,),
            ).fetchone()

            if pending is not None:
                raise PaymentProviderAccountStateError(
                    "Ja existe uma verificacao em andamento."
                )

            now = datetime.now(timezone.utc)

            expires = now + timedelta(
                minutes=self.SESSION_DURATION_MINUTES
            )

            created_at = now.strftime("%Y-%m-%d %H:%M:%S")
            expires_at = expires.strftime("%Y-%m-%d %H:%M:%S")

            if self.db.is_postgres:
                created_at = now
                expires_at = expires

            external_reference = "gpcta-verify-" + uuid4().hex

            self.db.execute(
                """INSERT INTO payment_provider_webhook_verifications
                   (
                       account_id,
                       credential_id,
                       requested_by,
                       status,
                       created_at,
                       expires_at,
                       external_reference
                   )
                   VALUES(?,?,?,'pending',?,?,?)""",
                (
                    account_id,
                    credential["id"],
                    actor_user_id,
                    created_at,
                    expires_at,
                    external_reference,
                ),
            )

            session = self.db.execute(
                """SELECT id,account_id,credential_id,
                          requested_by,status,created_at,
                          expires_at,external_reference
                   FROM payment_provider_webhook_verifications
                   WHERE external_reference=?""",
                (external_reference,),
            ).fetchone()

            self.accounts._audit(
                account_id,
                "change_attempt",
                True,
                actor_user_id,
                request_id=request_id,
                source_ip=source_ip,
                details={
                    "operation": "webhook_verification_started",
                    "verification_id": session["id"],
                    "credential_version": credential["version"],
                },
            )

            return dict(session)


    def operational_pix(self, account_id, *, actor_user_id, payer_email="", request_id="", source_ip=""):
        """Inspect the latest verified order; never replace an uncertain payment."""
        from decimal import Decimal
        self.accounts._require_enabled()
        def load():
            self._require_authorized_actor(actor_user_id)
            account = self.accounts._locked_account(account_id)
            if (account["status"] != "validated" or not account["identity_verified_at"]
                or not account["webhook_verified_at"] or account["operational_tested_at"]):
                raise PaymentProviderAccountStateError("Conta indisponivel para teste.")
            row = self.db.execute(
                """SELECT * FROM payment_provider_webhook_verifications
                   WHERE account_id=? ORDER BY id DESC LIMIT 1""", (account_id,)
            ).fetchone()
            if not row or row["status"] not in ("verified", "expired", "canceled") or not row["provider_order_id"]:
                raise PaymentProviderAccountStateError("Aguarde ou recupere a verificacao pendente.")
            credential = self._current_credential(account_id)
            resolved = self.accounts._managed_credentials(account)
            if credential["id"] != row["credential_id"] or credential["version"] != resolved.credential_version:
                raise PaymentProviderAccountStateError("Credencial alterada.")
            return dict(row), str(account["provider_user_id"]), resolved
        with self.accounts._transaction():
            self.accounts._lock_provider()
            session, receiver_id, resolved = load()
        if str(get_current_user(resolved.access_token).get("id") or "") != receiver_id:
            raise PaymentProviderAccountStateError("Recebedor divergente.")
        order = get_order(resolved.access_token, session["provider_order_id"])
        self._validate_pix_order(order)
        if (str(order.get("id")) != str(session["provider_order_id"])
            or order.get("external_reference") != session["external_reference"]
            or order.get("type") != "online" or order.get("currency_id") not in (None, "BRL")):
            raise PaymentProviderAccountStateError("Order divergente.")
        payment = order["transactions"]["payments"][0]
        status = order.get("status")
        paid = str(order.get("total_paid_amount", ""))
        with self.accounts._transaction():
            self.accounts._lock_provider()
            current, current_receiver, current_resolved = load()
            if (current != session or current_receiver != receiver_id
                or current_resolved.credential_version != resolved.credential_version):
                raise PaymentProviderAccountStateError("Tentativa alterada.")
            self._assert_no_financial_links(order)
            if (status == "processed" and payment.get("status") == "processed"
                and order.get("status_detail") == "accredited"
                and payment.get("status_detail") == "accredited"
                and paid in ("1", "1.0", "1.00") and payment.get("id")):
                self.accounts.record_operational_test(account_id, actor_user_id=actor_user_id,
                    success=True, request_id=request_id, source_ip=source_ip)
                return {"approved": True}
        if status in ("expired", "canceled") and paid in ("0", "0.0", "0.00"):
            email = str(payer_email or "").strip()
            if not email or len(email)>254 or email.count("@")!=1 or any(c.isspace() for c in email):
                raise PaymentProviderAccountStateError("Informe email valido para nova tentativa.")
            replacement = self.start_verification(account_id, actor_user_id=actor_user_id,
                request_id=request_id, source_ip=source_ip, previous_terminal_id=session["id"])
            self.create_verification_order(replacement["id"], actor_user_id=actor_user_id, payer_email=email)
            return {"waiting": True}
        if status not in ("created", "action_required") or paid not in ("0", "0.0", "0.00"):
            raise PaymentProviderAccountStateError("Situacao do pagamento inconclusiva.")
        method = payment["payment_method"]
        return {"code": str(method.get("qr_code") or ""), "order_id": session["provider_order_id"]}

    def _assert_no_financial_links(self, order):
        """Reject administrative orders linked to financial records."""

        identifiers = {
            "order_id": order.get("id"),
            "external_reference": order.get("external_reference"),
        }

        if _matches(self.db, **identifiers):
            raise PaymentProviderAccountStateError(
                "Order possui vinculo financeiro."
            )

        payments = (
            (order.get("transactions") or {}).get("payments")
            or []
        )

        for payment in payments:
            payment_id = payment.get("id")

            if payment_id and _matches(
                self.db,
                payment_id=payment_id,
            ):
                raise PaymentProviderAccountStateError(
                    "Pagamento possui vinculo financeiro."
                )

    def create_verification_order(
        self,
        session_id,
        *,
        actor_user_id,
        payer_email,
    ):
        """Create or recover an isolated administrative Pix order."""

        from src.services.mercadopago import create_pix_order

        self.accounts._require_enabled()

        payer_email = str(payer_email or "").strip()

        if (
            not payer_email
            or len(payer_email) > 254
            or payer_email.count("@") != 1
            or any(char.isspace() for char in payer_email)
        ):
            raise PaymentProviderAccountStateError(
                "Email do pagador invalido."
            )

        if self.accounts._connection_in_transaction():
            raise PaymentProviderAccountStateError(
                "Criacao da Order exige conexao sem transacao aberta."
            )

        with self.accounts._transaction():
            self.accounts._lock_provider()

            row = self.db.execute(
                """SELECT *
                   FROM payment_provider_webhook_verifications
                   WHERE id=?""",
                (session_id,),
            ).fetchone()

            if row is None:
                raise PaymentProviderAccountStateError(
                    "Sessao inexistente."
                )

            session = dict(row)

            if session["requested_by"] != actor_user_id:
                raise PaymentProviderAccountStateError(
                    "Gestor divergente da sessao."
                )

            account, resolved = self._validate_session(
                session
            )

            receiver_id = str(account["provider_user_id"])

            saved_email = session["payer_email"]

            if saved_email is None:
                self.db.execute(
                    """UPDATE payment_provider_webhook_verifications
                       SET payer_email=?
                       WHERE id=? AND payer_email IS NULL""",
                    (payer_email, session_id),
                )

            elif saved_email != payer_email:
                raise PaymentProviderAccountStateError(
                    "Utilize o mesmo email da tentativa original."
                )


        # No database transaction during external requests.

        receiver = get_current_user(
            resolved.access_token
        )

        if str(receiver.get("id") or "") != receiver_id:
            raise PaymentProviderAccountStateError(
                "Identidade recebedora divergente."
            )

        if session["provider_order_id"]:
            order = get_order(
                resolved.access_token,
                session["provider_order_id"],
            )

            if str(order.get("id") or "") != str(
                session["provider_order_id"]
            ):
                raise PaymentProviderAccountStateError(
                    "Identificador da Order divergente."
                )

        else:
            order = create_pix_order(
                resolved.access_token,
                session["external_reference"],
                100,
                session["external_reference"],
                payer_email,
            )

        self._validate_pix_order(order)

        return self.bind_created_order(
            session_id,
            order=order,
            actor_user_id=actor_user_id,
            credential_id=session["credential_id"],
        )

    def close_expired_verification(
        self,
        session_id,
        *,
        actor_user_id,
        request_id="",
        source_ip="",
        cancel_pending=False,
    ):
        """Close an expired session only after external confirmation."""

        self.accounts._require_enabled()

        if self.accounts._connection_in_transaction():
            raise PaymentProviderAccountStateError(
                "Encerramento exige conexao sem transacao aberta."
            )

        def load_session():
            row = self.db.execute(
                """SELECT *
                   FROM payment_provider_webhook_verifications
                   WHERE id=?
                     AND expires_at<=CURRENT_TIMESTAMP""",
                (session_id,),
            ).fetchone()

            if row is None:
                raise PaymentProviderAccountStateError(
                    "Sessao inexistente ou ainda vigente."
                )

            session = dict(row)

            if session["requested_by"] != actor_user_id:
                raise PaymentProviderAccountStateError(
                    "Gestor divergente da sessao."
                )

            if not session["provider_order_id"]:
                raise PaymentProviderAccountStateError(
                    "Order original ainda nao identificada."
                )

            account, resolved = self._validate_session(
                session,
                allow_expired=True,
            )

            return session, account, resolved

        with self.accounts._transaction():
            self.accounts._lock_provider()

            session, account, resolved = load_session()

            receiver_id = str(account["provider_user_id"])
            order_id = session["provider_order_id"]

        # External requests without database locks.

        receiver = get_current_user(resolved.access_token)

        if str(receiver.get("id") or "") != receiver_id:
            raise PaymentProviderAccountStateError(
                "Identidade recebedora divergente."
            )

        order = get_order(
            resolved.access_token,
            order_id,
        )

        self._validate_pix_order(order)

        if (
            str(order.get("id") or "") != order_id
            or order.get("external_reference")
            != session["external_reference"]
            or order.get("type") != "online"
            or order.get("currency_id") not in (None, "BRL")
        ):
            raise PaymentProviderAccountStateError(
                "Identidade externa da Order divergente."
            )

        status = order.get("status")

        if cancel_pending and status in ("created", "action_required"):
            with self.accounts._transaction():
                self.accounts._lock_provider()

                current, current_account, current_resolved = load_session()

                if (
                    current["provider_order_id"] != order_id
                    or current["external_reference"]
                    != session["external_reference"]
                    or current["credential_id"]
                    != session["credential_id"]
                    or str(current_account["provider_user_id"])
                    != receiver_id
                    or current_resolved.credential_version
                    != resolved.credential_version
                ):
                    raise PaymentProviderAccountStateError(
                        "Dados da sessao foram alterados."
                    )

                self._assert_no_financial_links(order)

            from src.services.mercadopago import cancel_order

            cancel_order(
                resolved.access_token,
                order_id,
                "cancel-" + session["external_reference"],
            )

            # Never assume cancellation from the POST response.
            order = get_order(
                resolved.access_token,
                order_id,
            )

            self._validate_pix_order(order)

            if (
                str(order.get("id") or "") != order_id
                or order.get("external_reference")
                != session["external_reference"]
                or order.get("type") != "online"
                or order.get("currency_id") not in (None, "BRL")
            ):
                raise PaymentProviderAccountStateError(
                    "Identidade externa da Order divergente."
                )

            status = order.get("status")


        if status not in ("canceled", "expired"):
            raise PaymentProviderAccountStateError(
                "Order ainda nao possui encerramento confirmado."
            )

        from decimal import Decimal, InvalidOperation

        try:
            paid = Decimal(str(order.get("total_paid_amount")))
        except (InvalidOperation, TypeError, ValueError):
            raise PaymentProviderAccountStateError(
                "Valor recebido nao confirmado."
            )

        if not paid.is_finite() or paid != Decimal("0"):
            raise PaymentProviderAccountStateError(
                "Order exige conciliacao administrativa."
            )

        with self.accounts._transaction():
            self.accounts._lock_provider()

            current, account, current_resolved = load_session()

            if (
                current["provider_order_id"] != order_id
                or current["external_reference"]
                != session["external_reference"]
                or current["credential_id"]
                != session["credential_id"]
                or str(account["provider_user_id"]) != receiver_id
                or current_resolved.credential_version
                != resolved.credential_version
            ):
                raise PaymentProviderAccountStateError(
                    "Dados da sessao foram alterados."
                )

            self._assert_no_financial_links(order)

            self.db.execute(
                """UPDATE payment_provider_webhook_verifications
                   SET status=?
                   WHERE id=? AND status='pending'""",
                (status, session_id),
            )

            self.accounts._audit(
                current["account_id"],
                "change_attempt",
                True,
                actor_user_id,
                request_id=request_id,
                source_ip=source_ip,
                details={
                    "operation": "webhook_verification_closed",
                    "verification_id": session_id,
                    "provider_order_id": order_id,
                    "provider_status": status,
                },
            )

            return self.find_by_order(order_id)

    def recover_verification_order(
        self,
        session_id,
        *,
        actor_user_id,
        order_id,
    ):
        """Recover an existing order without creating a new charge."""

        self.accounts._require_enabled()

        if (
            not isinstance(order_id, str)
            or not order_id
            or len(order_id) > 200
            or not order_id.isascii()
            or not all(
                char.isalnum() or char in "-_"
                for char in order_id
            )
        ):
            raise PaymentProviderAccountStateError(
                "Identificador da Order invalido."
            )

        if self.accounts._connection_in_transaction():
            raise PaymentProviderAccountStateError(
                "Recuperacao exige conexao sem transacao aberta."
            )

        with self.accounts._transaction():
            self.accounts._lock_provider()

            row = self.db.execute(
                """SELECT *
                   FROM payment_provider_webhook_verifications
                   WHERE id=?""",
                (session_id,),
            ).fetchone()

            if row is None:
                raise PaymentProviderAccountStateError(
                    "Sessao inexistente."
                )

            session = dict(row)

            if session["requested_by"] != actor_user_id:
                raise PaymentProviderAccountStateError(
                    "Gestor divergente da sessao."
                )

            if not session["payer_email"]:
                raise PaymentProviderAccountStateError(
                    "Sessao sem tentativa externa registrada."
                )

            if (
                session["provider_order_id"]
                and session["provider_order_id"] != order_id
            ):
                raise PaymentProviderAccountStateError(
                    "Sessao vinculada a outra Order."
                )

            account, resolved = self._validate_session(
                session,
                allow_expired=True,
            )

            receiver_id = str(account["provider_user_id"])

        receiver = get_current_user(resolved.access_token)

        if str(receiver.get("id") or "") != receiver_id:
            raise PaymentProviderAccountStateError(
                "Identidade recebedora divergente."
            )

        order = get_order(
            resolved.access_token,
            order_id,
        )

        if str(order.get("id") or "") != order_id:
            raise PaymentProviderAccountStateError(
                "Identificador da Order divergente."
            )

        self._validate_pix_order(order)

        return self.bind_created_order(
            session_id,
            order=order,
            actor_user_id=actor_user_id,
            credential_id=session["credential_id"],
            allow_expired=True,
        )

    def bind_created_order(
        self,
        session_id,
        *,
        order,
        actor_user_id,
        credential_id,
        allow_expired=False,
    ):
        """Bind an order returned by the controlled provider request."""

        self.accounts._require_enabled()

        order_id = str(order.get("id") or "").strip()

        if (
            not order_id
            or len(order_id) > 200
            or not order_id.isascii()
            or not all(
                char.isalnum() or char in "-_"
                for char in order_id
            )
        ):
            raise PaymentProviderAccountStateError(
                "Identificador da Order invalido."
            )

        with self.accounts._transaction():
            self.accounts._lock_provider()

            row = self.db.execute(
                """SELECT *
                   FROM payment_provider_webhook_verifications
                   WHERE id=?""",
                (session_id,),
            ).fetchone()

            if row is None:
                raise PaymentProviderAccountStateError(
                    "Sessao inexistente."
                )

            session = dict(row)

            if session["requested_by"] != actor_user_id:
                raise PaymentProviderAccountStateError(
                    "Gestor divergente da sessao."
                )

            if session["credential_id"] != credential_id:
                raise PaymentProviderAccountStateError(
                    "Credencial divergente da sessao."
                )

            self._validate_session(session, allow_expired=allow_expired)

            if (
                order.get("external_reference")
                != session["external_reference"]
            ):
                raise PaymentProviderAccountStateError(
                    "Referencia da Order divergente."
                )

            if order.get("type") != "online":
                raise PaymentProviderAccountStateError(
                    "Tipo da Order divergente."
                )

            if order.get("currency_id") not in (None, "BRL"):
                raise PaymentProviderAccountStateError(
                    "Moeda da Order divergente."
                )

            self._validate_pix_order(order)

            self._assert_no_financial_links(order)

            existing = session["provider_order_id"]

            if existing is not None:
                if existing == order_id:
                    return session

                raise PaymentProviderAccountStateError(
                    "Sessao ja vinculada a outra Order."
                )

            duplicate = self.find_by_order(order_id)

            if duplicate is not None:
                raise PaymentProviderAccountStateError(
                    "Order vinculada a outra sessao."
                )

            for _, table, order_column, payment_column in TABLES:
                if not self.db.is_postgres:
                    exists = self.db.execute(
                        """SELECT 1 FROM sqlite_master
                           WHERE type='table' AND name=?""",
                        (table,),
                    ).fetchone()

                    if exists is None:
                        if table == "bar_installment_payment_attempts":
                            continue

                        raise PaymentProviderAccountStateError(
                            "Estrutura financeira indisponivel."
                        )

                linked = self.db.execute(
                    f"""SELECT 1 FROM {table}
                        WHERE {order_column}=?
                           OR external_reference=?
                        LIMIT 1""",
                    (order_id, session["external_reference"]),
                ).fetchone()

                if linked is not None:
                    raise PaymentProviderAccountStateError(
                        "Order possui vinculo financeiro."
                    )

            self.db.execute(
                """UPDATE payment_provider_webhook_verifications
                   SET provider_order_id=?
                   WHERE id=?
                     AND status='pending'
                     AND provider_order_id IS NULL""",
                (order_id, session_id),
            )

            self.accounts._audit(
                session["account_id"],
                "change_attempt",
                True,
                actor_user_id,
                details={
                    "operation": "webhook_verification_order_bound",
                    "verification_id": session_id,
                    "provider_order_id": order_id,
                },
            )

            return self.find_by_order(order_id)

    def schema_available(self):
        """Check whether the administrative migration is installed."""

        if self.db.is_postgres:
            row = self.db.execute(
                "SELECT to_regclass(?) AS relation",
                ("public.payment_provider_webhook_verifications",),
            ).fetchone()

            return bool(row and row["relation"])

        row = self.db.execute(
            """SELECT 1 FROM sqlite_master
               WHERE type='table' AND name=?""",
            ("payment_provider_webhook_verifications",),
        ).fetchone()

        return row is not None

    def is_administrative_order(self, order_id):
        """Identify an explicitly bound administrative order."""

        if not isinstance(order_id, str):
            return False

        if not order_id or len(order_id) > 200:
            return False

        if not self.schema_available():
            return False

        return self.find_by_order(order_id) is not None

    def find_by_order(self, order_id):
        """Find an explicitly bound administrative order."""

        if not order_id:
            return None

        row = self.db.execute(
            """SELECT *
               FROM payment_provider_webhook_verifications
               WHERE provider_order_id=?""",
            (order_id,),
        ).fetchone()

        return dict(row) if row is not None else None

    def _validate_session(self, session, *, allow_expired=False):
        """Check session, account, actor and credential."""

        if session["status"] != "pending":
            raise PaymentProviderAccountStateError(
                "Sessao nao esta pendente."
            )

        valid = self.db.execute(
            """SELECT id
               FROM payment_provider_webhook_verifications
               WHERE id=?
                 AND status='pending'
                 AND expires_at>CURRENT_TIMESTAMP""",
            (session["id"],),
        ).fetchone()

        if valid is None and not allow_expired:
            raise PaymentProviderAccountStateError(
                "Sessao expirada."
            )

        self._require_authorized_actor(
            session["requested_by"]
        )

        account = self.accounts._locked_account(
            session["account_id"]
        )

        if (
            account["status"] != "validated"
            or not account["identity_verified_at"]
            or not account["provider_user_id"]
        ):
            raise PaymentProviderAccountStateError(
                "Conta indisponivel para verificacao."
            )

        credential = self._current_credential(
            session["account_id"]
        )

        if credential["id"] != session["credential_id"]:
            raise PaymentProviderAccountStateError(
                "Credencial da sessao foi alterada."
            )

        resolved = self.accounts._managed_credentials(account)

        if resolved.credential_version != credential["version"]:
            raise PaymentProviderAccountStateError(
                "Versao da credencial divergente."
            )

        return account, resolved

    def _acknowledge_verified_session(
        self,
        session,
        *,
        order_id,
        x_signature,
        x_request_id,
    ):
        """Authenticate a repeated notification without changing state."""

        account = self.accounts._locked_account(
            session["account_id"]
        )

        credential = self._current_credential(
            session["account_id"]
        )

        if credential["id"] != session["credential_id"]:
            raise PaymentProviderAccountStateError(
                "Credencial da verificacao foi alterada."
            )

        resolved = self.accounts._managed_credentials(
            account
        )

        if resolved.credential_version != credential["version"]:
            raise PaymentProviderAccountStateError(
                "Versao da credencial divergente."
            )

        if not validate_verification_signature(
            x_signature,
            x_request_id,
            order_id,
            resolved.webhook_secret,
        ):
            raise WebhookVerificationSignatureError(
                    "Assinatura invalida ou expirada."
                )

        return session

    @staticmethod
    def _validate_pix_order(order):
        """Validate the fixed administrative Pix amount and method."""

        from decimal import Decimal, InvalidOperation

        if not isinstance(order, dict):
            raise PaymentProviderAccountStateError(
                "Resposta da Order invalida."
            )

        try:
            amount = Decimal(str(order.get("total_amount")))
        except (InvalidOperation, ValueError, TypeError):
            raise PaymentProviderAccountStateError(
                "Valor da Order invalido."
            )

        if not amount.is_finite() or amount != Decimal("1.00"):
            raise PaymentProviderAccountStateError(
                "Valor da Order administrativa divergente."
            )

        transactions = order.get("transactions")

        if not isinstance(transactions, dict):
            raise PaymentProviderAccountStateError(
                "Transacoes da Order invalidas."
            )

        payments = transactions.get("payments")

        if not isinstance(payments, list) or len(payments) != 1:
            raise PaymentProviderAccountStateError(
                "A Order deve possuir um unico pagamento."
            )

        payment = payments[0]

        if not isinstance(payment, dict):
            raise PaymentProviderAccountStateError(
                "Pagamento da Order invalido."
            )

        method = payment.get("payment_method")

        if (
            not isinstance(method, dict)
            or method.get("id") != "pix"
            or method.get("type") != "bank_transfer"
        ):
            raise PaymentProviderAccountStateError(
                "Metodo de pagamento diferente de Pix."
            )

        try:
            payment_amount = Decimal(str(payment.get("amount")))
        except (InvalidOperation, ValueError, TypeError):
            raise PaymentProviderAccountStateError(
                "Valor do pagamento invalido."
            )

        if (
            not payment_amount.is_finite()
            or payment_amount != Decimal("1.00")
        ):
            raise PaymentProviderAccountStateError(
                "Valor do pagamento divergente."
            )

    def confirm_notification(
        self,
        *,
        order_id,
        x_signature,
        x_request_id,
        source_ip="",
    ):
        """Confirm an authenticated administrative notification."""

        self.accounts._require_enabled()

        if self.accounts._connection_in_transaction():
            raise PaymentProviderAccountStateError(
                "A confirmacao exige uma conexao sem transacao pendente."
            )


        with self.accounts._transaction():
            self.accounts._lock_provider()

            session = self.find_by_order(order_id)

            if session is None:
                raise PaymentProviderAccountStateError(
                    "Order administrativa desconhecida."
                )

            if session["status"] == "verified":
                return self._acknowledge_verified_session(
                    session,
                    order_id=order_id,
                    x_signature=x_signature,
                    x_request_id=x_request_id,
                )

            account, resolved = self._validate_session(
                session
            )

            receiver_id = str(account["provider_user_id"])

            if not validate_verification_signature(
                x_signature,
                x_request_id,
                order_id,
                resolved.webhook_secret,
            ):
                raise WebhookVerificationSignatureError(
                    "Assinatura invalida."
                )

        # External requests must not hold database locks.
        receiver = get_current_user(resolved.access_token)

        if str(receiver.get("id") or "") != receiver_id:
            raise PaymentProviderAccountStateError(
                "Identidade recebedora divergente."
            )

        order = get_order(
            resolved.access_token,
            order_id,
        )

        if str(order.get("id") or "") != order_id:
            raise PaymentProviderAccountStateError(
                "Identificador da Order divergente."
            )

        if (
            order.get("external_reference")
            != session["external_reference"]
        ):
            raise PaymentProviderAccountStateError(
                "Referencia da Order divergente."
            )

        if order.get("type") != "online":
            raise PaymentProviderAccountStateError(
                "Tipo da Order divergente."
            )

        if order.get("currency_id") not in (None, "BRL"):
            raise PaymentProviderAccountStateError(
                "Moeda da Order divergente."
            )

        self._validate_pix_order(order)

        with self.accounts._transaction():
            self.accounts._lock_provider()

            current = self.find_by_order(order_id)

            if current is None or current["id"] != session["id"]:
                raise PaymentProviderAccountStateError(
                    "Sessao foi alterada."
                )

            if current["status"] == "verified":
                return self._acknowledge_verified_session(
                    current,
                    order_id=order_id,
                    x_signature=x_signature,
                    x_request_id=x_request_id,
                )

            account, current_resolved = self._validate_session(
                current
            )

            if (
                str(account["provider_user_id"]) != receiver_id
                or current["external_reference"]
                    != session["external_reference"]
                or current["credential_id"]
                    != session["credential_id"]
                or current_resolved.credential_version
                    != resolved.credential_version
            ):
                raise PaymentProviderAccountStateError(
                    "Dados da verificacao foram alterados."
                )

            if not validate_verification_signature(
                x_signature,
                x_request_id,
                order_id,
                current_resolved.webhook_secret,
            ):
                raise WebhookVerificationSignatureError(
                    "Assinatura invalida ou expirada."
                )

            self._assert_no_financial_links(order)

            previous = self.db.execute(
                """SELECT id
                   FROM payment_provider_webhook_verifications
                   WHERE provider_request_id=?""",
                (x_request_id,),
            ).fetchone()

            if previous is not None:
                raise PaymentProviderAccountStateError(
                    "Notificacao ja utilizada."
                )

            self.db.execute(
                """UPDATE payment_provider_webhook_verifications
                   SET status='verified',
                       verified_at=CURRENT_TIMESTAMP,
                       provider_request_id=?
                   WHERE id=? AND status='pending'""",
                (x_request_id, current["id"]),
            )

            self.accounts.record_webhook_verification(
                current["account_id"],
                actor_user_id=current["requested_by"],
                success=True,
                request_id=x_request_id,
                source_ip=source_ip,
            )

            return self.find_by_order(order_id)
