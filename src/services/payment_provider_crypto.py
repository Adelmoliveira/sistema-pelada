"""Authenticated encryption for payment-provider credentials.

The dedicated key must be supplied externally. This module deliberately has
no fallback to Flask's session SECRET_KEY and never logs secret material.
"""

import base64
import hashlib
import os
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


ALGORITHM = "AES-256-GCM"
KEY_ENVIRONMENT_VARIABLE = "PAYMENT_CREDENTIALS_ENCRYPTION_KEY"


class CredentialEncryptionError(ValueError):
    """Raised when credential encryption configuration or data is invalid."""


@dataclass(frozen=True)
class EncryptedSecret:
    ciphertext: bytes
    nonce: bytes
    algorithm: str
    key_id: str


def generate_key():
    """Return a URL-safe base64 key suitable for external secret storage."""
    return base64.urlsafe_b64encode(AESGCM.generate_key(bit_length=256)).decode("ascii")


def _decode_key(encoded_key):
    if not encoded_key or not isinstance(encoded_key, str):
        raise CredentialEncryptionError(
            f"{KEY_ENVIRONMENT_VARIABLE} não configurada."
        )
    try:
        key = base64.b64decode(encoded_key.encode("ascii"), altchars=b"-_", validate=True)
    except (ValueError, UnicodeEncodeError) as exc:
        raise CredentialEncryptionError(
            f"{KEY_ENVIRONMENT_VARIABLE} deve ser base64 URL-safe."
        ) from exc
    if len(key) != 32:
        raise CredentialEncryptionError(
            f"{KEY_ENVIRONMENT_VARIABLE} deve representar exatamente 32 bytes."
        )
    return key


def _context(provider, account_id, credential_version, secret_kind):
    if provider != "mercadopago":
        raise CredentialEncryptionError("Provedor de pagamento inválido.")
    if not isinstance(account_id, int) or account_id <= 0:
        raise CredentialEncryptionError("Identificador de conta inválido.")
    if not isinstance(credential_version, int) or credential_version <= 0:
        raise CredentialEncryptionError("Versão de credencial inválida.")
    if secret_kind not in {"access_token", "webhook_secret"}:
        raise CredentialEncryptionError("Tipo de segredo inválido.")
    return f"gpcta:{provider}:{account_id}:{credential_version}:{secret_kind}:v1".encode("utf-8")


class PaymentCredentialCipher:
    def __init__(self, encoded_key):
        self._key = _decode_key(encoded_key)
        self.key_id = hashlib.sha256(self._key).hexdigest()[:16]
        self._cipher = AESGCM(self._key)

    @classmethod
    def from_environment(cls, environ=None):
        values = os.environ if environ is None else environ
        return cls(values.get(KEY_ENVIRONMENT_VARIABLE))

    def encrypt(self, plaintext, *, provider, account_id, credential_version, secret_kind):
        if not isinstance(plaintext, str) or not plaintext:
            raise CredentialEncryptionError("Credencial vazia não pode ser cifrada.")
        nonce = os.urandom(12)
        aad = _context(provider, account_id, credential_version, secret_kind)
        ciphertext = self._cipher.encrypt(nonce, plaintext.encode("utf-8"), aad)
        return EncryptedSecret(ciphertext, nonce, ALGORITHM, self.key_id)

    def decrypt(self, encrypted, *, provider, account_id, credential_version, secret_kind):
        if encrypted.algorithm != ALGORITHM or encrypted.key_id != self.key_id:
            raise CredentialEncryptionError("Metadados de criptografia incompatíveis.")
        aad = _context(provider, account_id, credential_version, secret_kind)
        try:
            plaintext = self._cipher.decrypt(encrypted.nonce, encrypted.ciphertext, aad)
            return plaintext.decode("utf-8")
        except Exception as exc:
            raise CredentialEncryptionError("Credencial cifrada inválida.") from exc
