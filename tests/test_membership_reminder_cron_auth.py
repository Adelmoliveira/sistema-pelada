
import pytest
from flask import Flask
from unittest.mock import patch

from src.routes.finance import bp


@pytest.fixture
def cron_app():
    app = Flask(__name__)
    app.config.update(
        TESTING=True,
        CRON_ENABLED=True,
        CRON_SECRET="general-test-secret",
        MEMBERSHIP_REMINDER_CRON_SECRET="membership-test-secret",
    )
    app.register_blueprint(bp)
    return app


@pytest.mark.parametrize(
    "query,secret,expected",
    [
        ("", "general-test-secret", 200),
        ("?batch=1", "membership-test-secret", 200),
        ("?batch=1", "general-test-secret", 401),
        ("", "membership-test-secret", 401),
        ("?batch=1", "invalid", 401),
        ("?batch=1", "", 401),
        ("", "", 401),
    ],
)
def test_cron_secret_isolation(cron_app, query, secret, expected):
    with patch(
        "src.routes.finance.get_db"
    ), patch(
        "src.routes.finance.get_reminder_settings",
        return_value={"enabled": False},
    ), patch(
        "src.routes.finance.send_birthday_notifications",
        return_value=0,
    ) as birthdays, patch(
        "src.routes.finance.send_transfer_window_notifications",
        return_value=0,
    ) as transfers:
        response = cron_app.test_client().get(
            "/cron/payment-reminders" + query,
            headers={"Authorization": f"Bearer {secret}"},
        )

    assert response.status_code == expected

    if query or expected == 401:
        birthdays.assert_not_called()
        transfers.assert_not_called()


def test_missing_membership_secret(cron_app):
    cron_app.config["MEMBERSHIP_REMINDER_CRON_SECRET"] = None

    response = cron_app.test_client().get(
        "/cron/payment-reminders?batch=1",
        headers={"Authorization": "Bearer membership-test-secret"},
    )

    assert response.status_code == 401


def test_membership_cron_disabled(cron_app):
    cron_app.config["CRON_ENABLED"] = False

    response = cron_app.test_client().get(
        "/cron/payment-reminders?batch=1",
        headers={"Authorization": "Bearer membership-test-secret"},
    )

    assert response.status_code == 403


def test_membership_secret_cannot_access_weekly_cron(cron_app):
    with patch("src.routes.finance.get_db") as get_db:
        get_db.return_value.execute.return_value.fetchone.return_value = None

        response = cron_app.test_client().get(
            "/cron/weekly-tribute",
            headers={"Authorization": "Bearer membership-test-secret"},
        )

    assert response.status_code == 401


def test_local_environment_removes_membership_secret():
    from src.environment import sanitize_local_environment

    environ = {
        "MEMBERSHIP_REMINDER_CRON_SECRET": "test-secret",
        "CRON_SECRET": "general-secret",
        "APP_ENV": "local",
    }

    sanitize_local_environment(environ)

    assert environ == {"APP_ENV": "local"}
