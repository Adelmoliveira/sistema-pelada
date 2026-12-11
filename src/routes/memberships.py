"""Membership self-service for authenticated players."""

from flask import (
    Blueprint, abort, current_app, g,
    render_template, request, jsonify, url_for,
)

from src.db import get_db
from src.routes.auth import roles_allowed
from src.services.membership_payments import (
    MONTHLY_FEE_CENTS,
    available_membership_months,
    create_membership_pix_charge,
)
from src.utils import local_today
from datetime import datetime, timezone
from src.services.pix import generate_qrcode_base64
from src.services.payment_provider_accounts import PaymentProviderAccountError


bp = Blueprint(
    "memberships", __name__, url_prefix="/mensalidades"
)


@bp.after_request
def no_store(response):
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _player_id():
    player_id = int(g.user["player_id"] or 0)
    if player_id <= 0:
        abort(403)
    return player_id


def _pix_enabled():
    return (
        current_app.config.get("MEMBERSHIP_PIX_ENABLED") is True
        and current_app.config.get(
            "EXTERNAL_PAYMENTS_ENABLED", False
        ) is True
    )


@bp.get("/")
@roles_allowed("client")
def index():
    db = get_db()
    player_id = _player_id()
    today = local_today()
    year = today.year

    player = db.execute(
        """SELECT id, name, active, membership_type,
                  football_join_date
           FROM players WHERE id=?""",
        (player_id,),
    ).fetchone()

    if not player or not player["active"]:
        abort(403)

    exempt = player["membership_type"] != "regular"

    paid_rows = db.execute(
        """SELECT mm.month, pc.id AS pix_charge_id,
                  pc.status AS pix_status
           FROM membership_months mm
           LEFT JOIN membership_pix_charges pc
             ON pc.membership_payment_id=mm.payment_id
           WHERE mm.player_id=? AND mm.month LIKE ?""",
        (player_id, f"{year}-%"),
    ).fetchall()

    paid = {row["month"]: row for row in paid_rows}

    charge_rows = db.execute(
        """SELECT cm.month, c.id, c.status,
                  c.creation_attempted_at,
                  c.mercadopago_order_id
           FROM membership_pix_charge_months cm
           JOIN membership_pix_charges c
             ON c.id=cm.charge_id
           WHERE cm.player_id=? AND cm.month LIKE ?
             AND (
                 cm.reserved=1
                 OR c.status='requires_review'
             )
           ORDER BY c.id""",
        (player_id, f"{year}-%"),
    ).fetchall()

    pending = {}
    review = set()

    for row in charge_rows:
        month = row["month"]

        if row["status"] == "requires_review" or (
            row["status"] == "creating"
            and row["creation_attempted_at"]
            and not row["mercadopago_order_id"]
        ):
            review.add(month)
        else:
            pending[month] = row["id"]

    available = set()
    eligibility_error = None

    if not exempt:
        try:
            available = set(
                available_membership_months(
                    db, player_id, year, today
                )
            )
        except ValueError as exc:
            eligibility_error = str(exc)

    names = [
        "JAN", "FEV", "MAR", "ABR",
        "MAI", "JUN", "JUL", "AGO",
        "SET", "OUT", "NOV", "DEZ",
    ]

    months = []

    for number, name in enumerate(names, 1):
        competence = f"{year}-{number:02d}"

        if competence in review:
            status = "review"
        elif competence in paid:
            status = (
                "automatic"
                if paid[competence]["pix_charge_id"]
                else "manual"
            )
        elif competence in pending:
            status = "pending"
        elif exempt:
            status = "exempt"
        elif competence in available:
            status = "unpaid"
        else:
            status = "unavailable"

        months.append({
            "competence": competence,
            "name": name,
            "status": status,
            "selectable": status == "unpaid",
            "charge_id": pending.get(competence),
        })

    open_charges = []

    charge_ids = sorted(set(pending.values()))

    for charge_id in charge_ids:
        charge = db.execute(
            """SELECT id, amount_cents, months_count, status
               FROM membership_pix_charges
               WHERE id=? AND player_id=?""",
            (charge_id, player_id),
        ).fetchone()

        if charge:
            competencies = db.execute(
                """SELECT month
                   FROM membership_pix_charge_months
                   WHERE charge_id=? AND player_id=?
                   ORDER BY month""",
                (charge_id, player_id),
            ).fetchall()

            item = dict(charge)
            item["months"] = [
                row["month"] for row in competencies
            ]
            open_charges.append(item)

    return render_template(
        "my_memberships.html",
        open_charges=open_charges,
        player=player,
        year=year,
        months=months,
        exempt=exempt,
        eligibility_error=eligibility_error,
        monthly_fee_cents=MONTHLY_FEE_CENTS,
        paid_count=len(paid),
        paid_cents=len(paid) * MONTHLY_FEE_CENTS,
        remaining_count=len(available),
        remaining_cents=len(available) * MONTHLY_FEE_CENTS,
        pix_enabled=_pix_enabled() and not exempt,
    )


def _charge_response(charge, *, allow_payment=True):
    charge = dict(charge)
    status = charge["status"]
    expires_at = charge["expires_at"]

    if isinstance(expires_at, str):
        expires_at = datetime.fromisoformat(expires_at)

    if expires_at and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    expired = bool(
        expires_at
        and expires_at <= datetime.now(timezone.utc)
    )

    result = {
        "charge_id": charge["id"],
        "status": status,
        "paid": status == "settled",
        "amount_cents": charge["amount_cents"],
        "months_count": charge["months_count"],
        "expires_at": expires_at.isoformat() if expires_at else None,
        "awaiting_reconciliation": expired and status == "pending",
        "status_url": url_for(
            "memberships.status", charge_id=charge["id"]
        ),
    }

    if (
        allow_payment
        and _pix_enabled()
        and status == "pending"
        and expires_at
        and not expired
        and charge["qr_code"]
    ):
        payload = charge["qr_code"]
        result["payload"] = payload
        result["image"] = (
            "data:image/png;base64,"
            + generate_qrcode_base64(payload)
        )

    return jsonify(result)


@bp.post("/pagar")
@roles_allowed("client")
def purchase():
    if not _pix_enabled():
        return jsonify(
            error="Pagamento Pix indisponivel."
        ), 403

    player_id = _player_id()
    body = request.get_json(silent=True)

    if not isinstance(body, dict):
        return jsonify(error="Selecao invalida."), 400

    if set(body) != {"months"}:
        return jsonify(error="Dados de pagamento invalidos."), 400

    db = get_db()

    try:
        charge = create_membership_pix_charge(
            db,
            current_app.config,
            player_id,
            body["months"],
            local_today(),
            origin="app",
        )

        return _charge_response(charge)

    except ValueError as exc:
        db.rollback()
        return jsonify(error=str(exc)), 400

    except (RuntimeError, PaymentProviderAccountError):
        db.rollback()
        return jsonify(
            error=(
                "Nao foi possivel concluir a solicitacao. "
                "Atualize a pagina para consultar suas cobrancas."
            )
        ), 409


@bp.get("/status/<int:charge_id>")
@roles_allowed("client")
def status(charge_id):
    db = get_db()

    charge = db.execute(
        """SELECT c.*, p.membership_type AS player_membership_type
           FROM membership_pix_charges c
           JOIN players p ON p.id=c.player_id
           WHERE c.id=? AND c.player_id=? AND p.active=1""",
        (charge_id, _player_id()),
    ).fetchone()

    if not charge:
        return jsonify(error="Cobranca nao encontrada."), 404

    return _charge_response(
        charge,
        allow_payment=charge["player_membership_type"] == "regular",
    )
