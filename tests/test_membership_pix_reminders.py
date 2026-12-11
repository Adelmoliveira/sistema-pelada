from unittest.mock import patch
from datetime import date

from src.services.email_reminders import (
    send_gmail,
    prepare_membership_reminder_pix,
)


PIX = {
    "amount_cents": 4500,
    "payload": "PIX-SIMULADO-TESTE",
    "expiration": "18/12/2026 as 10:00",
}


def build_message(pix=None):
    with patch(
        "src.services.email_reminders.smtplib.SMTP_SSL"
    ) as smtp:
        send_gmail(
            "sender@example.com",
            "test-password",
            "player@example.com",
            "Lembrete GPCTA",
            "Prezado **Peladeiro**. Total pendente: R$ 45,00",
            pix=pix,
        )

        return (
            smtp.return_value.__enter__.return_value
            .send_message.call_args.args[0]
        )


def test_original_email_layout_preserved():
    message = build_message()
    body = message.get_body(preferencelist=("html",)).get_content()

    assert "PELADEIROS GPCTA" in body
    assert "logo-gpcta.jpeg" in body
    assert "#07558c" in body
    assert "PIX-SIMULADO-TESTE" not in body
    assert "cid:" not in body


def test_pix_email_preserves_original_layout():
    message = build_message(PIX)
    body = message.get_body(preferencelist=("html",)).get_content()

    assert "PELADEIROS GPCTA" in body
    assert "logo-gpcta.jpeg" in body
    assert "PIX-SIMULADO-TESTE" in body
    assert "18/12/2026" in body
    assert "https://gpcta.com.br/mensalidades/" in body
    assert "R$ 45,00" in body


def test_qr_code_is_embedded_as_inline_png():
    message = build_message(PIX)
    body = message.get_body(preferencelist=("html",)).get_content()

    images = [
        part for part in message.walk()
        if part.get_content_type() == "image/png"
    ]

    assert len(images) == 1

    image = images[0]

    assert image.get_content_disposition() == "inline"

    cid = image["Content-ID"].strip("<>")

    assert f"cid:{cid}" in body
    assert image.get_payload(decode=True).startswith(
        bytes.fromhex("89504e470d0a1a0a")
    )


def test_plain_text_contains_pix_and_expiration():
    message = build_message(PIX)
    plain = message.get_body(preferencelist=("plain",)).get_content()

    assert "PIX-SIMULADO-TESTE" in plain
    assert "18/12/2026" in plain
    assert "https://gpcta.com.br/mensalidades/" in plain
    assert "R$ 45,00" in plain


def test_pix_disabled_does_not_call_payment_provider():
    config = {
        "MEMBERSHIP_PIX_ENABLED": False,
        "EXTERNAL_PAYMENTS_ENABLED": True,
    }

    with patch(
        "src.services.membership_payments.create_membership_pix_charge"
    ) as service:
        result = prepare_membership_reminder_pix(
            None, config, {}, date(2026, 12, 11)
        )

    assert result is None
    service.assert_not_called()


def test_external_payments_disabled_does_not_create_pix():
    config = {
        "MEMBERSHIP_PIX_ENABLED": True,
        "EXTERNAL_PAYMENTS_ENABLED": False,
    }

    with patch(
        "src.services.membership_payments.create_membership_pix_charge"
    ) as service:
        result = prepare_membership_reminder_pix(
            None, config, {}, date(2026, 12, 11)
        )

    assert result is None
    service.assert_not_called()


def test_pix_payload_is_escaped_in_html():
    pix = dict(PIX, payload="<script>invalid</script>")
    message = build_message(pix)

    body = message.get_body(preferencelist=("html",)).get_content()

    assert "<script>invalid</script>" not in body
    assert "&lt;script&gt;" in body


from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest


CONFIG = {
    "MEMBERSHIP_PIX_ENABLED": True,
    "EXTERNAL_PAYMENTS_ENABLED": True,
}

TODAY = date(2026, 12, 11)

DEBTOR = {
    "id": 1,
    "email": "teste@example.com",
    "missing_months": [1, 3, 12],
    "amount_cents": 4500,
}


def pending_charge(**overrides):
    charge = {
        "id": 1,
        "player_id": 1,
        "status": "pending",
        "amount_cents": 4500,
        "provider_account_id": 1,
        "mercadopago_order_id": "ORDER-TEST",
        "mercadopago_payment_id": "PAYMENT-TEST",
        "payer_email": "teste@example.com",
        "qr_code": "PIX-SIMULADO",
        "expires_at": (
            datetime.now(timezone.utc) + timedelta(days=7)
        ).isoformat(),
    }

    charge.update(overrides)
    return charge


def test_reminder_uses_exact_pending_months():
    db = Mock()

    with patch(
        "src.services.membership_payments.create_membership_pix_charge",
        return_value=pending_charge(),
    ) as service:
        pix = prepare_membership_reminder_pix(
            db, CONFIG, DEBTOR, TODAY
        )

    service.assert_called_once_with(
        db,
        CONFIG,
        1,
        ["2026-01", "2026-03", "2026-12"],
        TODAY,
        origin="email",
    )

    assert pix is not None
    assert pix["amount_cents"] == 4500
    assert pix["payload"] == "PIX-SIMULADO"
    assert "Brasilia" in pix["expiration"]


@pytest.mark.parametrize("changes", [
    {"status": "requires_review"},
    {"status": "settled"},
    {"status": "expired"},
    {"amount_cents": 1500},
    {"player_id": 999},
    {"provider_account_id": None},
    {"mercadopago_order_id": None},
    {"mercadopago_payment_id": None},
    {"payer_email": "outro@example.com"},
    {"qr_code": None},
    {"expires_at": None},
    {"expires_at": "2020-01-01T00:00:00+00:00"},
])
def test_invalid_charge_is_not_included_in_email(changes):
    with patch(
        "src.services.membership_payments.create_membership_pix_charge",
        return_value=pending_charge(**changes),
    ):
        result = prepare_membership_reminder_pix(
            Mock(), CONFIG, DEBTOR, TODAY
        )

    assert result is None


def test_short_remaining_expiration_uses_normal_reminder():
    expires = (
        datetime.now(timezone.utc) + timedelta(minutes=30)
    ).isoformat()

    with patch(
        "src.services.membership_payments.create_membership_pix_charge",
        return_value=pending_charge(expires_at=expires),
    ):
        result = prepare_membership_reminder_pix(
            Mock(), CONFIG, DEBTOR, TODAY
        )

    assert result is None


def test_provider_failure_uses_normal_reminder():
    db = Mock()

    with patch(
        "src.services.membership_payments.create_membership_pix_charge",
        side_effect=TimeoutError("Simulated timeout"),
    ) as service:
        result = prepare_membership_reminder_pix(
            db, CONFIG, DEBTOR, TODAY
        )

    assert result is None
    service.assert_called_once()
    db.rollback.assert_called_once()
