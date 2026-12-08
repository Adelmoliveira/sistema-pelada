"""Small, explicit user-permission registry for high-risk administration."""

from contextlib import contextmanager


PAYMENT_PROVIDER_ACCOUNTS_ADMIN = "payment_provider_accounts_admin"
KNOWN_PERMISSIONS = {PAYMENT_PROVIDER_ACCOUNTS_ADMIN}


def has_permission(db, user_id, permission):
    if permission not in KNOWN_PERMISSIONS or not user_id:
        return False
    row = db.execute(
        """SELECT 1 FROM user_permissions p
           JOIN users u ON u.id=p.user_id
           WHERE p.user_id=? AND p.permission=?
             AND u.active=1 AND u.role='manager'""",
        (user_id, permission),
    ).fetchone()
    return row is not None


@contextmanager
def _transaction(db):
    sqlite_state = getattr(db.conn, "in_transaction", None)
    if sqlite_state is not None:
        nested = bool(sqlite_state)
    else:
        getter = getattr(db.conn, "get_transaction_status", None)
        info = getattr(db.conn, "info", None)
        nested = int(getter() if getter else getattr(info, "transaction_status", 0)) != 0
    if nested:
        db.execute("SAVEPOINT user_permission_transfer")
    elif db.is_postgres:
        db.execute("BEGIN")
    else:
        db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        if nested:
            db.execute("ROLLBACK TO SAVEPOINT user_permission_transfer")
            db.execute("RELEASE SAVEPOINT user_permission_transfer")
        else:
            db.rollback()
        raise
    else:
        if nested:
            db.execute("RELEASE SAVEPOINT user_permission_transfer")
        else:
            db.commit()


def transfer_permission(db, *, permission, from_user_id, to_user_id):
    """Atomically move a permission between active managers."""
    if permission not in KNOWN_PERMISSIONS:
        raise ValueError("Permissão desconhecida.")
    if int(from_user_id) == int(to_user_id):
        raise ValueError("Selecione outro gestor para receber a autorização.")
    with _transaction(db):
        if permission == PAYMENT_PROVIDER_ACCOUNTS_ADMIN:
            from src.services.payment_provider_accounts import (
                PaymentProviderAccountService,
                PaymentProviderAccountStateError,
            )

            provider_service = PaymentProviderAccountService(
                db,
                feature_enabled=True,
                environ={},
            )

            provider_service._lock_provider()

            try:
                provider_service.assert_no_pending_webhook_verification(
                    actor_user_id=from_user_id,
                )
            except PaymentProviderAccountStateError as exc:
                raise PermissionError(
                    "Conclua a verificacao pendente antes de "
                    "transferir a autorizacao."
                ) from exc

        suffix = " FOR UPDATE" if db.is_postgres else ""
        source = db.execute(
            "SELECT id FROM users WHERE id=? AND active=1 AND role='manager'" + suffix,
            (from_user_id,),
        ).fetchone()
        target = db.execute(
            "SELECT id FROM users WHERE id=? AND active=1 AND role='manager'" + suffix,
            (to_user_id,),
        ).fetchone()
        if source is None or not has_permission(db, from_user_id, permission):
            raise PermissionError("O gestor atual não possui esta autorização.")
        if target is None:
            raise ValueError("O novo responsável deve ser um gestor ativo.")
        db.execute(
            "DELETE FROM user_permissions WHERE user_id=? AND permission=?",
            (from_user_id, permission),
        )
        db.execute(
            """INSERT INTO user_permissions(user_id,permission,granted_by)
               VALUES(?,?,?) ON CONFLICT(user_id,permission) DO NOTHING""",
            (to_user_id, permission, from_user_id),
        )
        db.execute(
            """INSERT INTO user_permission_audit
               (permission,action,actor_user_id,target_user_id,previous_user_id)
               VALUES(?,'transfer',?,?,?)""",
            (permission, from_user_id, to_user_id, from_user_id),
        )


def assign_initial_or_recovery_permission(
    db, *, permission, target_user_id, deployment_reference
):
    """Explicitly assign an unowned permission during a controlled deployment.

    If an active manager already owns the permission, the PWA transfer flow must
    be used. Recovery is allowed only when every current holder is inactive or
    no longer a manager. No user is inferred from age or any other heuristic.
    """
    if permission not in KNOWN_PERMISSIONS:
        raise ValueError("Permissao desconhecida.")
    reference = (deployment_reference or "").strip()
    if not reference:
        raise ValueError("Informe a referencia auditavel da implantacao.")
    with _transaction(db):
        suffix = " FOR UPDATE" if db.is_postgres else ""
        target = db.execute(
            "SELECT id FROM users WHERE id=? AND active=1 AND role='manager'" + suffix,
            (target_user_id,),
        ).fetchone()
        if target is None:
            raise ValueError("O responsavel deve ser um gestor ativo.")
        holders = db.execute(
            """SELECT p.user_id,u.active,u.role
               FROM user_permissions p JOIN users u ON u.id=p.user_id
               WHERE p.permission=?""" + suffix,
            (permission,),
        ).fetchall()
        if any(bool(row["active"]) and row["role"] == "manager" for row in holders):
            raise PermissionError("Use a transferencia autenticada do PWA.")
        action = "recovery" if holders else "bootstrap"
        previous_user_id = holders[0]["user_id"] if len(holders) == 1 else None
        db.execute("DELETE FROM user_permissions WHERE permission=?", (permission,))
        db.execute(
            """INSERT INTO user_permissions(user_id,permission,granted_by)
               VALUES(?,?,NULL)""",
            (target_user_id, permission),
        )
        db.execute(
            """INSERT INTO user_permission_audit
               (permission,action,actor_user_id,target_user_id,previous_user_id,
                deployment_reference)
               VALUES(?,?,NULL,?,?,?)""",
            (permission, action, target_user_id, previous_user_id, reference),
        )
        return action
