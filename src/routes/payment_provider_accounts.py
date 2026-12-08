"""Administrative UI for Mercado Pago receiver accounts (pre-activation)."""

from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    g,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)
from werkzeug.security import check_password_hash

from src.db import get_db
from src.services.mercadopago import MercadoPagoError, get_current_user
from src.services.payment_provider_accounts import PaymentProviderAccountService
from src.services.user_permissions import (
    PAYMENT_PROVIDER_ACCOUNTS_ADMIN,
    has_permission,
    transfer_permission,
)


bp = Blueprint(
    "payment_provider_accounts",
    __name__,
    url_prefix="/administracao/mercado-pago",
)
MAX_VALIDATION_ATTEMPTS = 5
VALIDATION_WINDOW = timedelta(minutes=15)


@bp.after_request
def secure_admin_response(response):
    return _no_store(response)


def _service():
    return PaymentProviderAccountService(
        get_db(),
        feature_enabled=current_app.config.get(
            "MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED", False
        ),
        environ=current_app.config,
    )


def _request_id():
    return str(request.headers.get("X-Request-Id") or "")[:200]


def _source_ip():
    # Do not trust forwarded headers here; the platform can add them to logs,
    # but audit stores only Flask's direct peer value.
    return str(request.remote_addr or "")[:80]


