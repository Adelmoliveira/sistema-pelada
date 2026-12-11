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


from src.services.membership_pix_reconciliation import (
    reconcile_membership_order,
)


def prepare_reconciliation(db, months):
    charge = reserve(db, months)

    # Create a simulated receiver with valid foreign keys.
    with db:
        actor_id = db.execute(
            """INSERT INTO users
               (username, name, password_hash, role)
               VALUES (?, ?, ?, ?)""",
            (
                "membership-test-manager",
                "Gestor de teste",
                "test-only",
                "manager",
            ),
        ).lastrowid

        account_id = db.execute(
            """INSERT INTO payment_provider_accounts
               (provider, display_name, provider_user_id,
                status, created_by)
               VALUES (?, ?, ?, ?, ?)""",
            (
                "mercadopago",
                "Conta simulada",
                "membership-test-provider",
                "active",
                actor_id,
            ),
        ).lastrowid

        assert account_id == 1

        db.execute(
            """UPDATE membership_pix_charges
               SET provider_account_id=?,
                   status='pending',
                   mercadopago_order_id=?,
                   mercadopago_payment_id=?
               WHERE id=?""",
            (
                account_id,
                f"ORDER-{charge['id']}",
                f"PAY-{charge['id']}",
                charge["id"],
            ),
        )

    assert db.conn.execute(
        "PRAGMA foreign_keys"
    ).fetchone()[0] == 1

    assert not db.conn.execute(
        "PRAGMA foreign_key_check"
    ).fetchall()

    amount = f"{charge['amount_cents'] / 100:.2f}"

    order = {
        "id": f"ORDER-{charge['id']}",
        "external_reference": charge["external_reference"],
        "type": "online",
        "currency_id": "BRL",
        "status": "processed",
        "status_detail": "accredited",
        "total_amount": amount,
        "total_paid_amount": amount,
        "transactions": {
            "payments": [{
                "id": f"PAY-{charge['id']}",
                "amount": amount,
                "status": "processed",
                "status_detail": "accredited",
                "payment_method": {
                    "id": "pix",
                    "type": "bank_transfer",
                },
            }],
        },
    }

    return charge, order


def assert_no_membership_settlement(db):
    for table in (
        "membership_payments",
        "membership_months",
        "finance_movements",
    ):
        assert db.execute(
            f"SELECT COUNT(*) FROM {table}"
        ).fetchone()[0] == 0


def test_reconciliation_settles_membership(db):
    charge, order = prepare_reconciliation(db, ["2026-01"])

    assert reconcile_membership_order(db, order, 1) == "settled"

    payment = db.execute(
        "SELECT * FROM membership_payments"
    ).fetchone()

    assert payment["amount_cents"] == 1500
    assert payment["payment_method"] == "Pix"
    assert payment["months_count"] == 1

    month = db.execute(
        "SELECT * FROM membership_months"
    ).fetchone()

    assert month["month"] == "2026-01"
    assert month["payment_id"] == payment["id"]

    movement = db.execute(
        "SELECT * FROM finance_movements"
    ).fetchone()

    assert movement["account"] == "bank"
    assert movement["direction"] == "in"
    assert movement["category"] == "membership"
    assert movement["amount_cents"] == 1500
    assert movement["source"] == "membership"
    assert movement["source_id"] == payment["id"]
    assert movement["created_by"] is None

    settled = db.execute(
        "SELECT * FROM membership_pix_charges WHERE id=?",
        (charge["id"],),
    ).fetchone()

    assert settled["status"] == "settled"
    assert settled["membership_payment_id"] == payment["id"]
    assert settled["approved_at"]
    assert settled["settled_at"]

    assert db.execute(
        "SELECT reserved FROM membership_pix_charge_months"
    ).fetchone()[0] == 0


