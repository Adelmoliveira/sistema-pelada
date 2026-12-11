"""Recover membership payments through authenticated provider queries."""

from datetime import datetime, timedelta, timezone

from src.services.membership_payments import lock_membership_player
from src.services.mercadopago import get_order
from src.services.payment_provider_accounts import (
    PaymentProviderAccountService,
)
from src.services.membership_pix_reconciliation import (
    reconcile_membership_order,
)


def release_unattempted_membership_charges(db, *, limit=1, now=None):
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=5)

    with db:
        rows = db.execute(
            """SELECT id, player_id
               FROM membership_pix_charges
               WHERE status='creating'
                 AND creation_attempted_at IS NULL
                 AND mercadopago_order_id IS NULL
                 AND mercadopago_payment_id IS NULL
                 AND created_at<=?
               ORDER BY created_at, id
               LIMIT ?""",
            (cutoff.isoformat(sep=" ", timespec="seconds"), limit),
        ).fetchall()

        candidates = [dict(row) for row in rows]

    released = 0

    for candidate in candidates:
        with db:
            lock_membership_player(db, candidate["player_id"])

            current = db.execute(
                """SELECT * FROM membership_pix_charges
                   WHERE id=?""",
                (candidate["id"],),
            ).fetchone()

            if not current:
                continue

            if (
                current["status"] != "creating"
                or current["creation_attempted_at"] is not None
                or current["mercadopago_order_id"] is not None
                or current["mercadopago_payment_id"] is not None
                or current["approved_at"] is not None
                or current["membership_payment_id"] is not None
            ):
                continue

            db.execute(
                """UPDATE membership_pix_charges
                   SET status='failed',
                       last_error=?,
                       updated_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (
                    "Reserva abandonada antes do envio ao provedor.",
                    candidate["id"],
                ),
            )

            db.execute(
                """UPDATE membership_pix_charge_months
                   SET reserved=0 WHERE charge_id=?""",
                (candidate["id"],),
            )

            released += 1

    return released


def recover_membership_pix_charges(db, config, *, limit=1):
    if type(limit) is not int or not 1 <= limit <= 10:
        raise ValueError("Limite de processamento invalido.")

    result = {
        "released_unattempted": release_unattempted_membership_charges(
            db, limit=limit
        ),
        "checked": 0,
        "settled": 0,
        "expired": 0,
        "cancelled": 0,
        "pending": 0,
        "requires_review": 0,
        "failed": 0,
    }

    with db:
        rows = db.execute(
            """SELECT id, provider_account_id, mercadopago_order_id
               FROM membership_pix_charges
               WHERE status IN ('creating', 'pending', 'approved')
                 AND provider_account_id IS NOT NULL
                 AND mercadopago_order_id IS NOT NULL
               ORDER BY updated_at, id
               LIMIT ?""",
            (limit,),
        ).fetchall()

        charges = [dict(row) for row in rows]

    for charge in charges:
        result["checked"] += 1

        try:
            with db:
                service = PaymentProviderAccountService.from_config(
                    db, config
                )

                provider = service.resolve_for_existing_charge(
                    charge["provider_account_id"]
                )

                if provider.account_id != charge["provider_account_id"]:
                    raise ValueError("Conta recebedora divergente.")

            order = get_order(
                provider.access_token,
                charge["mercadopago_order_id"],
            )

            if str(order.get("id") or "") != str(
                charge["mercadopago_order_id"]
            ):
                raise ValueError("Identificador da ordem divergente.")

            status = reconcile_membership_order(
                db, order, charge["provider_account_id"]
            )

            if status in {
                "settled", "expired", "cancelled", "requires_review"
            }:
                result[status] += 1
            else:
                result["pending"] += 1

        except Exception:
            db.rollback()

            with db:
                db.execute(
                    """UPDATE membership_pix_charges
                       SET updated_at=CURRENT_TIMESTAMP
                       WHERE id=?
                         AND status IN (
                             'creating', 'pending', 'approved'
                         )""",
                    (charge["id"],),
                )

            result["failed"] += 1

    with db:
        result["without_order_id"] = db.execute(
            """SELECT COUNT(*) FROM membership_pix_charges
               WHERE status IN ('creating', 'pending', 'approved')
                 AND mercadopago_order_id IS NULL"""
        ).fetchone()[0]

    with db:
        result["unknown_provider_outcome"] = db.execute(
            """SELECT COUNT(*) FROM membership_pix_charges
               WHERE status='creating'
                 AND creation_attempted_at IS NOT NULL
                 AND mercadopago_order_id IS NULL"""
        ).fetchone()[0]

    return result
