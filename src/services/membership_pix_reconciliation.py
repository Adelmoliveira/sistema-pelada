"""Atomic reconciliation of Mercado Pago membership Pix payments."""

from decimal import Decimal, InvalidOperation

from src.services.finance_accounts import create_finance_movement
from src.services.membership_payments import lock_membership_player
from src.services.mercadopago_webhook import resolve_authenticated_charge


def _amount_cents(value):
    try:
        amount = Decimal(str(value)) * 100
        if not amount.is_finite():
            raise ValueError("Valor nao finito.")
        if amount != amount.to_integral_value() or amount < 0:
            raise ValueError("Valor monetario invalido.")
        return int(amount)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError("Valor monetario invalido.") from exc


def _validate_order(charge, order, provider_account_id):
    if provider_account_id is None:
        raise ValueError("Conta gerenciada obrigatoria.")

    if charge["provider_account_id"] != provider_account_id:
        raise ValueError("Conta recebedora divergente.")

    if not order.get("id"):
        raise ValueError("Identificador da ordem ausente.")

    if order.get("external_reference") != charge["external_reference"]:
        raise ValueError("Referencia externa divergente.")

    if order.get("currency_id") not in (None, "BRL"):
        raise ValueError("Moeda divergente.")

    if order.get("type") not in (None, "online"):
        raise ValueError("Tipo de ordem divergente.")

    expected = charge["amount_cents"]

    if _amount_cents(order.get("total_amount")) != expected:
        raise ValueError("Valor da ordem divergente.")

    payments = (order.get("transactions") or {}).get("payments") or []

    if len(payments) != 1:
        raise ValueError("Quantidade de pagamentos inesperada.")

    payment = payments[0]

    if not payment.get("id"):
        raise ValueError("Identificador do pagamento ausente.")

    if _amount_cents(payment.get("amount")) != expected:
        raise ValueError("Valor do pagamento divergente.")

    method = payment.get("payment_method") or {}

    if method.get("id") != "pix":
        raise ValueError("Metodo de pagamento divergente.")

    if method.get("type") not in (None, "bank_transfer"):
        raise ValueError("Tipo de pagamento divergente.")

    identifiers = {
        "mercadopago_order_id": str(order["id"]),
        "mercadopago_payment_id": str(payment["id"]),
    }

    for column, value in identifiers.items():
        if charge[column] and str(charge[column]) != value:
            raise ValueError("Identificador financeiro divergente.")

    approved = (
        order.get("status") == "processed"
        and order.get("status_detail") == "accredited"
    )

    if approved:
        if _amount_cents(order.get("total_paid_amount")) != expected:
            raise ValueError("Valor efetivamente recebido divergente.")

        if payment.get("status") not in (None, "processed"):
            raise ValueError("Situacao do pagamento divergente.")

        if payment.get("status_detail") not in (None, "accredited"):
            raise ValueError("Detalhe do pagamento divergente.")

    return identifiers, approved