def test_reconciliation_nonconsecutive_months(db):
    months = ["2026-01", "2026-03", "2026-05"]
    charge, order = prepare_reconciliation(db, months)

    assert reconcile_membership_order(db, order, 1) == "settled"

    actual = db.execute(
        "SELECT month FROM membership_months ORDER BY month"
    ).fetchall()

    assert [row["month"] for row in actual] == months

    assert db.execute(
        "SELECT amount_cents FROM finance_movements"
    ).fetchone()[0] == 4500

    assert db.execute(
        "SELECT COUNT(*) FROM membership_payments"
    ).fetchone()[0] == 1


def test_reconciliation_is_idempotent(db):
    charge, order = prepare_reconciliation(db, ["2026-01"])

    for _ in range(5):
        assert reconcile_membership_order(
            db, order, 1
        ) == "settled"

    for table in (
        "membership_payments",
        "membership_months",
        "finance_movements",
    ):
        assert db.execute(
            f"SELECT COUNT(*) FROM {table}"
        ).fetchone()[0] == 1


def test_reconciliation_pending_does_not_settle(db):
    charge, order = prepare_reconciliation(db, ["2026-01"])

    order["status"] = "action_required"
    order["status_detail"] = "waiting_payment"
    order["total_paid_amount"] = "0.00"

    assert reconcile_membership_order(
        db, order, 1
    ) == "pending"

    assert_no_membership_settlement(db)


@pytest.mark.parametrize(
    "field,value",
    [
        ("total_amount", "14.99"),
        ("total_paid_amount", "15.01"),
        ("currency_id", "USD"),
        ("external_reference", "wrong-reference"),
    ],
)
def test_reconciliation_rejects_divergence(db, field, value):
    from src.services.mercadopago_webhook import WebhookRoutingError

    charge, order = prepare_reconciliation(db, ["2026-01"])
    order[field] = value

    with pytest.raises((ValueError, WebhookRoutingError)):
        reconcile_membership_order(db, order, 1)

    assert_no_membership_settlement(db)


def test_reconciliation_rejects_wrong_account(db):
    from src.services.mercadopago_webhook import WebhookCandidateNotFound

    charge, order = prepare_reconciliation(db, ["2026-01"])

    with pytest.raises(WebhookCandidateNotFound):
        reconcile_membership_order(db, order, 2)

    assert_no_membership_settlement(db)


def test_reconciliation_rolls_back_financial_failure(db):
    charge, order = prepare_reconciliation(db, ["2026-01"])

    with patch(
        "src.services.membership_pix_reconciliation."
        "create_finance_movement",
        side_effect=RuntimeError("Simulated failure"),
    ):
        with pytest.raises(RuntimeError):
            reconcile_membership_order(db, order, 1)

    assert_no_membership_settlement(db)

    current = db.execute(
        "SELECT * FROM membership_pix_charges WHERE id=?",
        (charge["id"],),
    ).fetchone()

    assert current["status"] == "pending"
    assert current["membership_payment_id"] is None

    assert db.execute(
        "SELECT reserved FROM membership_pix_charge_months"
    ).fetchone()[0] == 1

    # A subsequent valid notification must recover the payment.
    assert reconcile_membership_order(
        db, order, 1
    ) == "settled"


def test_reconciliation_late_payment_requires_review(db):
    charge, order = prepare_reconciliation(db, ["2026-01"])

    with db:
        db.execute(
            """UPDATE membership_pix_charges
               SET status='expired' WHERE id=?""",
            (charge["id"],),
        )
        db.execute(
            """UPDATE membership_pix_charge_months
               SET reserved=0 WHERE charge_id=?""",
            (charge["id"],),
        )

    assert reconcile_membership_order(
        db, order, 1
    ) == "requires_review"

    assert_no_membership_settlement(db)

    current = db.execute(
        "SELECT * FROM membership_pix_charges WHERE id=?",
        (charge["id"],),
    ).fetchone()

    assert current["approved_at"]
    assert current["last_error"]


