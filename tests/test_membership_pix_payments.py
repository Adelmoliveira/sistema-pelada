from datetime import date
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.db import SCHEMA, DbWrapper
from src.services.membership_payments import (
    reserve_membership_pix_charge,
    create_membership_pix_charge,
    lock_membership_player,
    ensure_membership_months_not_reserved,
)


TODAY = date(2026, 12, 11)
CONFIG = {"MEMBERSHIP_PIX_ENABLED": True}


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)

    conn.execute(
        """INSERT INTO players
           (id, name, email, active, membership_type, football_join_date)
           VALUES (1, 'Teste', 'teste@example.com',
                   1, 'regular', '2025-01-01')"""
    )

    conn.execute(
        "INSERT INTO finance_accounts (id) VALUES (1)"
    )

    conn.commit()

    yield DbWrapper(conn)

    conn.close()


def reserve(db, months, origin="app"):
    return reserve_membership_pix_charge(
        db, 1, months, TODAY, origin=origin
    )


def test_single_membership_amount(db):
    charge = reserve(db, ["2026-01"])
    assert charge["amount_cents"] == 1500


def test_multiple_memberships_amount(db):
    charge = reserve(db, ["2026-01", "2026-03", "2026-05"])
    assert charge["amount_cents"] == 4500


def test_app_and_email_reuse_charge(db):
    first = reserve(db, ["2026-01"])
    second = reserve(db, ["2026-01"], origin="email")

    assert first["id"] == second["id"]
    assert first["idempotency_key"] == second["idempotency_key"]


def test_overlapping_reservation_blocked(db):
    reserve(db, ["2026-01"])

    with pytest.raises(ValueError):
        reserve(db, ["2026-01", "2026-02"])


def test_manual_payment_reserved_month_blocked(db):
    reserve(db, ["2026-01"])

    with pytest.raises(ValueError):
        with db:
            lock_membership_player(db, 1)
            ensure_membership_months_not_reserved(
                db, 1, ["2026-01"]
            )


def test_manual_payment_other_month_allowed(db):
    reserve(db, ["2026-01"])

    with db:
        lock_membership_player(db, 1)
        ensure_membership_months_not_reserved(
            db, 1, ["2026-02"]
        )


def test_manual_payment_partial_overlap_blocked(db):
    reserve(db, ["2026-02"])

    with pytest.raises(ValueError):
        with db:
            lock_membership_player(db, 1)
            ensure_membership_months_not_reserved(
                db, 1, ["2026-01", "2026-02", "2026-03"]
            )


def test_disabled_feature_creates_no_charge(db):
    with pytest.raises(ValueError):
        create_membership_pix_charge(
            db, {"MEMBERSHIP_PIX_ENABLED": False},
            1, ["2026-01"], TODAY
        )

    assert db.execute(
        "SELECT COUNT(*) FROM membership_pix_charges"
    ).fetchone()[0] == 0


def test_uncertain_attempt_cannot_be_repeated(db):
    provider = SimpleNamespace(
        account_id=1,
        access_token="TOKEN_SIMULADO"
    )

    with patch(
        "src.services.payment_provider_accounts."
        "PaymentProviderAccountService.from_config"
    ) as resolver, patch(
        "src.services.mercadopago.create_pix_order"
    ) as api:

        resolver.return_value.bind_new_charge.return_value = provider
        api.side_effect = TimeoutError("Timeout simulado")

        with pytest.raises(RuntimeError):
            create_membership_pix_charge(
                db, CONFIG, 1, ["2026-01"], TODAY
            )

        charge = db.execute(
            "SELECT * FROM membership_pix_charges"
        ).fetchone()

        assert charge["creation_attempted_at"]
        assert charge["status"] == "creating"

        with pytest.raises(RuntimeError):
            create_membership_pix_charge(
                db, CONFIG, 1, ["2026-01"], TODAY
            )

        assert api.call_count == 1

        assert db.execute(
            """SELECT reserved
               FROM membership_pix_charge_months
               WHERE charge_id=?""",
            (charge["id"],)
        ).fetchone()[0] == 1


def test_reservation_does_not_settle_payment(db):
    reserve(db, ["2026-01"])

    assert db.execute(
        "SELECT COUNT(*) FROM membership_payments"
    ).fetchone()[0] == 0

    assert db.execute(
        "SELECT COUNT(*) FROM finance_movements"
    ).fetchone()[0] == 0


def test_reservation_integrity(db):
    reserve(db, ["2026-01", "2026-02"])

    assert db.execute(
        "PRAGMA foreign_key_check"
    ).fetchall() == []


