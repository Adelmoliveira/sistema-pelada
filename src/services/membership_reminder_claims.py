"""Persistent concurrency protection for membership reminders."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4


def claim_reminder(db, player_id, period):
    token = uuid4().hex
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=15)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    with db:
        db.execute(
            """INSERT INTO membership_reminder_claims
               (player_id, period, claim_token, status)
               VALUES (?, ?, ?, 'processing')
               ON CONFLICT(player_id, period) DO UPDATE SET
                   claim_token=excluded.claim_token,
                   status='processing',
                   updated_at=CURRENT_TIMESTAMP
               WHERE membership_reminder_claims.status='failed'
                  OR (
                      membership_reminder_claims.status='processing'
                      AND membership_reminder_claims.updated_at < ?
                  )""",
            (player_id, period, token, cutoff),
        )

        row = db.execute(
            """SELECT claim_token, status
               FROM membership_reminder_claims
               WHERE player_id=? AND period=?""",
            (player_id, period),
        ).fetchone()

        if (
            row
            and row["claim_token"] == token
            and row["status"] == "processing"
        ):
            return token

    return None


def transition_reminder(db, token, expected, target):
    allowed = {
        ("processing", "sending"),
        ("processing", "failed"),
        ("sending", "sent"),
        ("sending", "uncertain"),
    }

    if (expected, target) not in allowed:
        raise ValueError("Invalid reminder transition.")

    with db:
        row = db.execute(
            """UPDATE membership_reminder_claims
               SET status=?, updated_at=CURRENT_TIMESTAMP
               WHERE claim_token=? AND status=?
               RETURNING id""",
            (target, token, expected),
        ).fetchone()

        return row is not None


def confirm_reminder_delivery(db, token, player_id, period, email):
    """Persist the delivery confirmation and history atomically."""

    with db:
        row = db.execute(
            """UPDATE membership_reminder_claims
               SET status='sent', updated_at=CURRENT_TIMESTAMP
               WHERE claim_token=? AND player_id=? AND period=?
                 AND status='sending'
               RETURNING id""",
            (token, player_id, period),
        ).fetchone()

        if row is None:
            raise RuntimeError("Reminder delivery state conflict.")

        db.execute(
            """INSERT INTO reminder_dispatches
               (player_id,period,recipient_email,status,error_message)
               VALUES(?,?,?,'sent','')
               ON CONFLICT(player_id,period) DO UPDATE SET
                   recipient_email=excluded.recipient_email,
                   status='sent',
                   error_message='',
                   sent_at=CURRENT_TIMESTAMP""",
            (player_id, period, email),
        )