def reconcile_membership_order(db, order, provider_account_id):
    """Reconcile an authenticated provider order in one transaction."""

    routed = resolve_authenticated_charge(
        db, order, provider_account_id
    )

    if routed.entity != "membership":
        raise ValueError("Cobranca nao pertence a mensalidades.")

    charge_id = routed.entity_id

    with db:
        initial = db.execute(
            "SELECT * FROM membership_pix_charges WHERE id=?",
            (charge_id,),
        ).fetchone()

        if not initial:
            raise ValueError("Cobranca nao encontrada.")

        player_id = initial["player_id"]

        lock_membership_player(db, player_id)

        charge = db.execute(
            "SELECT * FROM membership_pix_charges WHERE id=?",
            (charge_id,),
        ).fetchone()

        identifiers, approved = _validate_order(
            charge, order, provider_account_id
        )

        provider_status = str(order.get("status") or "")
        provider_detail = str(order.get("status_detail") or "")

        if charge["status"] == "settled":
            if provider_status in {
                "refunded", "charged_back", "partially_refunded"
            } or provider_detail in {
                "refunded", "charged_back", "partially_refunded"
            }:
                db.execute(
                    """UPDATE membership_pix_charges
                       SET status='requires_review',
                           provider_status=?,
                           provider_status_detail=?,
                           last_error=?,
                           updated_at=CURRENT_TIMESTAMP
                       WHERE id=?""",
                    (
                        provider_status,
                        provider_detail,
                        "Estorno ou contestacao apos baixa financeira.",
                        charge_id,
                    ),
                )
                return "requires_review"

            return "settled"

        if not approved:
            db.execute(
                """UPDATE membership_pix_charges
                   SET mercadopago_order_id=?,
                       mercadopago_payment_id=?,
                       provider_status=?,
                       provider_status_detail=?,
                       updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (
                    identifiers["mercadopago_order_id"],
                    identifiers["mercadopago_payment_id"],
                    provider_status,
                    provider_detail,
                    charge_id,
                ),
            )

            terminal_statuses = {
                "expired": "expired",
                "canceled": "cancelled",
                "cancelled": "cancelled",
            }

            terminal = terminal_statuses.get(provider_status)

            if (
                terminal
                and charge["status"] in {"creating", "pending"}
                and charge["membership_payment_id"] is None
                and charge["approved_at"] is None
                and _amount_cents(
                    order.get("total_paid_amount")
                ) == 0
            ):
                db.execute(
                    """UPDATE membership_pix_charges
                       SET status=?,
                           last_error='',
                           updated_at=CURRENT_TIMESTAMP
                       WHERE id=?""",
                    (terminal, charge_id),
                )

                db.execute(
                    """UPDATE membership_pix_charge_months
                       SET reserved=0
                       WHERE charge_id=?""",
                    (charge_id,),
                )

                return terminal

            return charge["status"]

        db.execute(
            """UPDATE membership_pix_charges
               SET mercadopago_order_id=?,
                   mercadopago_payment_id=?,
                   provider_status=?,
                   provider_status_detail=?,
                   approved_at=COALESCE(approved_at,CURRENT_TIMESTAMP),
                   updated_at=CURRENT_TIMESTAMP
               WHERE id=?""",
            (
                identifiers["mercadopago_order_id"],
                identifiers["mercadopago_payment_id"],
                order["status"],
                order["status_detail"],
                charge_id,
            ),
        )

        def requires_review(reason):
            db.execute(
                """UPDATE membership_pix_charges
                   SET status='requires_review',
                       last_error=?,
                       updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (reason, charge_id),
            )
            return "requires_review"

        if charge["membership_payment_id"] is not None:
            return requires_review("Vinculo financeiro inconsistente.")

        if charge["status"] in {
            "expired", "cancelled", "failed", "requires_review"
        }:
            return requires_review(
                "Pagamento confirmado em cobranca que exige revisao."
            )

        months = db.execute(
            """SELECT month, amount_cents, reserved
               FROM membership_pix_charge_months
               WHERE charge_id=? AND player_id=?
               ORDER BY month""",
            (charge_id, player_id),
        ).fetchall()

        if (
            not months
            or len(months) != charge["months_count"]
            or sum(m["amount_cents"] for m in months)
                != charge["amount_cents"]
            or any(m["reserved"] != 1 for m in months)
        ):
            return requires_review("Competencias inconsistentes.")

        for month in months:
            paid = db.execute(
                """SELECT 1 FROM membership_months
                   WHERE player_id=? AND month=?""",
                (player_id, month["month"]),
            ).fetchone()

            if paid:
                return requires_review(
                    "Competencia ja quitada: " + month["month"]
                )

        if not db.execute(
            "SELECT 1 FROM finance_accounts WHERE id=1"
        ).fetchone():
            return requires_review("Livro-caixa nao inicializado.")

        player = db.execute(
            "SELECT name FROM players WHERE id=?",
            (player_id,),
        ).fetchone()

        if not player:
            return requires_review("Peladeiro nao encontrado.")

        competencies = ", ".join(m["month"] for m in months)

        payment_id = db.execute(
            """INSERT INTO membership_payments
               (player_id,amount_cents,months_count,
                start_month,payment_method,notes)
               VALUES(?,?,?,?,?,?)""",
            (
                player_id,
                charge["amount_cents"],
                charge["months_count"],
                months[0]["month"],
                "Pix",
                "Pix automatico Mercado Pago. Meses: "
                + competencies,
            ),
        ).lastrowid

        for month in months:
            db.execute(
                """INSERT INTO membership_months
                   (payment_id,player_id,month)
                   VALUES(?,?,?)""",
                (payment_id, player_id, month["month"]),
            )

        create_finance_movement(
            db,
            "bank",
            "in",
            "membership",
            charge["amount_cents"],
            "Mensalidade de " + player["name"]
            + " | Pix automatico | " + competencies,
            None,
            source="membership",
            source_id=payment_id,
        )

        db.execute(
            """UPDATE membership_pix_charges
               SET membership_payment_id=?,
                   status='settled',
                   settled_at=CURRENT_TIMESTAMP,
                   updated_at=CURRENT_TIMESTAMP,
                   last_error=''
               WHERE id=?""",
            (payment_id, charge_id),
        )

        db.execute(
            """UPDATE membership_pix_charge_months
               SET reserved=0 WHERE charge_id=?""",
            (charge_id,),
        )

        return "settled"
