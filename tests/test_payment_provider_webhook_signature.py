import hashlib
import hmac
import unittest

from datetime import datetime, timezone

from src.services.payment_provider_webhook_verification import (
    validate_verification_signature,
)


class VerificationSignatureTests(unittest.TestCase):

    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.secret = "verification-secret"
        self.order_id = "ORD-VERIFICATION"
        self.request_id = "request-verification"

    def sign(self, timestamp):
        manifest = (
            f"id:{self.order_id.lower()};"
            f"request-id:{self.request_id};"
            f"ts:{timestamp};"
        )

        digest = hmac.new(
            self.secret.encode(),
            manifest.encode(),
            hashlib.sha256,
        ).hexdigest()

        return f"ts={timestamp},v1={digest}"

    def validate(self, header, **overrides):
        values = {
            "x_signature": header,
            "x_request_id": self.request_id,
            "data_id": self.order_id,
            "secret": self.secret,
            "now": self.now,
        }

        values.update(overrides)

        return validate_verification_signature(**values)

    def current_header(self):
        return self.sign(
            int(self.now.timestamp() * 1000)
        )

    def test_valid_milliseconds(self):
        self.assertTrue(
            self.validate(self.current_header())
        )

    def test_valid_seconds(self):
        header = self.sign(
            int(self.now.timestamp())
        )

        self.assertTrue(self.validate(header))

    def test_expired_signature(self):
        header = self.sign(
            int((self.now.timestamp() - 301) * 1000)
        )

        self.assertFalse(self.validate(header))

    def test_future_signature(self):
        header = self.sign(
            int((self.now.timestamp() + 301) * 1000)
        )

        self.assertFalse(self.validate(header))

    def test_wrong_secret(self):
        self.assertFalse(
            self.validate(
                self.current_header(),
                secret="wrong-secret",
            )
        )

    def test_changed_order(self):
        self.assertFalse(
            self.validate(
                self.current_header(),
                data_id="ORD-OTHER",
            )
        )

    def test_changed_request_id(self):
        self.assertFalse(
            self.validate(
                self.current_header(),
                x_request_id="another-request",
            )
        )

    def test_missing_signature(self):
        self.assertFalse(self.validate(""))

    def test_missing_request_id(self):
        self.assertFalse(
            self.validate(
                self.current_header(),
                x_request_id="",
            )
        )

    def test_invalid_timestamp(self):
        self.assertFalse(
            self.validate(self.sign("invalid"))
        )

    def test_duplicate_timestamp(self):
        header = self.current_header() + ",ts=123"

        self.assertFalse(self.validate(header))

    def test_duplicate_signature(self):
        header = self.current_header() + ",v1=123"

        self.assertFalse(self.validate(header))

    def test_invalid_signature_format(self):
        self.assertFalse(
            self.validate("ts=123,v1=invalid")
        )


if __name__ == "__main__":
    unittest.main()
