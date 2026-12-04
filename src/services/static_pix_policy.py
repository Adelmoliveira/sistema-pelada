"""Permanent protection against reusing legacy static Pix details."""

from contextlib import contextmanager


class StaticPixPolicyError(RuntimeError):
    """The policy could not be evaluated safely."""


SAFE_REMINDER_SUBJECT = "Pendência financeira - Peladeiros GPCTA"
SAFE_REMINDER_BODY = """Prezado Peladeiro **{{ nome }}**,

Identificamos pendências financeiras junto ao GPCTA.

**Período pendente:** {{ meses }} de {{ ano }}
**Total pendente:** **{{ total }}**

Para consultar seus débitos e realizar o pagamento, acesse exclusivamente:
https://gpcta.com.br

Utilize somente as opções de pagamento disponibilizadas pelo sistema.

Atenciosamente,
Diretoria do GPCTA."""


def legacy_static_pix_blocked(db):
    """Return the permanent fail-closed decision derived from server state."""
    savepoint = "static_pix_policy"
    savepoint_created = False
    try:
        db.execute(f"SAVEPOINT {savepoint}")
        savepoint_created = True
        marker = db.execute(
            """SELECT 1 FROM payment_provider_audit
               WHERE provider='mercadopago' AND action='activate' AND success=TRUE
               LIMIT 1"""
        ).fetchone()
        active = db.execute(
            """SELECT 1 FROM payment_provider_accounts
               WHERE provider='mercadopago' AND status='active' LIMIT 1"""
        ).fetchone()
    except Exception as exc:
        if savepoint_created:
            db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            db.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise StaticPixPolicyError(
            "Não foi possível verificar com segurança a política do Pix legado."
        ) from exc
    else:
        db.execute(f"RELEASE SAVEPOINT {savepoint}")
    return bool(marker or active)


def reminder_templates(db, settings):
    """Return controlled templates after activation, preserving stored history."""
    if legacy_static_pix_blocked(db):
        return SAFE_REMINDER_SUBJECT, SAFE_REMINDER_BODY, True
    return settings["subject"], settings["body"], False


@contextmanager
def legacy_static_pix_disclosure_guard(db):
    """Serialize the final policy check and static-payload disclosure."""
    nested = bool(getattr(db.conn, "in_transaction", False))
    try:
        if db.is_postgres:
            if not nested:
                db.execute("BEGIN")
            db.execute(
                "SELECT pg_advisory_xact_lock(hashtext(?))",
                ("payment-provider:mercadopago",),
            )
        elif not nested:
            db.execute("BEGIN IMMEDIATE")
        yield legacy_static_pix_blocked(db)
        if not nested:
            db.commit()
    except Exception:
        if not nested:
            db.rollback()
        raise
