"""Shared membership rules and Pix charge validation."""

import re
from datetime import date


MONTHLY_FEE_CENTS = 1500


def membership_start_month(player, year):
    """Return the first billable month, or None when unknown."""
    raw = (player["football_join_date"] or "").strip()
    try:
        joined = date.fromisoformat(
            raw + "-01" if len(raw) == 7 else raw[:10]
        )
    except (TypeError, ValueError):
        return None

    if joined.year > year:
        return None

    return joined.month if joined.year == year else 1


def available_membership_months(db, player_id, year, today):
    """Return unpaid and eligible months for the current year."""

    if type(player_id) is not int or player_id <= 0:
        raise ValueError("Peladeiro invalido.")

    if type(year) is not int or year != today.year:
        raise ValueError("Exercicio indisponivel para pagamento Pix.")

    player = db.execute(
        """SELECT id, name, email, active, membership_type,
                  football_join_date
           FROM players WHERE id=?""",
        (player_id,),
    ).fetchone()

    if not player:
        raise ValueError("Peladeiro nao encontrado.")

    if not player["active"]:
        raise ValueError("Peladeiro inativo.")

    if player["membership_type"] != "regular":
        raise ValueError("Peladeiro isento de mensalidades.")

    first_month = membership_start_month(player, year)

    if first_month is None:
        raise ValueError("Data de ingresso invalida ou nao informada.")

    raw = player["football_join_date"].strip()
    joined = date.fromisoformat(
        raw + "-01" if len(raw) == 7 else raw[:10]
    )

    if joined > today:
        raise ValueError("Data de ingresso futura.")

    paid_rows = db.execute(
        """SELECT month FROM membership_months
           WHERE player_id=? AND month LIKE ?""",
        (player_id, f"{year}-%"),
    ).fetchall()

    paid = {row["month"] for row in paid_rows}

    months = [
        f"{year}-{month:02d}"
        for month in range(first_month, 13)
        if f"{year}-{month:02d}" not in paid
    ]

    return months


def membership_due_summary(db, player_id, today):
    """Return current-year unpaid dues through the current month."""
    try:
        months = available_membership_months(
            db, player_id, today.year, today
        )
    except ValueError:
        return None

    cutoff = f"{today.year}-{today.month:02d}"
    due = [month for month in months if month <= cutoff]

    if not due:
        return None

    return {
        "months_count": len(due),
        "amount_cents": len(due) * MONTHLY_FEE_CENTS,
    }


def validate_membership_selection(db, player_id, months, today):
    """Validate selected months and calculate the amount server-side."""

    if not isinstance(months, (list, tuple)):
        raise ValueError("Selecao de mensalidades invalida.")

    if not 1 <= len(months) <= 12:
        raise ValueError("Selecione entre 1 e 12 mensalidades.")

    for month in months:
        if not isinstance(month, str) or not re.fullmatch(
            r"[0-9]{4}-(0[1-9]|1[0-2])", month
        ):
            raise ValueError("Competencia invalida.")

    if len(set(months)) != len(months):
        raise ValueError("Competencias duplicadas.")

    selected = sorted(months)

    available = set(
        available_membership_months(
            db, player_id, today.year, today
        )
    )

    if not set(selected).issubset(available):
        raise ValueError(
            "Uma ou mais mensalidades ja foram pagas "
            "ou nao estao disponiveis."
        )

    return {
        "player_id": player_id,
        "months": selected,
        "months_count": len(selected),
        "monthly_fee_cents": MONTHLY_FEE_CENTS,
        "amount_cents": len(selected) * MONTHLY_FEE_CENTS,
    }




def lock_membership_player(db, player_id):
    """Serialize membership operations for the same player."""
    if db.is_postgres:
        db.execute(
            "SELECT pg_advisory_xact_lock(hashtext(?))",
            (f"membership-pix:{player_id}",),
        )
    elif not db.conn.in_transaction:
        db.execute("BEGIN IMMEDIATE")


def ensure_membership_months_not_reserved(db, player_id, months):
    """Prevent manual settlement while a Pix charge is unresolved."""
    rows = db.execute(
        """SELECT month FROM membership_pix_charge_months
           WHERE player_id=? AND reserved=1""",
        (player_id,),
    ).fetchall()

    reserved = {row["month"] for row in rows}
    overlapping = sorted(reserved.intersection(months))

    if overlapping:
        raise ValueError(
            "Existem cobrancas Pix em aberto para: "
            + ", ".join(overlapping)
            + ". Concilie ou cancele as cobrancas antes "
            "de registrar o recebimento manual."
        )


