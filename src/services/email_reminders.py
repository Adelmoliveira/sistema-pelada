import html
import base64
import re
import smtplib
import ssl
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from email.message import EmailMessage
from email.utils import make_msgid

from src.utils import alphabetical_key, money
from src.services.push_notifications import send_player_push
from src.services.static_pix_policy import reminder_templates
from src.services.membership_payments import MONTHLY_FEE_CENTS


MONTH_NAMES = (
    "Janeiro", "Fevereiro", "Março", "Abril", "Maio", "Junho",
    "Julho", "Agosto", "Setembro", "Outubro", "Novembro", "Dezembro",
)

DEFAULT_REMINDER_SUBJECT = "Pendência financeira - Peladeiros GPCTA"
DEFAULT_REMINDER_BODY = """Prezado Peladeiro **{{ nome }}**,

Identificamos pendências financeiras junto ao GPCTA.

**Período pendente:** {{ meses }} de {{ ano }}
**Total pendente:** **{{ total }}**

Consulte as orientações oficiais da diretoria para regularização."""


def get_reminder_settings(db):
    settings = db.execute("SELECT * FROM reminder_settings ORDER BY id LIMIT 1").fetchone()
    if settings:
        return settings
    db.execute(
        "INSERT INTO reminder_settings(enabled,schedule_day,subject,body) VALUES(0,5,?,?)",
        (DEFAULT_REMINDER_SUBJECT, DEFAULT_REMINDER_BODY),
    )
    db.commit()
    return db.execute("SELECT * FROM reminder_settings ORDER BY id LIMIT 1").fetchone()


def outstanding_players(
    db, today, monthly_fee=MONTHLY_FEE_CENTS, *, player_id=None
):
    player_sql = (
        "SELECT id,name,email,football_join_date FROM players "
        "WHERE active=1 AND membership_type='regular'"
    )

    player_params = ()

    if player_id is not None:
        player_sql += " AND id=?"
        player_params = (player_id,)

    players = db.execute(
        player_sql, player_params
    ).fetchall()
    players = sorted(players, key=lambda player: alphabetical_key(player["name"]))
    paid_sql = (
        "SELECT player_id,month FROM membership_months "
        "WHERE month>=? AND month<=?"
    )

    paid_params = (
        f"{today.year}-01",
        f"{today.year}-{today.month:02d}",
    )

    if player_id is not None:
        paid_sql += " AND player_id=?"
        paid_params += (player_id,)

    paid_rows = db.execute(
        paid_sql, paid_params
    ).fetchall()
    paid = {}
    for row in paid_rows:
        paid.setdefault(row["player_id"], set()).add(int(row["month"][-2:]))

    debtors = []
    for player in players:
        raw_join = (player["football_join_date"] or "").strip()
        try:
            joined = date.fromisoformat(raw_join + "-01" if len(raw_join) == 7 else raw_join[:10])
            if joined.year > today.year:
                continue
            first_month = joined.month if joined.year == today.year else 1
        except (TypeError, ValueError):
            # Mantém compatibilidade com cadastros antigos sem data; novos
            # cadastros devem informar a apresentação antes da cobrança.
            first_month = 1
        missing = [month for month in range(first_month, today.month + 1) if month not in paid.get(player["id"], set())]
        if not missing:
            continue
        amount = len(missing) * monthly_fee
        debtors.append({
            "id": player["id"],
            "name": player["name"],
            "email": (player["email"] or "").strip(),
            "missing_months": missing,
            "missing_month_names": ", ".join(MONTH_NAMES[month - 1] for month in missing),
            "amount_cents": amount,
        })
    return debtors


def render_template_text(template, context):
    rendered = template
    for key, value in context.items():
        rendered = rendered.replace("{{ " + key + " }}", str(value))
        rendered = rendered.replace("{{" + key + "}}", str(value))
    return rendered


def reminder_context(debtor, today):
    amount = money(debtor["amount_cents"])
    return {
        "nome": debtor["name"],
        "ano": today.year,
        "mes": MONTH_NAMES[today.month - 1],
        "meses": debtor["missing_month_names"],
        "debito": amount,
        "total": amount,
    }


def markdown_email_html(body):
    escaped = html.escape(body)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    return "<div style=\"font-family:Arial,sans-serif;font-size:16px;line-height:1.55;color:#183042\">" + escaped.replace("\n", "<br>\n") + "</div>"