def _no_store(response):
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def no_store(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        return _no_store(make_response(view(*args, **kwargs)))

    return wrapped


def account_admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not g.user or g.user["role"] != "manager" or not has_permission(
            get_db(), g.user["id"], PAYMENT_PROVIDER_ACCOUNTS_ADMIN
        ):
            if g.user:
                _service().record_administrative_attempt(
                    actor_user_id=g.user["id"],
                    operation="unauthorized_access",
                    success=False,
                    request_id=_request_id(),
                    source_ip=_source_ip(),
                )
                get_db().commit()
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def _feature_required():
    if not current_app.config.get("MERCADOPAGO_ACCOUNT_MANAGEMENT_ENABLED", False):
        abort(404)


def _reauthenticate(password):
    row = get_db().execute(
        "SELECT password_hash,password_required FROM users WHERE id=? AND active=1",
        (g.user["id"],),
    ).fetchone()
    return bool(
        row
        and row["password_required"]
        and check_password_hash(row["password_hash"], password or "")
    )


def _masked_email(value):
    email = str(value or "").strip()
    if "@" not in email:
        return ""
    local, domain = email.rsplit("@", 1)
    return f"{local[:1]}***@{domain}" if local and domain else ""


def _validation_attempts_exceeded(db, actor_user_id):
    rows = db.execute(
        """SELECT created_at FROM payment_provider_audit
           WHERE actor_user_id=?
             AND (
                 action IN ('create','validate','validation_failed')
                 OR (
                     action='change_attempt'
                     AND success=FALSE
                     AND CAST(details_json AS TEXT)
                         LIKE '%"registration_rejected"%'
                 )
             )
           ORDER BY id DESC LIMIT ?""",
        (actor_user_id, MAX_VALIDATION_ATTEMPTS),
    ).fetchall()
    threshold = datetime.now(timezone.utc) - VALIDATION_WINDOW
    recent = 0
    for row in rows:
        value = row["created_at"]
        try:
            parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            if parsed >= threshold:
                recent += 1
        except (TypeError, ValueError):
            continue
    return recent >= MAX_VALIDATION_ATTEMPTS


@bp.get("")
@account_admin_required
@no_store
def dashboard():
    _feature_required()
    db = get_db()
    from src.services.payment_provider_webhook_verification import (
        PaymentProviderWebhookVerificationService,
    )

    verification_service = (
        PaymentProviderWebhookVerificationService.from_config(
            db,
            current_app.config,
        )
    )

    g.mp_verification_schema_available = (
        verification_service.schema_available()
    )

    g.mp_verifications = {}

    if g.mp_verification_schema_available:
        verification_rows = db.execute(
            """SELECT id, account_id, requested_by,
                      status, created_at, expires_at,
                      verified_at, provider_order_id,
                      CASE
                          WHEN expires_at<=CURRENT_TIMESTAMP
                          THEN 1 ELSE 0
                      END AS is_expired,
                      CASE
                          WHEN payer_email IS NOT NULL
                          THEN 1 ELSE 0
                      END AS external_attempt
               FROM payment_provider_webhook_verifications
               ORDER BY id DESC"""
        ).fetchall()

        for verification in verification_rows:
            account_id = verification["account_id"]

            if account_id not in g.mp_verifications:
                g.mp_verifications[account_id] = dict(verification)

    accounts = db.execute(
        """SELECT a.*,creator.name created_by_name,validator.name validated_by_name,
                  activator.name activated_by_name
           FROM payment_provider_accounts a
           LEFT JOIN users creator ON creator.id=a.created_by
           LEFT JOIN users validator ON validator.id=a.validated_by
           LEFT JOIN users activator ON activator.id=a.activated_by
           WHERE a.provider='mercadopago'
           ORDER BY a.created_at DESC,a.id DESC"""
    ).fetchall()
    audit = db.execute(
        """SELECT a.action,a.success,a.created_at,a.account_id,u.name actor_name
           FROM payment_provider_audit a
           JOIN users u ON u.id=a.actor_user_id
           WHERE a.provider='mercadopago'
           ORDER BY a.id DESC LIMIT 30"""
    ).fetchall()
    managers = db.execute(
        """SELECT id,name,username FROM users
           WHERE role='manager' AND active=1 AND id<>? ORDER BY name""",
        (g.user["id"],),
    ).fetchall()
    active = next((account for account in accounts if account["status"] == "active"), None)
    return render_template(
        "payment_provider_accounts.html",
        accounts=[
            account for account in accounts
            if account["status"] != "disabled"
            or request.args.get("excluidas") == "1"
        ],
        show_disabled=request.args.get("excluidas") == "1",
        disabled_count=sum(
            1 for account in accounts
            if account["status"] == "disabled"
        ),
        active_account=active,
        audit=audit,
        managers=managers,
        webhook_url="https://gpcta.com.br/webhooks/mercadopago",
    )


@bp.post("/validar")
@account_admin_required
@no_store
def create_and_validate():
    _feature_required()
    db = get_db()
    service = _service()
    if not _reauthenticate(request.form.get("current_password")):
        service.record_administrative_attempt(
            actor_user_id=g.user["id"],
            operation="reauthenticate",
            success=False,
            request_id=_request_id(),
            source_ip=_source_ip(),
        )
        db.commit()
        flash("Senha atual inválida.", "danger")
        return redirect(url_for("payment_provider_accounts.dashboard"), code=303)
    if _validation_attempts_exceeded(db, g.user["id"]):
        service.record_administrative_attempt(
            actor_user_id=g.user["id"],
            operation="reauthenticate",
            success=False,
            request_id=_request_id(),
            source_ip=_source_ip(),
        )
        db.commit()
        return "Limite temporário de validações atingido.", 429

    access_token = request.form.get("access_token", "")
    webhook_secret = request.form.get("webhook_secret", "")
    try:
        try:
            identity = get_current_user(access_token)
            provider_user_id = str(identity.get("id") or "").strip()
            if not provider_user_id:
                raise MercadoPagoError("Identidade ausente.")
        except MercadoPagoError:
            identity = None

        with service._transaction():
            account_id = service.create_account(
                display_name=request.form.get("display_name", ""),
                access_token=access_token,
                webhook_secret=webhook_secret,
                actor_user_id=g.user["id"],
                request_id=_request_id(),
                source_ip=_source_ip(),
            )

            if identity is not None:
                service.record_identity_validation(
                    account_id,
                    actor_user_id=g.user["id"],
                    success=True,
                    provider_user_id=provider_user_id,
                    provider_email_masked=_masked_email(identity.get("email")),
                    request_id=_request_id(),
                    source_ip=_source_ip(),
                )
            else:
                service.record_identity_validation(
                    account_id,
                    actor_user_id=g.user["id"],
                    success=False,
                    request_id=_request_id(),
                    source_ip=_source_ip(),
                )

        if identity is not None:
            flash("Conta cadastrada e identidade recebedora validada.", "success")
        else:
            flash("O Mercado Pago nao validou o Access Token informado.", "danger")
        db.commit()
    except Exception as exc:
        db.rollback()

        service.record_administrative_attempt(
            actor_user_id=g.user["id"],
            operation="registration_rejected",
            success=False,
            request_id=_request_id(),
            source_ip=_source_ip(),
        )
        db.commit()

        # Configuration/state messages are safe and contain no provider data;
        # unexpected errors remain generic and are never logged with form data.
        from src.services.payment_provider_accounts import PaymentProviderAccountError

        if isinstance(exc, PaymentProviderAccountError):
            flash(str(exc), "danger")
        else:
            flash("Não foi possível cadastrar a conta agora.", "danger")
    finally:
        access_token = ""
        webhook_secret = ""
    return redirect(url_for("payment_provider_accounts.dashboard"), code=303)


@bp.post("/transferir-autorizacao")
@account_admin_required
@no_store
def transfer_authority():
    _feature_required()
    service = _service()
    if not _reauthenticate(request.form.get("current_password")):
        service.record_administrative_attempt(
            actor_user_id=g.user["id"],
            operation="reauthenticate",
            success=False,
            request_id=_request_id(),
            source_ip=_source_ip(),
        )
        get_db().commit()
        flash("Senha atual inválida.", "danger")
        return redirect(url_for("payment_provider_accounts.dashboard"), code=303)
    try:
        target_id = int(request.form.get("target_manager_id", ""))
        transfer_permission(
            get_db(),
            permission=PAYMENT_PROVIDER_ACCOUNTS_ADMIN,
            from_user_id=g.user["id"],
            to_user_id=target_id,
        )
        service.record_administrative_attempt(
            actor_user_id=g.user["id"],
            operation="transfer_permission",
            success=True,
            request_id=_request_id(),
            source_ip=_source_ip(),
        )
        get_db().commit()
        flash("Autorização transferida para o novo gestor.", "success")
        return redirect(url_for("finance.dashboard"), code=303)
    except (TypeError, ValueError, PermissionError):
        service.record_administrative_attempt(
            actor_user_id=g.user["id"],
            operation="transfer_permission",
            success=False,
            request_id=_request_id(),
            source_ip=_source_ip(),
        )
        get_db().commit()
        flash("Não foi possível transferir a autorização.", "danger")
        return redirect(url_for("payment_provider_accounts.dashboard"), code=303)


@bp.post("/<int:account_id>/excluir")
@account_admin_required
@no_store
def disable_account(account_id):
    _feature_required()
    db = get_db()
    service = _service()
    actor_id = g.user["id"]

    attempts = db.execute(
        """SELECT created_at FROM payment_provider_audit
           WHERE actor_user_id=? AND action='change_attempt'
             AND success=FALSE
           ORDER BY id DESC LIMIT ?""",
        (actor_id, MAX_VALIDATION_ATTEMPTS),
    ).fetchall()

    threshold = datetime.now(timezone.utc) - VALIDATION_WINDOW
    recent = 0

    for row in attempts:
        value = row["created_at"]
        try:
            parsed = (
                value if isinstance(value, datetime)
                else datetime.fromisoformat(str(value))
            )
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            if parsed >= threshold:
                recent += 1
        except (TypeError, ValueError):
            continue

    if recent >= MAX_VALIDATION_ATTEMPTS:
        return "Limite temporario de tentativas atingido.", 429

    if not _reauthenticate(request.form.get("current_password")):
        service.record_administrative_attempt(
            actor_user_id=actor_id,
            operation="reauthenticate",
            success=False,
            request_id=_request_id(),
            source_ip=_source_ip(),
        )
        db.commit()
        flash("Senha atual invalida.", "danger")
        return redirect(
            url_for("payment_provider_accounts.dashboard"),
            code=303,
        )

    from src.services.payment_provider_accounts import (
        PaymentProviderAccountError,
    )

    try:
        service.disable_account(
            account_id,
            actor_user_id=actor_id,
            request_id=_request_id(),
            source_ip=_source_ip(),
        )
        db.commit()
        flash("Conta excluida com sucesso.", "success")

    except Exception as exc:
        db.rollback()

        account = db.execute(
            """SELECT id FROM payment_provider_accounts
               WHERE id=? AND provider='mercadopago'""",
            (account_id,),
        ).fetchone()

        service.record_administrative_attempt(
            actor_user_id=actor_id,
            operation="disable_account",
            success=False,
            account_id=account["id"] if account else None,
            request_id=_request_id(),
            source_ip=_source_ip(),
        )
        db.commit()

        if isinstance(exc, PaymentProviderAccountError):
            flash(str(exc), "danger")
        else:
            flash("Nao foi possivel excluir a conta.", "danger")

    return redirect(
        url_for("payment_provider_accounts.dashboard"),
        code=303,
    )


@bp.post("/<int:account_id>/verificar-webhook")
@account_admin_required
@no_store
def manage_webhook_verification(account_id):
    _feature_required()

    from src.services.payment_provider_accounts import (
        PaymentProviderAccountError,
        PaymentProviderAccountStateError,
    )
    from src.services.payment_provider_webhook_verification import (
        PaymentProviderWebhookVerificationService,
    )

    db = get_db()
    service = _service()
    verification = PaymentProviderWebhookVerificationService(
        service
    )

    actor_id = g.user["id"]
    operation = request.form.get("operation", "")

    if operation not in ("start", "recover", "close", "pix", "activate", "static_pix"):
        abort(400)

    if not verification.schema_available():
        return "Infraestrutura de verificacao indisponivel.", 503

    def back():
        return redirect(
            url_for("payment_provider_accounts.dashboard"),
            code=303,
        )

    def audit(success):
        service.record_administrative_attempt(
            actor_user_id=actor_id,
            operation="webhook_admin_" + operation,
            success=success,
            request_id=_request_id(),
            source_ip=_source_ip(),
        )

    try:
        with service._transaction():
            service._lock_provider()

            verification._require_authorized_actor(actor_id)

            attempts = db.execute(
                """SELECT created_at
                   FROM payment_provider_audit
                   WHERE actor_user_id=?
                     AND action='change_attempt'
                     AND CAST(details_json AS TEXT)
                         LIKE ?
                   ORDER BY id DESC LIMIT ?""",
                (actor_id, "%webhook_admin_%", MAX_VALIDATION_ATTEMPTS),
            ).fetchall()

            threshold = (
                datetime.now(timezone.utc) - VALIDATION_WINDOW
            )

            recent = 0

            for row in attempts:
                value = row["created_at"]

                parsed = (
                    value if isinstance(value, datetime)
                    else datetime.fromisoformat(str(value))
                )

                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)

                if parsed >= threshold:
                    recent += 1

            if recent >= MAX_VALIDATION_ATTEMPTS:
                abort(429)

            if not _reauthenticate(
                request.form.get("current_password")
            ):
                audit(False)
                authorized = False
            else:
                authorized = True
                audit(True)

        db.commit()

        if not authorized:
            flash("Senha atual invalida.", "danger")
            return back()

        account = db.execute(
            """SELECT id, status, identity_verified_at,
                      webhook_verified_at
               FROM payment_provider_accounts
               WHERE id=? AND provider='mercadopago'""",
            (account_id,),
        ).fetchone()

        if account is None:
            db.rollback()
            abort(404)

        if (
            (account["status"] != "validated"
             and not (operation == "static_pix" and account["status"] == "active"))
            or not account["identity_verified_at"]
        ):
            raise PaymentProviderAccountStateError(
                "Conta indisponivel para verificacao."
            )

        if operation == "static_pix":
            from src.services.static_pix_policy import validate_static_pix
            try:
                key, name, city = validate_static_pix(request.form.get("pix_key"),
                    request.form.get("merchant_name"), request.form.get("merchant_city"))
            except ValueError:
                flash("Dados Pix invalidos.", "danger")
                return back()
            if request.form.get("confirm_owner") != "yes":
                abort(400)
            with service._transaction():
                service._lock_provider()
                verification._require_authorized_actor(actor_id)
                target = service._locked_account(account_id)
                if target["status"] not in ("validated", "active"):
                    raise PaymentProviderAccountStateError("Conta indisponivel.")
                db.execute("""INSERT INTO payment_provider_static_pix
                    (account_id,pix_key,merchant_name,merchant_city,updated_by) VALUES(?,?,?,?,?)
                    ON CONFLICT(account_id) DO UPDATE SET pix_key=excluded.pix_key,
                    merchant_name=excluded.merchant_name,merchant_city=excluded.merchant_city,
                    updated_by=excluded.updated_by,updated_at=CURRENT_TIMESTAMP""",
                    (account_id,key,name,city,actor_id))
                service._audit(account_id,"change_attempt",True,actor_id,
                    request_id=_request_id(),source_ip=_source_ip(),details={"operation":"static_pix_saved"})
            db.commit()
            flash("Pix estatico cadastrado. Confira o titular no banco antes de ativar.","success")
        elif operation == "pix":
            db.commit()
            result = verification.operational_pix(account_id, actor_user_id=actor_id,
                payer_email=request.form.get("payer_email", ""), request_id=_request_id(), source_ip=_source_ip())
            db.commit()
            if result.get("approved"):
                flash("Teste operacional aprovado.", "success")
            elif result.get("waiting"):
                flash("Nova Order criada. Aguarde o webhook e consulte novamente.", "info")
            else:
                return render_template("payment_provider_operational_pix.html", result=result, account_id=account_id)
        elif operation == "activate":
            if not current_app.config.get("MERCADOPAGO_ACTIVATION_ENABLED", False):
                abort(409)
            if request.form.get("confirm_activation") != "yes":
                abort(400)
            with service._transaction():
                service._lock_provider()
                verification._require_authorized_actor(actor_id)
                service.assert_no_pending_webhook_verification(account_id=account_id)
                service.activate_account(account_id, actor_user_id=actor_id,
                    request_id=_request_id(), source_ip=_source_ip())
            flash("Conta recebedora ativada.", "success")
        elif operation == "start":
            if account["webhook_verified_at"]:
                raise PaymentProviderAccountStateError(
                    "Webhook ja verificado."
                )

            payer_email = str(
                request.form.get("payer_email", "")
            ).strip()

            if (
                not payer_email
                or len(payer_email) > 254
                or payer_email.count("@") != 1
                or any(c.isspace() for c in payer_email)
            ):
                raise PaymentProviderAccountStateError(
                    "Email do pagador invalido."
                )

            db.commit()

            session = verification.start_verification(
                account_id,
                actor_user_id=actor_id,
                request_id=_request_id(),
                source_ip=_source_ip(),
            )

            db.commit()

            verification.create_verification_order(
                session["id"],
                actor_user_id=actor_id,
                payer_email=payer_email,
            )

            flash(
                "Order administrativa criada. "
                "Aguarde a notificacao do Mercado Pago.",
                "success",
            )

        else:
            session_id = request.form.get(
                "session_id",
                type=int,
            )

            session = db.execute(
                """SELECT id
                   FROM payment_provider_webhook_verifications
                   WHERE id=? AND account_id=?
                     AND requested_by=? AND status='pending'""",
                (session_id, account_id, actor_id),
            ).fetchone()

            if session is None:
                raise PaymentProviderAccountStateError(
                    "Sessao indisponivel para esta operacao."
                )

            db.commit()

            if operation == "recover":
                verification.recover_verification_order(
                    session_id,
                    actor_user_id=actor_id,
                    order_id=request.form.get(
                        "provider_order_id", ""
                    ).strip(),
                )

                flash(
                    "Order original recuperada.",
                    "success",
                )

            elif operation == "close":
                verification.close_expired_verification(
                    session_id,
                    actor_user_id=actor_id,
                    request_id=_request_id(),
                    source_ip=_source_ip(),
                    cancel_pending=False,
                )

                flash(
                    "Tentativa encerrada com confirmacao externa.",
                    "success",
                )

        db.commit()

    except (PaymentProviderAccountError, MercadoPagoError):
        db.rollback()
        audit(False)
        db.commit()

        flash(
            "Operacao nao concluida. Consulte a situacao "
            "da tentativa antes de realizar nova operacao.",
            "warning",
        )

    return back()


@bp.post("/<int:account_id>/ativar")
@account_admin_required
@no_store
def blocked_activation(account_id):
    _feature_required()
    db = get_db()
    account = db.execute(
        "SELECT id FROM payment_provider_accounts WHERE id=? AND provider='mercadopago'",
        (account_id,),
    ).fetchone()
    _service().record_administrative_attempt(
        actor_user_id=g.user["id"],
        operation="activate_blocked",
        success=False,
        account_id=account["id"] if account else None,
        request_id=_request_id(),
        source_ip=_source_ip(),
    )
    db.commit()
    return "Ativação indisponível até concluir integração financeira e homologação.", 409