def test_pix_expiration_preserves_reservation(db):
    from datetime import datetime, timedelta, timezone

    charge = reserve(db, ["2026-01"])

    expired_at = (
        datetime.now(timezone.utc) - timedelta(minutes=1)
    ).isoformat()

    with db:
        db.execute(
            """UPDATE membership_pix_charges
               SET status='pending',
                   expires_at=?,
                   qr_code='PIX_SIMULADO'
               WHERE id=?""",
            (expired_at, charge["id"])
        )

    with patch(
        "src.services.mercadopago.create_pix_order"
    ) as api:

        with pytest.raises(RuntimeError, match="vencido"):
            create_membership_pix_charge(
                db, CONFIG, 1, ["2026-01"], TODAY
            )

        api.assert_not_called()

    assert db.execute(
        """SELECT reserved
           FROM membership_pix_charge_months
           WHERE charge_id=?""",
        (charge["id"],)
    ).fetchone()[0] == 1


def test_valid_pix_is_reused(db):
    from datetime import datetime, timedelta, timezone

    charge = reserve(db, ["2026-01"])

    expires_at = (
        datetime.now(timezone.utc) + timedelta(minutes=20)
    ).isoformat()

    with db:
        db.execute(
            """UPDATE membership_pix_charges
               SET status='pending',
                   expires_at=?,
                   qr_code='PIX_SIMULADO'
               WHERE id=?""",
            (expires_at, charge["id"])
        )

    with patch(
        "src.services.mercadopago.create_pix_order"
    ) as api:

        result = create_membership_pix_charge(
            db, CONFIG, 1, ["2026-01"], TODAY
        )

        api.assert_not_called()

    assert result["id"] == charge["id"]
    assert result["qr_code"] == "PIX_SIMULADO"
    assert result["status"] == "pending"


def test_paid_membership_cannot_be_reserved(db):
    with db:
        payment = db.execute(
            """INSERT INTO membership_payments
               (player_id, amount_cents, months_count,
                start_month, payment_method, notes)
               VALUES (1, 1500, 1, '2026-01', 'Pix', '')"""
        )

        db.execute(
            """INSERT INTO membership_months
               (payment_id, player_id, month)
               VALUES (?, 1, '2026-01')""",
            (payment.lastrowid,)
        )

    with pytest.raises(ValueError):
        reserve(db, ["2026-01"])

    assert db.execute(
        "SELECT COUNT(*) FROM membership_pix_charges"
    ).fetchone()[0] == 0


def test_concurrent_app_and_email_requests(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    database = str(tmp_path / "concurrency.db")

    conn = sqlite3.connect(database)
    conn.executescript(SCHEMA)

    conn.execute(
        """INSERT INTO players
           (id, name, email, active, membership_type, football_join_date)
           VALUES (1, 'Teste', 'teste@example.com',
                   1, 'regular', '2025-01-01')"""
    )

    conn.execute(
        "INSERT INTO finance_accounts(id) VALUES(1)"
    )

    conn.commit()
    conn.close()

    entered_api = Event()
    release_api = Event()

    def fake_order(token, reference, amount, key, email):
        entered_api.set()

        if not release_api.wait(timeout=10):
            raise TimeoutError("Timeout do teste")

        return {
            "id": "ORDER-CONCURRENT",
            "external_reference": reference,
            "total_amount": "15.00",
            "status": "action_required",
            "transactions": {
                "payments": [{
                    "id": "PAY-CONCURRENT",
                    "amount": "15.00",
                    "payment_method": {
                        "id": "pix",
                        "qr_code": "PIX_SIMULADO"
                    }
                }]
            }
        }

    def request_charge(origin):
        connection = sqlite3.connect(database, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")

        try:
            return create_membership_pix_charge(
                DbWrapper(connection),
                CONFIG,
                1,
                ["2026-01"],
                TODAY,
                origin=origin,
            )
        finally:
            connection.close()

    provider = SimpleNamespace(
        account_id=1,
        access_token="TOKEN_SIMULADO"
    )

    with patch(
        "src.services.payment_provider_accounts."
        "PaymentProviderAccountService.from_config"
    ) as resolver, patch(
        "src.services.mercadopago.create_pix_order",
        side_effect=fake_order,
    ) as api:

        resolver.return_value.bind_new_charge.return_value = provider

        with ThreadPoolExecutor(max_workers=2) as pool:
            app_request = pool.submit(request_charge, "app")

            try:
                assert entered_api.wait(timeout=10)

                email_request = pool.submit(
                    request_charge, "email"
                )

                with pytest.raises(
                    RuntimeError, match="processamento"
                ):
                    email_request.result(timeout=5)

            finally:
                release_api.set()

            result = app_request.result(timeout=10)

        assert result["status"] == "pending"

        repeated = request_charge("email")
        assert repeated["id"] == result["id"]

        api.assert_called_once()

    conn = sqlite3.connect(database)

    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM membership_pix_charges"
        ).fetchone()[0] == 1

        assert conn.execute(
            "SELECT COUNT(*) FROM membership_pix_charge_months"
        ).fetchone()[0] == 1

        assert conn.execute(
            "SELECT COUNT(*) FROM membership_payments"
        ).fetchone()[0] == 0

        assert conn.execute(
            "PRAGMA foreign_key_check"
        ).fetchall() == []

    finally:
        conn.close()
