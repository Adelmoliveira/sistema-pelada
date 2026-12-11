"""Safe account routing for Mercado Pago order webhooks.

Webhook payload fields are untrusted until their signature is verified. They
may select one credential candidate, but financial state is reconciled only
from an order fetched with that candidate's access token.
"""

from dataclasses import dataclass

from src.services.payment_provider_accounts import PaymentProviderAccountError


@dataclass(frozen=True)
class WebhookCharge:
    entity: str
    entity_id: int
    provider_account_id: int | None


TABLES = (
    ("bar_installment", "bar_installment_payment_attempts", "mercado_pago_order_id", "mercado_pago_payment_id"),
    ("sports_installment", "sports_installment_payment_attempts", "mercado_pago_order_id", "mercado_pago_payment_id"),
    ("sale", "sales", "mercadopago_order_id", "mercadopago_payment_id"),
    ("credit_topup", "bar_credit_topups", "mercadopago_order_id", "mercadopago_payment_id"),
    ("membership", "membership_pix_charges", "mercadopago_order_id", "mercadopago_payment_id"),
)


class WebhookRoutingError(PaymentProviderAccountError):
    pass


class WebhookCandidateNotFound(WebhookRoutingError):
    pass


class WebhookCandidateAmbiguous(WebhookRoutingError):
    pass


def _payment_id(order):
    payments = (order.get("transactions") or {}).get("payments") or []
    return str(payments[0].get("id")) if payments and payments[0].get("id") else None


def _matches(db, *, order_id=None, external_reference=None, payment_id=None):
    found = {}
    for entity, table, order_column, payment_column in TABLES:
        identifiers = (
            (order_column, order_id),
            ("external_reference", external_reference),
            (payment_column, payment_id),
        )
        if db.is_postgres:
            if not db.execute(
                "SELECT to_regclass(?) AS relation", ("public." + table,)
            ).fetchone()["relation"]:
                continue
            columns = {row["column_name"] for row in db.execute(
                """SELECT column_name FROM information_schema.columns
                   WHERE table_schema='public' AND table_name=?""",
                (table,),
            ).fetchall()}
        else:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone():
                continue
            columns = {
                row[1] for row in db.execute(f"PRAGMA table_info({table})").fetchall()
            }
        has_account = "provider_account_id" in columns
        for column, value in identifiers:
            if not value or column not in columns:
                continue
            row = db.execute(
                f"SELECT id,{('provider_account_id' if has_account else 'NULL AS provider_account_id')} "
                f"FROM {table} WHERE {column}=?",
                (str(value),),
            ).fetchone()
            if row:
                key = (entity, int(row["id"]))
                found[key] = WebhookCharge(entity, key[1], row["provider_account_id"])
    return list(found.values())


def select_candidate(db, payload, data_id):
    """Select exactly one receiver account without authenticating the payload."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    matches = _matches(
        db,
        order_id=data_id,
        external_reference=data.get("external_reference"),
        payment_id=_payment_id(data),
    )
    account_ids = {match.provider_account_id for match in matches}
    if len(account_ids) == 1:
        return next(iter(account_ids))
    if len(account_ids) > 1:
        # user_id is still untrusted, but can disambiguate candidates that were
        # already associated locally with a validated provider identity.
        provider_user_id = str(payload.get("user_id") or "")
        if provider_user_id:
            rows = db.execute(
                """SELECT id FROM payment_provider_accounts
                   WHERE provider='mercadopago' AND provider_user_id=?""",
                (provider_user_id,),
            ).fetchall()
            routed = {int(row["id"]) for row in rows} & account_ids
            if len(routed) == 1:
                return next(iter(routed))
        raise WebhookCandidateAmbiguous("A origem da notificação é ambígua.")

    provider_user_id = str(payload.get("user_id") or "")
    if provider_user_id:
        rows = db.execute(
            """SELECT id FROM payment_provider_accounts
               WHERE provider='mercadopago' AND provider_user_id=?
                 AND status IN ('validated','active','historical')""",
            (provider_user_id,),
        ).fetchall()
        if len(rows) == 1:
            return int(rows[0]["id"])
        if len(rows) > 1:
            raise WebhookCandidateAmbiguous("A identidade recebedora é ambígua.")
    raise WebhookCandidateNotFound("A conta da notificação ainda não foi identificada.")


def resolve_authenticated_charge(db, order, provider_account_id):
    """Resolve one local charge after the order was fetched from its account."""
    matches = _matches(
        db,
        order_id=order.get("id"),
        external_reference=order.get("external_reference"),
        payment_id=_payment_id(order),
    )
    matches = [m for m in matches if m.provider_account_id == provider_account_id]
    if not matches:
        raise WebhookCandidateNotFound("A cobrança autenticada não foi encontrada.")
    unique = {(m.entity, m.entity_id): m for m in matches}
    if len(unique) != 1:
        raise WebhookCandidateAmbiguous("Os identificadores pertencem a cobranças diferentes.")
    charge = next(iter(unique.values()))
    conflicting = [m for m in _matches(
        db,
        order_id=order.get("id"),
        external_reference=order.get("external_reference"),
        payment_id=_payment_id(order),
    ) if (m.entity, m.entity_id) != (charge.entity, charge.entity_id)]
    if conflicting:
        raise WebhookCandidateAmbiguous("Há identificadores coincidentes entre cobranças.")

    table_spec = next(spec for spec in TABLES if spec[0] == charge.entity)
    _, table, order_column, payment_column = table_spec
    stored = db.execute(
        f"SELECT {order_column} AS order_id, external_reference, "
        f"{payment_column} AS payment_id FROM {table} WHERE id=?",
        (charge.entity_id,),
    ).fetchone()
    supplied = {
        "order_id": order.get("id"),
        "external_reference": order.get("external_reference"),
        "payment_id": _payment_id(order),
    }
    for key, value in supplied.items():
        if value is not None and stored[key] is not None and str(value) != str(stored[key]):
            raise WebhookCandidateAmbiguous(
                "A resposta autenticada contém identificadores divergentes."
            )
    return charge
