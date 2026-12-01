"""Explicit bootstrap/recovery of the Mercado Pago administrative authority.

The command is a dry run unless ``--apply`` is supplied. It never chooses a
user automatically and records the supplied deployment reference atomically.
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import app
from src.db import get_db
from src.services.user_permissions import (
    PAYMENT_PROVIDER_ACCOUNTS_ADMIN,
    assign_initial_or_recovery_permission,
)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--target-username", required=True)
    parser.add_argument("--confirm-username", required=True)
    parser.add_argument("--deployment-reference", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.target_username != args.confirm_username:
        parser.error("a confirmacao deve ser identica ao usuario escolhido")

    with app.app_context():
        db = get_db()
        target = db.execute(
            """SELECT id,username,name FROM users
               WHERE username=? AND active=1 AND role='manager'""",
            (args.target_username,),
        ).fetchone()
        if target is None:
            parser.error("o destinatario deve ser um gestor ativo")
        print(f"Destinatario confirmado: {target['name']} ({target['username']})")
        if not args.apply:
            print("Simulacao concluida; nenhuma permissao foi alterada.")
            return
        action = assign_initial_or_recovery_permission(
            db,
            permission=PAYMENT_PROVIDER_ACCOUNTS_ADMIN,
            target_user_id=target["id"],
            deployment_reference=args.deployment_reference,
        )
        print(f"Operacao auditada concluida: {action}.")


if __name__ == "__main__":
    main()