def membership_pix_email_content(pix, content_id):
    """Build the optional dynamic Pix section of the reminder."""
    amount = html.escape(money(pix["amount_cents"]))
    payload = html.escape(pix["payload"])
    expiration = html.escape(pix["expiration"])
    url = "https://gpcta.com.br/mensalidades/"

    return f"""
    <div style="margin:24px 0;padding:20px;border:1px solid #dce5eb;
                border-radius:12px;text-align:center">
        <h2 style="color:#07558c;margin-top:0">
            Realize o pagamento via Pix
        </h2>
        <img src="cid:{content_id}" alt="QR Code Pix"
             width="220" height="220"
             style="max-width:100%;height:auto">
        <p style="font-size:22px;font-weight:bold">{amount}</p>
        <p>Escaneie o QR Code com o aplicativo do seu banco.</p>
        <p style="text-align:left"><strong>Pix copia e cola:</strong></p>
        <div style="background:#f2f6f9;padding:12px;
                    text-align:left;word-break:break-all;
                    font-size:12px">{payload}</div>
        <p style="font-size:13px">Validade: {expiration}</p>
        <p>
            <a href="{url}"
               style="display:inline-block;background:#07558c;
                      color:#fff;padding:12px 20px;border-radius:8px;
                      text-decoration:none">
                Acessar minhas mensalidades
            </a>
        </p>
        <p style="font-size:14px">
            Ap&oacute;s a confirma&ccedil;&atilde;o do pagamento,
            suas mensalidades ser&atilde;o atualizadas automaticamente.
        </p>
        <p style="font-size:13px;color:#607d8b">
            Se o Pix estiver vencido, consulte suas mensalidades
            pelo sistema.
        </p>
    </div>
    """


def send_gmail(sender, app_password, recipient, subject, body, *, pix=None):
    sender = sender.strip()
    app_password = app_password.replace(" ", "").strip()
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    plain_body = body.replace("**", "")
    pix_html = ""
    qr_bytes = None
    content_id = None

    if pix is not None:
        from src.services.pix import generate_qrcode_base64

        content_id = make_msgid()
        qr_bytes = base64.b64decode(
            generate_qrcode_base64(pix["payload"]),
            validate=True,
        )

        pix_html = membership_pix_email_content(
            pix, content_id[1:-1]
        )

        plain_body += (
            "\\n\\nPagamento via Pix"
            + "\\nValor: " + money(pix["amount_cents"])
            + "\\nPix copia e cola: " + pix["payload"]
            + "\\nValidade: " + pix["expiration"]
            + "\\nhttps://gpcta.com.br/mensalidades/"
            + "\\nA baixa sera realizada automaticamente."
        )

    message.set_content(plain_body)
    html_body = f"""<div style="margin:0;background:#f2f6f9;padding:24px;font-family:Arial,sans-serif;color:#183247">
      <div style="max-width:620px;margin:auto;background:#fff;border-radius:14px;overflow:hidden;box-shadow:0 3px 12px #1232">
        <div style="background:#07558c;padding:20px;text-align:center"><img src="https://gpcta.com.br/static/logo-gpcta.jpeg" alt="Logo GPCTA" style="max-width:110px;max-height:90px;object-fit:contain"><h1 style="color:#fff;font-size:22px;margin:10px 0 0">PELADEIROS GPCTA</h1></div>
        <div style="padding:24px"><h2 style="margin-top:0;color:#07558c">Lembrete de pendência financeira</h2>{markdown_email_html(body)}{pix_html}
        <p style="margin-top:24px;color:#607d8b;font-size:13px">Mensagem enviada pelo sistema PELADEIROS GPCTA.</p></div>
      </div>
    </div>"""
    message.add_alternative(html_body, subtype="html")

    if qr_bytes is not None:
        message.get_payload()[-1].add_related(
            qr_bytes,
            maintype="image",
            subtype="png",
            cid=content_id,
            disposition="inline",
        )
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=20) as smtp:
        smtp.login(sender, app_password)
        smtp.send_message(message)


def send_gmail_html(sender, app_password, recipient, subject, body, html_body):
    """Send a message with a custom HTML layout and a plain-text fallback."""
    sender = sender.strip()
    app_password = app_password.replace(" ", "").strip()
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    message.add_alternative(html_body, subtype="html")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=20) as smtp:
        smtp.login(sender, app_password)
        smtp.send_message(message)


def prepare_membership_reminder_pix(db, config, debtor, today):
    """Prepare an optional Pix for the exact outstanding competencies."""

    if not config:
        return None

    if config.get("MEMBERSHIP_PIX_ENABLED") is not True:
        return None

    if config.get("EXTERNAL_PAYMENTS_ENABLED") is not True:
        return None

    from src.services.membership_payments import (
        create_membership_pix_charge,
    )

    months = [
        f"{today.year}-{month:02d}"
        for month in debtor["missing_months"]
    ]

    try:
        charge = create_membership_pix_charge(
            db,
            config,
            debtor["id"],
            months,
            today,
            origin="email",
        )

        if charge["status"] != "pending":
            return None

        if charge["amount_cents"] != debtor["amount_cents"]:
            return None

        if charge["player_id"] != debtor["id"]:
            return None

        if not charge["provider_account_id"]:
            return None

        if not charge["qr_code"] or not charge["expires_at"]:
            return None

        if not charge["mercadopago_order_id"]:
            return None

        if not charge["mercadopago_payment_id"]:
            return None

        if charge["payer_email"].strip().lower() != debtor["email"].strip().lower():
            return None

        expires = charge["expires_at"]

        if isinstance(expires, str):
            expires = datetime.fromisoformat(expires)

        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)

        if expires <= datetime.now(timezone.utc) + timedelta(hours=1):
            return None

        local_expiration = expires.astimezone(
            ZoneInfo("America/Sao_Paulo")
        )

        return {
            "amount_cents": charge["amount_cents"],
            "payload": charge["qr_code"],
            "expiration": local_expiration.strftime(
                "%d/%m/%Y as %H:%M"
            ) + " (horario de Brasilia)",
        }

    except Exception:
        db.rollback()
        return None