def test_reconciliation_missing_ledger_requires_review(db):
    charge, order = prepare_reconciliation(db, ["2026-01"])

    with db:
        db.execute("DELETE FROM finance_accounts WHERE id=1")

    assert reconcile_membership_order(
        db, order, 1
    ) == "requires_review"

    assert_no_membership_settlement(db)

@pytest.mark.parametrize(
    "provider_status,expected",
    [
        ("expired", "expired"),
        ("canceled", "cancelled"),
    ],
)
def test_reconciliation_terminal_releases_months(
    db, provider_status, expected
):
    charge, order = prepare_reconciliation(db, ["2026-01"])

    order["status"] = provider_status
    order["status_detail"] = provider_status
    order["total_paid_amount"] = "0.00"

    assert reconcile_membership_order(
        db, order, 1
    ) == expected

    assert_no_membership_settlement(db)

    assert db.execute(
        "SELECT reserved FROM membership_pix_charge_months"
    ).fetchone()[0] == 0

    new_charge = reserve(db, ["2026-01"])

    assert new_charge["id"] != charge["id"]


def test_reconciliation_terminal_with_money_keeps_reservation(db):
    charge, order = prepare_reconciliation(db, ["2026-01"])

    order["status"] = "expired"
    order["status_detail"] = "expired"
    order["total_paid_amount"] = "15.00"

    assert reconcile_membership_order(
        db, order, 1
    ) == "pending"

    assert db.execute(
        "SELECT reserved FROM membership_pix_charge_months"
    ).fetchone()[0] == 1

    assert_no_membership_settlement(db)


def test_reconciliation_pending_keeps_reservation(db):
    charge, order = prepare_reconciliation(db, ["2026-01"])

    order["status"] = "action_required"
    order["status_detail"] = "waiting_payment"
    order["total_paid_amount"] = "0.00"

    assert reconcile_membership_order(
        db, order, 1
    ) == "pending"

    assert db.execute(
        "SELECT reserved FROM membership_pix_charge_months"
    ).fetchone()[0] == 1

    assert_no_membership_settlement(db)


def test_reconciliation_refund_preserves_financial_history(db):
    charge, order = prepare_reconciliation(db, ["2026-01"])

    assert reconcile_membership_order(
        db, order, 1
    ) == "settled"

    order["status"] = "refunded"
    order["status_detail"] = "refunded"

    assert reconcile_membership_order(
        db, order, 1
    ) == "requires_review"

    current = db.execute(
        "SELECT * FROM membership_pix_charges WHERE id=?",
        (charge["id"],),
    ).fetchone()

    assert current["membership_payment_id"] is not None
    assert current["last_error"]

    for table in (
        "membership_payments",
        "membership_months",
        "finance_movements",
    ):
        assert db.execute(
            f"SELECT COUNT(*) FROM {table}"
        ).fetchone()[0] == 1

def test_recovery_releases_abandoned_reservation(db):
    from src.services.membership_pix_recovery import (
        release_unattempted_membership_charges,
    )

    charge = reserve(db, ["2026-01"])

    with db:
        db.execute(
            """UPDATE membership_pix_charges
               SET created_at='2020-01-01 00:00:00'
               WHERE id=?""",
            (charge["id"],),
        )

    assert release_unattempted_membership_charges(db) == 1

    current = db.execute(
        "SELECT * FROM membership_pix_charges WHERE id=?",
        (charge["id"],),
    ).fetchone()

    assert current["status"] == "failed"

    new_charge = reserve(db, ["2026-01"])
    assert new_charge["id"] != charge["id"]


def test_recovery_preserves_recent_reservation(db):
    from src.services.membership_pix_recovery import (
        release_unattempted_membership_charges,
    )

    charge = reserve(db, ["2026-01"])

    assert release_unattempted_membership_charges(db) == 0

    current = db.execute(
        "SELECT status FROM membership_pix_charges WHERE id=?",
        (charge["id"],),
    ).fetchone()

    assert current["status"] == "creating"


