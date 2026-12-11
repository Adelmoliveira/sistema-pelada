import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from src.db import DbWrapper, SCHEMA
from src.services.membership_reminder_claims import (
    claim_reminder,
    transition_reminder,
)


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)

    conn.execute(
        """INSERT INTO players
           (id, name, email, active, membership_type, football_join_date)
           VALUES (1, 'Teste', 'teste@example.com',
                   1, 'regular', '2025-01-01')"""
    )

    conn.commit()

    try:
        yield DbWrapper(conn)
    finally:
        conn.close()


def test_duplicate_claim_is_blocked(db):
    token = claim_reminder(db, 1, "2026-12")

    assert token
    assert claim_reminder(db, 1, "2026-12") is None


def test_next_month_is_independent(db):
    first = claim_reminder(db, 1, "2026-12")
    second = claim_reminder(db, 1, "2027-01")

    assert first
    assert second
    assert first != second


def test_sent_reminder_cannot_be_repeated(db):
    token = claim_reminder(db, 1, "2026-12")

    assert transition_reminder(
        db, token, "processing", "sending"
    )

    assert transition_reminder(
        db, token, "sending", "sent"
    )

    assert claim_reminder(db, 1, "2026-12") is None


def test_uncertain_delivery_is_not_repeated(db):
    token = claim_reminder(db, 1, "2026-12")

    assert transition_reminder(
        db, token, "processing", "sending"
    )

    assert transition_reminder(
        db, token, "sending", "uncertain"
    )

    assert claim_reminder(db, 1, "2026-12") is None


def test_failed_processing_can_be_retried(db):
    first = claim_reminder(db, 1, "2026-12")

    assert transition_reminder(
        db, first, "processing", "failed"
    )

    second = claim_reminder(db, 1, "2026-12")

    assert second
    assert second != first


def test_abandoned_processing_can_be_recovered(db):
    first = claim_reminder(db, 1, "2026-12")

    with db:
        db.execute(
            """UPDATE membership_reminder_claims
               SET updated_at='2000-01-01 00:00:00'
               WHERE claim_token=?""",
            (first,),
        )

    second = claim_reminder(db, 1, "2026-12")

    assert second
    assert second != first

    assert not transition_reminder(
        db, first, "processing", "sending"
    )

    assert transition_reminder(
        db, second, "processing", "sending"
    )


def test_interrupted_smtp_is_not_retried(db):
    token = claim_reminder(db, 1, "2026-12")

    assert transition_reminder(
        db, token, "processing", "sending"
    )

    with db:
        db.execute(
            """UPDATE membership_reminder_claims
               SET updated_at='2000-01-01 00:00:00'
               WHERE claim_token=?""",
            (token,),
        )

    assert claim_reminder(db, 1, "2026-12") is None


def test_transition_cannot_be_executed_twice(db):
    token = claim_reminder(db, 1, "2026-12")

    assert transition_reminder(
        db, token, "processing", "sending"
    )

    assert not transition_reminder(
        db, token, "processing", "sending"
    )


def test_invalid_transition_is_rejected(db):
    token = claim_reminder(db, 1, "2026-12")

    with pytest.raises(ValueError):
        transition_reminder(
            db, token, "processing", "sent"
        )


def test_concurrent_workers_only_one_claim(tmp_path):
    database = str(tmp_path / "reminders.db")

    conn = sqlite3.connect(database)
    conn.executescript(SCHEMA)

    conn.execute(
        """INSERT INTO players
           (id, name, email, active, membership_type, football_join_date)
           VALUES (1, 'Teste', 'teste@example.com',
                   1, 'regular', '2025-01-01')"""
    )

    conn.commit()
    conn.close()

    def worker(_):
        connection = sqlite3.connect(database, timeout=10)
        connection.row_factory = sqlite3.Row

        try:
            return claim_reminder(
                DbWrapper(connection), 1, "2026-12"
            )
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(worker, range(4)))

    assert sum(token is not None for token in results) == 1


from src.services.membership_reminder_claims import (
    confirm_reminder_delivery,
)


def test_delivery_history_is_confirmed(db):
    token = claim_reminder(db, 1, "2026-12")

    assert transition_reminder(
        db, token, "processing", "sending"
    )

    confirm_reminder_delivery(
        db, token, 1, "2026-12", "teste@example.com"
    )

    claim = db.execute(
        "SELECT status FROM membership_reminder_claims WHERE claim_token=?",
        (token,),
    ).fetchone()

    history = db.execute(
        "SELECT status FROM reminder_dispatches WHERE player_id=1"
    ).fetchone()

    assert claim["status"] == "sent"
    assert history["status"] == "sent"


def test_invalid_delivery_confirmation_is_rejected(db):
    token = claim_reminder(db, 1, "2026-12")

    with pytest.raises(RuntimeError):
        confirm_reminder_delivery(
            db, token, 1, "2026-12", "teste@example.com"
        )

    assert db.execute(
        "SELECT COUNT(*) FROM reminder_dispatches"
    ).fetchone()[0] == 0