def reserve_membership_pix_charge(
    db, player_id, months, today, *, origin="app"
):
    """Persist a charge intent before any external provider request."""

    from uuid import uuid4

    if origin not in {"app", "email", "admin"}:
        raise ValueError("Origem da cobranca invalida.")

    with db:
        lock_membership_player(db, player_id)

        selection = validate_membership_selection(
            db, player_id, months, today
        )

        if not db.execute(
            "SELECT 1 FROM finance_accounts WHERE id=1"
        ).fetchone():
            raise ValueError(
                "Livro-caixa financeiro nao inicializado."
            )

        player = db.execute(
            "SELECT email FROM players WHERE id=?",
            (player_id,),
        ).fetchone()

        email = (player["email"] or "").strip()

        if "@" not in email:
            raise ValueError(
                "Cadastre um e-mail valido para o peladeiro."
            )

        selected = set(selection["months"])

        review_rows = db.execute(
            """SELECT m.month
               FROM membership_pix_charge_months m
               JOIN membership_pix_charges c
                 ON c.id=m.charge_id
               WHERE m.player_id=?
                 AND c.status='requires_review'""",
            (player_id,),
        ).fetchall()

        if selected.intersection(
            row["month"] for row in review_rows
        ):
            raise ValueError(
                "Mensalidade em revisao financeira."
            )

        reserved = db.execute(
            """SELECT m.charge_id, m.month
               FROM membership_pix_charge_months m
               WHERE m.player_id=? AND m.reserved=1""",
            (player_id,),
        ).fetchall()

        overlapping = {
            row["charge_id"]
            for row in reserved
            if row["month"] in selected
        }

        if overlapping:
            if len(overlapping) == 1:
                charge_id = next(iter(overlapping))

                existing = {
                    row["month"]
                    for row in reserved
                    if row["charge_id"] == charge_id
                }

                if existing == selected:
                    charge = db.execute(
                        """SELECT * FROM membership_pix_charges
                           WHERE id=?""",
                        (charge_id,),
                    ).fetchone()

                    return dict(charge)

            raise ValueError(
                "Uma ou mais mensalidades possuem "
                "cobranca Pix em aberto."
            )

        reference = f"membership_{player_id}_{uuid4().hex}"
        key = str(uuid4())

        charge_id = db.execute(
            """INSERT INTO membership_pix_charges
               (player_id, amount_cents, months_count,
                external_reference, idempotency_key,
                payer_email, origin)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                player_id,
                selection["amount_cents"],
                selection["months_count"],
                reference,
                key,
                email,
                origin,
            ),
        ).lastrowid

        for month in selection["months"]:
            db.execute(
                """INSERT INTO membership_pix_charge_months
                   (charge_id, player_id, month, amount_cents)
                   VALUES (?, ?, ?, ?)""",
                (
                    charge_id,
                    player_id,
                    month,
                    MONTHLY_FEE_CENTS,
                ),
            )

        charge = db.execute(
            "SELECT * FROM membership_pix_charges WHERE id=?",
            (charge_id,),
        ).fetchone()

        return dict(charge)


def create_membership_pix_charge(
    db, config, player_id, months, today, *, origin="app"
):
    """Create a Pix order using the existing managed payment provider."""

    from decimal import Decimal
    from datetime import datetime, timedelta, timezone
    from src.services.payment_provider_accounts import (
        PaymentProviderAccountService,
    )
    from src.services.mercadopago import create_pix_order

    if config.get("MEMBERSHIP_PIX_ENABLED") is not True:
        raise ValueError("Pagamento Pix de mensalidades desabilitado.")

    charge = reserve_membership_pix_charge(
        db, player_id, months, today, origin=origin
    )

    charge_id = charge["id"]

    if charge["status"] != "creating":
        if charge["status"] == "pending" and charge["expires_at"]:
            expires_at = charge["expires_at"]

            if isinstance(expires_at, str):
                expires_at = datetime.fromisoformat(expires_at)

            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)

            if expires_at <= datetime.now(timezone.utc):
                raise RuntimeError(
                    "Pix vencido. Cobranca aguardando conciliacao."
                )

        return charge

    if charge["mercadopago_order_id"]:
        raise RuntimeError("Cobranca exige conciliacao.")

    provider_service = PaymentProviderAccountService.from_config(
        db, config
    )

    provider = provider_service.bind_new_charge(
        "membership_pix_charge", charge_id
    )

    if provider.account_id is None:
        raise RuntimeError("Conta recebedora gerenciada obrigatoria.")

    db.commit()

    with db:
        lock_membership_player(db, player_id)

        current = db.execute(
            "SELECT * FROM membership_pix_charges WHERE id=?",
            (charge_id,),
        ).fetchone()

        if current["status"] != "creating":
            return dict(current)

        if current["creation_attempted_at"]:
            raise RuntimeError(
                "Cobranca em processamento ou aguardando conciliacao."
            )

        db.execute(
            """UPDATE membership_pix_charges
               SET creation_attempted_at=CURRENT_TIMESTAMP,
                   updated_at=CURRENT_TIMESTAMP
               WHERE id=?""",
            (charge_id,),
        )

    email_charge = charge["origin"] == "email"

    duration = (
        timedelta(days=7)
        if email_charge
        else timedelta(minutes=30)
    )

    expiration_options = (
        {"expiration_time": "P7D"}
        if email_charge
        else {}
    )

    expires_at = (
        datetime.now(timezone.utc) + duration
    ).isoformat()

    try:
        order = create_pix_order(
            provider.access_token,
            charge["external_reference"],
            charge["amount_cents"],
            charge["idempotency_key"],
            charge["payer_email"],
            **expiration_options,
        )

        if order.get("external_reference") != charge["external_reference"]:
            raise ValueError("Referencia externa divergente.")

        expected = Decimal(charge["amount_cents"]) / Decimal(100)

        if Decimal(str(order.get("total_amount"))) != expected:
            raise ValueError("Valor da cobranca divergente.")

        order_id = str(order.get("id") or "")

        if not order_id:
            raise ValueError("Identificador da ordem ausente.")

        payments = order.get("transactions", {}).get("payments", [])

        if len(payments) != 1:
            raise ValueError("Resposta de pagamento inesperada.")

        payment = payments[0]

        if Decimal(str(payment.get("amount"))) != expected:
            raise ValueError("Valor do pagamento divergente.")

        payment_id = str(payment.get("id") or "")
        method = payment.get("payment_method") or {}

        if method.get("id") != "pix":
            raise ValueError("Metodo de pagamento divergente.")

        qr_code = method.get("qr_code")
        qr_code_base64 = method.get("qr_code_base64")

        provider_status = str(order.get("status") or "")
        provider_detail = str(order.get("status_detail") or "")

        if (
            provider_status == "processed"
            and provider_detail == "accredited"
        ):
            from src.services.membership_pix_reconciliation import (
                reconcile_membership_order,
            )

            reconcile_membership_order(
                db, order, provider.account_id
            )

            with db:
                result = db.execute(
                    "SELECT * FROM membership_pix_charges WHERE id=?",
                    (charge_id,),
                ).fetchone()

                return dict(result)

        status = "requires_review"

        if provider_status in {"created", "action_required", "pending"}:
            if qr_code and payment_id:
                status = "pending"

        with db:
            db.execute(
                """UPDATE membership_pix_charges
                   SET mercadopago_order_id=?,
                       mercadopago_payment_id=?,
                       qr_code=?,
                       qr_code_base64=?,
                       expires_at=?,
                       provider_status=?,
                       provider_status_detail=?,
                       status=?,
                       last_error='',
                       updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='creating'""",
                (
                    order_id,
                    payment_id or None,
                    qr_code,
                    qr_code_base64,
                    expires_at,
                    provider_status,
                    provider_detail,
                    status,
                    charge_id,
                ),
            )

    except Exception:
        db.rollback()

        with db:
            db.execute(
                """UPDATE membership_pix_charges
                   SET last_error=?,
                       updated_at=CURRENT_TIMESTAMP
                   WHERE id=? AND status='creating'""",
                ("Resultado da criacao exige recuperacao.", charge_id),
            )

        raise RuntimeError(
            "Nao foi possivel confirmar a criacao do Pix. "
            "A cobranca permanece reservada para recuperacao."
        ) from None

    with db:
        result = db.execute(
            "SELECT * FROM membership_pix_charges WHERE id=?",
            (charge_id,),
        ).fetchone()

        return dict(result)