def test_recovery_preserves_attempted_reservation(db):
    from src.services.membership_pix_recovery import (
        release_unattempted_membership_charges,
    )

    charge = reserve(db, ["2026-01"])

    with db:
        db.execute(
            """UPDATE membership_pix_charges
               SET created_at='2020-01-01 00:00:00',
                   creation_attempted_at=CURRENT_TIMESTAMP
               WHERE id=?""",
            (charge["id"],),
        )

    assert release_unattempted_membership_charges(db) == 0

    assert db.execute(
        """SELECT reserved FROM membership_pix_charge_months
           WHERE charge_id=?""",
        (charge["id"],),
    ).fetchone()[0] == 1

    assert_no_membership_settlement(db)


def test_review_blocks_new_charge_after_release(db):
    charge = reserve(db, ["2026-01"])

    with db:
        db.execute(
            """UPDATE membership_pix_charges
               SET status='requires_review'
               WHERE id=?""",
            (charge["id"],),
        )

        db.execute(
            """UPDATE membership_pix_charge_months
               SET reserved=0 WHERE charge_id=?""",
            (charge["id"],),
        )

    for origin in ("app", "email", "admin"):
        with pytest.raises(ValueError, match="revisao financeira"):
            reserve(db, ["2026-01"], origin=origin)

    assert db.execute(
        "SELECT COUNT(*) FROM membership_pix_charges"
    ).fetchone()[0] == 1

    other = reserve(db, ["2026-02"])
    assert other["id"] != charge["id"]


def test_email_reuses_original_expiration(db):
    from datetime import datetime, timedelta, timezone

    charge = reserve(db, ["2026-01"], origin="app")

    expires = (
        datetime.now(timezone.utc) + timedelta(minutes=20)
    ).isoformat()

    with db:
        db.execute(
            """UPDATE membership_pix_charges
               SET status='pending',
                   qr_code='PIX_SIMULADO',
                   expires_at=?
               WHERE id=?""",
            (expires, charge["id"]),
        )

    with patch(
        "src.services.mercadopago.create_pix_order"
    ) as api:
        result = create_membership_pix_charge(
            db, CONFIG, 1, ["2026-01"], TODAY,
            origin="email",
        )

    api.assert_not_called()

    assert result["id"] == charge["id"]
    assert result["origin"] == "app"
    assert result["expires_at"] == expires


@pytest.mark.parametrize("origin,expected_options,expected_minutes", [
    ("app", {}, 30),
    ("email", {"expiration_time": "P7D"}, 10080),
])
def test_membership_expiration_by_origin(
    db, origin, expected_options, expected_minutes
):
    from datetime import datetime, timedelta, timezone

    provider = SimpleNamespace(
        account_id=1,
        access_token="TOKEN_SIMULADO",
    )

    def fake_order(token, reference, amount, key, email, **kwargs):
        return {
            "id": "ORDER-EXPIRATION",
            "external_reference": reference,
            "total_amount": "15.00",
            "status": "action_required",
            "transactions": {
                "payments": [{
                    "id": "PAY-EXPIRATION",
                    "amount": "15.00",
                    "payment_method": {
                        "id": "pix",
                        "qr_code": "PIX_SIMULADO",
                    },
                }]
            },
        }

    before = datetime.now(timezone.utc)

    with patch(
        "src.services.payment_provider_accounts."
        "PaymentProviderAccountService.from_config"
    ) as resolver, patch(
        "src.services.mercadopago.create_pix_order",
        side_effect=fake_order,
    ) as api:

        resolver.return_value.bind_new_charge.return_value = provider

        charge = create_membership_pix_charge(
            db, CONFIG, 1, ["2026-01"], TODAY,
            origin=origin,
        )

    after = datetime.now(timezone.utc)

    assert charge["status"] == "pending"
    assert api.call_args.kwargs == expected_options

    expires = datetime.fromisoformat(charge["expires_at"])
    duration = timedelta(minutes=expected_minutes)

    assert before + duration <= expires <= after + duration