def test_delivery_history_failure_rolls_back_confirmation(db):
    token = claim_reminder(db, 1, "2026-12")

    assert transition_reminder(
        db, token, "processing", "sending"
    )

    with db:
        db.execute(
            """CREATE TRIGGER reject_reminder_history
               BEFORE INSERT ON reminder_dispatches
               BEGIN
                   SELECT RAISE(ABORT, 'Simulated history failure');
               END"""
        )

    with pytest.raises(sqlite3.IntegrityError):
        confirm_reminder_delivery(
            db, token, 1, "2026-12", "teste@example.com"
        )

    claim = db.execute(
        "SELECT status FROM membership_reminder_claims WHERE claim_token=?",
        (token,),
    ).fetchone()

    assert claim["status"] == "sending"


from datetime import date
from unittest.mock import Mock, patch

from src.services.email_reminders import (
    dispatch_reminders,
    get_reminder_settings,
)


TODAY = date(2026, 12, 11)

CONFIG = {
    "MEMBERSHIP_PIX_ENABLED": True,
    "EXTERNAL_PAYMENTS_ENABLED": True,
}

PIX = {
    "amount_cents": 18000,
    "payload": "PIX-SIMULADO",
    "expiration": "18/12/2026",
}


def dispatch(db, sender, config=None):
    return dispatch_reminders(
        db,
        get_reminder_settings(db),
        "sender@example.com",
        "test-password",
        TODAY,
        sender,
        config=config,
    )


def test_dispatch_with_pix(db):
    sender = Mock()

    with patch(
        "src.services.email_reminders.prepare_membership_reminder_pix",
        return_value=PIX,
    ), patch(
        "src.services.email_reminders.send_player_push"
    ):
        result = dispatch(db, sender, CONFIG)

    assert result["sent"] == 1
    sender.assert_called_once()
    assert sender.call_args.kwargs["pix"] == PIX


def test_dispatch_without_pix(db):
    sender = Mock()

    with patch(
        "src.services.email_reminders.send_player_push"
    ):
        result = dispatch(db, sender)

    assert result["sent"] == 1
    sender.assert_called_once()
    assert "pix" not in sender.call_args.kwargs


def test_dispatch_blocks_existing_claim(db):
    assert claim_reminder(db, 1, "2026-12")

    sender = Mock()
    result = dispatch(db, sender, CONFIG)

    assert result["skipped"] == 1
    sender.assert_not_called()


def test_dispatch_uncertain_delivery_blocks_retry(db):
    sender = Mock(side_effect=TimeoutError("SMTP timeout"))

    with patch(
        "src.services.email_reminders.prepare_membership_reminder_pix",
        return_value=PIX,
    ):
        first = dispatch(db, sender, CONFIG)
        second = dispatch(db, sender, {})

    assert first["failed"] == 1
    assert second["skipped"] == 1
    sender.assert_called_once()

    row = db.execute(
        "SELECT status FROM membership_reminder_claims"
    ).fetchone()

    assert row["status"] == "uncertain"


def test_dispatch_push_failure_preserves_sent_history(db):
    sender = Mock()

    with patch(
        "src.services.email_reminders.prepare_membership_reminder_pix",
        return_value=PIX,
    ), patch(
        "src.services.email_reminders.send_player_push",
        side_effect=RuntimeError("Push failure"),
    ):
        result = dispatch(db, sender, CONFIG)

    assert result["sent"] == 1
    assert result["failed"] == 0

    history = db.execute(
        "SELECT status FROM reminder_dispatches"
    ).fetchone()

    assert history["status"] == "sent"


def test_dispatch_batch_continuation(db):
    with db:
        for player_id in (2, 3):
            db.execute(
                """INSERT INTO players
                   (id,name,email,active,membership_type,football_join_date)
                   VALUES (?,?,?,1,'regular','2025-01-01')""",
                (
                    player_id,
                    f"Teste {player_id}",
                    f"teste{player_id}@example.com",
                ),
            )

    sender = Mock()
    settings = get_reminder_settings(db)

    with patch(
        "src.services.email_reminders.send_player_push"
    ):
        results = [
            dispatch_reminders(
                db, settings,
                "sender@example.com",
                "test-password",
                TODAY,
                sender,
                config={},
                limit=1,
            )
            for _ in range(4)
        ]

    assert [result["sent"] for result in results] == [1, 1, 1, 0]
    assert sender.call_count == 3

    recipients = [
        call.args[2] for call in sender.call_args_list
    ]

    assert len(set(recipients)) == 3

    assert db.execute(
        "SELECT COUNT(*) FROM reminder_dispatches WHERE status='sent'"
    ).fetchone()[0] == 3


@pytest.mark.parametrize("limit", [0, -1, 101, True, "1"])
def test_invalid_batch_limit(db, limit):
    with pytest.raises(ValueError):
        dispatch_reminders(
            db,
            get_reminder_settings(db),
            "sender@example.com",
            "test-password",
            TODAY,
            Mock(),
            limit=limit,
        )