from src.services.membership_reminder_claims import (
    claim_reminder,
    transition_reminder,
    confirm_reminder_delivery,
)


def dispatch_reminders(
    db, settings, sender, app_password, today,
    send_func=send_gmail, *, config=None, limit=None,
    email_only=False
):
    result = {"sent": 0, "failed": 0, "skipped": 0, "without_email": 0}
    if limit is not None and (
        type(limit) is not int or not 1 <= limit <= 100
    ):
        raise ValueError("Invalid reminder batch limit.")

    attempted = 0
    period = today.strftime("%Y-%m")

    for debtor in outstanding_players(db, today):
        if not debtor["email"]:
            if email_only:
                result["without_email"] += 1
                continue

            if int(settings["push_enabled"] or 0):
                send_player_push(db, debtor["id"], "Mensalidade pendente", f"Você possui uma pendência de mensalidade no valor de {money(debtor['amount_cents'])}.", "/notificacoes")
            result["without_email"] += 1
            continue
        if limit is not None and attempted >= limit:
            if email_only:
                break
            continue

        existing = db.execute(
            "SELECT status FROM reminder_dispatches WHERE player_id=? AND period=?",
            (debtor["id"], period),
        ).fetchone()
        if existing and existing["status"] == "sent":
            result["skipped"] += 1
            continue

        current_debtor = next(
            (
                item for item in outstanding_players(
                    db, today, player_id=debtor["id"]
                )
                if item["id"] == debtor["id"]
            ),
            None,
        )

        if current_debtor is None or not current_debtor["email"]:
            result["skipped"] += 1
            continue

        debtor = current_debtor

        context = reminder_context(debtor, today)
        # Re-evaluate immediately before rendering each outbound message so an
        # activation that happened during a long batch switches the remainder
        # of that batch to the controlled template.
        subject_template, body_template, _ = reminder_templates(db, settings)
        subject = render_template_text(subject_template, context)
        body = render_template_text(body_template, context)
        sending_started = False

        claim_token = claim_reminder(
            db, debtor["id"], period
        )

        if claim_token is None:
            result["skipped"] += 1
            continue

        attempted += 1

        try:
            pix = prepare_membership_reminder_pix(
                db, config, debtor, today
            )

            latest_debtor = next(
                (
                    item for item in outstanding_players(
                    db, today, player_id=debtor["id"]
                )
                    if item["id"] == debtor["id"]
                ),
                None,
            )

            if (
                latest_debtor is None
                or latest_debtor["missing_months"] != debtor["missing_months"]
                or latest_debtor["amount_cents"] != debtor["amount_cents"]
                or latest_debtor["email"] != debtor["email"]
            ):
                if claim_token:
                    transition_reminder(
                        db, claim_token, "processing", "failed"
                    )

                result["skipped"] += 1
                continue

            subject_template, body_template, _ = reminder_templates(
                db, settings
            )
            subject = render_template_text(subject_template, context)
            body = render_template_text(body_template, context)

            if claim_token:
                sending_started = transition_reminder(
                    db, claim_token, "processing", "sending"
                )

                if not sending_started:
                    result["skipped"] += 1
                    continue

            if pix is not None:
                send_func(
                    sender, app_password, debtor["email"],
                    subject, body, pix=pix,
                )
            else:
                send_func(
                    sender, app_password, debtor["email"],
                    subject, body,
                )
            if claim_token:
                confirm_reminder_delivery(
                    db, claim_token, debtor["id"],
                    period, debtor["email"],
                )

            status, error = "sent", ""
            result["sent"] += 1
        except Exception as exc:
            if claim_token:
                db.rollback()

                if sending_started:
                    transition_reminder(
                        db, claim_token, "sending", "uncertain"
                    )
                else:
                    transition_reminder(
                        db, claim_token, "processing", "failed"
                    )

            status = "failed"
            error = type(exc).__name__ if claim_token else str(exc)[:500]
            result["failed"] += 1

        if not (claim_token and status == "sent"):
            db.execute(
                """INSERT INTO reminder_dispatches
                   (player_id,period,recipient_email,status,error_message)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(player_id,period) DO UPDATE SET
                     recipient_email=?,status=?,error_message=?,sent_at=CURRENT_TIMESTAMP""",
                (debtor["id"], period, debtor["email"], status, error,
                 debtor["email"], status, error),
            )
            db.commit()

        if status == "sent" and int(settings["push_enabled"] or 0):
            try:
                send_player_push(
                    db,
                    debtor["id"],
                    "Mensalidade pendente",
                    f"Voce possui uma pendencia de mensalidade no valor de {money(debtor['amount_cents'])}.",
                    "/notificacoes",
                )
            except Exception:
                db.rollback()

    return result
