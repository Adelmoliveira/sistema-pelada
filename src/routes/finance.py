import hashlib
import hmac
import os
from datetime import date, datetime, timedelta
from email.utils import parseaddr

from flask import Blueprint, render_template, request, redirect, url_for, flash, current_app, jsonify, send_file, g
from src.db import get_db
from src.routes.auth import roles_allowed
from src.services.debtors_pdf import build_debtors_pdf
from src.services.email_reminders import dispatch_reminders, get_reminder_settings, outstanding_players, reminder_context, render_template_text, send_gmail
from src.services.cash_register import create_movement, get_session, session_summary
from src.services.finance_accounts import (
    ALL_CATEGORY_LABELS,
    ACCOUNT_LABELS as FINANCE_ACCOUNT_LABELS,
    MOVEMENT_CATEGORY_LABELS,
    create_finance_movement,
    finance_ledger_rows,
    finance_summary,
    latest_bar_balances,
)
from src.services.finance_ledger_pdf import build_finance_ledger_pdf
from src.services.monthly_sales_report import build_monthly_sales_pdf, monthly_sales_data
from src.services.payment_provider_accounts import (
    PaymentProviderAccountError,
    PaymentProviderAccountService,
)
from src.services.static_pix_policy import (
    StaticPixPolicyError,
    legacy_static_pix_blocked,
    reminder_templates,
)
from src.services.push_notifications import (
    send_birthday_notifications,
    send_transfer_window_notifications,
    send_weekly_tribute_notifications,
)
from src.utils import SAO_PAULO, alphabetical_key, money, brdate, cents, month_bounds, add_months, local_today
from src.services.membership_payments import MONTHLY_FEE_CENTS, membership_start_month as _membership_start_month
from src.services.membership_payments import (
    lock_membership_player,
    ensure_membership_months_not_reserved,
)

bp = Blueprint("finance", __name__)


@bp.after_request
def no_store_financial_reminders(response):
    if request.path.startswith("/finance/reminders") or request.path == "/cron/payment-reminders":
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
    return response
WEEKLY_TRIBUTE_SECRET_KEY = "weekly_tribute_cron_secret_hash"


def _cron_authorized():
    authorization = request.headers.get("Authorization", "")
    prefix = "Bearer "
    if not authorization.startswith(prefix):
        return False
    supplied = authorization[len(prefix):]
    general_secret = current_app.config.get("CRON_SECRET") or ""
    if general_secret and hmac.compare_digest(supplied, general_secret):
        return True
    return False


def _weekly_tribute_cron_authorized():
    authorization = request.headers.get("Authorization", "")
    prefix = "Bearer "
    if not authorization.startswith(prefix):
        return False
    supplied = authorization[len(prefix):]
    general_secret = current_app.config.get("CRON_SECRET") or ""
    if general_secret and hmac.compare_digest(supplied, general_secret):
        return True
    row = get_db().execute(
        "SELECT value FROM app_settings WHERE key=?", (WEEKLY_TRIBUTE_SECRET_KEY,)
    ).fetchone()
    expected_hash = (row["value"] if row else "") or ""
    supplied_hash = hashlib.sha256(supplied.encode("utf-8")).hexdigest()
    return bool(expected_hash) and hmac.compare_digest(supplied_hash, expected_hash)




def _finance_ledger_filters():
    today = local_today()
    start_text = request.args.get("start", today.replace(day=1).isoformat())
    end_text = request.args.get("end", today.isoformat())
    try:
        start = date.fromisoformat(start_text)
        end = date.fromisoformat(end_text)
        if start > end:
            raise ValueError
    except ValueError:
        start, end = today.replace(day=1), today
    account = request.args.get("account", "")
    category = request.args.get("category", "")
    query = request.args.get("q", "").strip()[:80]
    if account not in {"", *FINANCE_ACCOUNT_LABELS}:
        account = ""
    if category not in {"", *ALL_CATEGORY_LABELS}:
        category = ""
    return start.isoformat(), end.isoformat(), account, category, query


def _dashboard_period():
    """Return the selected dashboard range and chart granularity."""
    today = local_today()
    mode = request.args.get("period", "month")
    if mode == "year":
        start = date(today.year, 1, 1)
        end = date(today.year + 1, 1, 1)
        granularity = "month"
    elif mode == "custom":
        try:
            start = date.fromisoformat(request.args.get("start", ""))
            end_inclusive = date.fromisoformat(request.args.get("end", ""))
            if start > end_inclusive:
                raise ValueError
            end = end_inclusive + timedelta(days=1)
        except ValueError:
            mode = "month"
            start = today.replace(day=1)
            end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        granularity = "day" if (end - start).days <= 31 else "month"
    else:
        mode = "month"
        start = today.replace(day=1)
        end = (start.replace(day=28) + timedelta(days=4)).replace(day=1)
        granularity = "day"
    return mode, start, end, granularity

@bp.route("/")
@roles_allowed("manager")
def dashboard():
    db = get_db()
    # Keep a date object for date arithmetic and a normalized ISO string for
    # the SQL date comparisons below.  Passing the string to ``timedelta``
    # (as happened in the stock-conference window query) raises a TypeError.
    today_date = local_today()
    today = today_date.isoformat()
    conference_due_soon = (today_date + timedelta(days=30)).isoformat()
    period, period_start, period_end, granularity = _dashboard_period()
    start, end = period_start.isoformat(), period_end.isoformat()
    month = period_start.strftime("%Y-%m")
    if period == "year":
        period_label = f"Ano de {period_start.year}"
    elif period == "custom":
        period_label = f"{period_start.strftime('%d/%m/%Y')} a {(period_end - timedelta(days=1)).strftime('%d/%m/%Y')}"
    else:
        period_label = period_start.strftime("%m/%Y")
    metrics = db.execute("""
        SELECT
          COALESCE(SUM(CASE WHEN date(created_at)=? AND payment_method!='Cortesia' THEN net_total_cents END),0) day_total,
          COALESCE(SUM(CASE WHEN created_at>=? AND created_at<? AND payment_method!='Cortesia' THEN net_total_cents END),0) month_total,
          COUNT(CASE WHEN created_at>=? AND created_at<? THEN 1 END) month_sales,
          COALESCE(SUM(CASE WHEN created_at>=? AND created_at<? AND payment_method='Débito' THEN net_total_cents END),0) debit_total
        FROM sales_net WHERE paid=1
    """, (today, start, end, start, end, start, end)).fetchone()
    current_month_start = today_date.replace(day=1)
    current_month_end = (current_month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    current_year_start = date(today_date.year, 1, 1)
    current_year_end = date(today_date.year + 1, 1, 1)
    ticket_rows = db.execute(
        """SELECT
             COALESCE(SUM(CASE WHEN COALESCE(paid_at,created_at)>=?
                                    AND COALESCE(paid_at,created_at)<? THEN net_total_cents END),0) month_revenue,
             COUNT(CASE WHEN COALESCE(paid_at,created_at)>=?
                              AND COALESCE(paid_at,created_at)<? THEN 1 END) month_sales,
             COALESCE(SUM(CASE WHEN COALESCE(paid_at,created_at)>=?
                                    AND COALESCE(paid_at,created_at)<? THEN net_total_cents END),0) year_revenue,
             COUNT(CASE WHEN COALESCE(paid_at,created_at)>=?
                              AND COALESCE(paid_at,created_at)<? THEN 1 END) year_sales
           FROM sales_net WHERE paid=1 AND payment_method!='Cortesia'""",
        (
            current_month_start.isoformat(), current_month_end.isoformat(),
            current_month_start.isoformat(), current_month_end.isoformat(),
            current_year_start.isoformat(), current_year_end.isoformat(),
            current_year_start.isoformat(), current_year_end.isoformat(),
        ),
    ).fetchone()
    month_sales_count = int(ticket_rows["month_sales"] or 0)
    year_sales_count = int(ticket_rows["year_sales"] or 0)
    ticket_average = {
        "month": round(int(ticket_rows["month_revenue"] or 0) / month_sales_count) if month_sales_count else 0,
        "year": round(int(ticket_rows["year_revenue"] or 0) / year_sales_count) if year_sales_count else 0,
        "month_sales": month_sales_count,
        "year_sales": year_sales_count,
        "month_label": current_month_start.strftime("%m/%Y"),
        "year_label": str(today_date.year),
    }
    
    low = db.execute(
        "SELECT id,name,stock,min_stock FROM products WHERE active=1 AND stock<=min_stock ORDER BY stock,name"
    ).fetchall()
    recent = db.execute("""SELECT s.*, COALESCE(p.name,s.guest_name,'Convidado') player_name FROM sales_net s LEFT JOIN players p ON p.id=s.player_id
                            WHERE s.paid=1 ORDER BY s.id DESC LIMIT 8""").fetchall()
    finance = finance_summary(db)
    bar = latest_bar_balances(db)
    membership = db.execute(
        """SELECT COUNT(*) total,
                  COUNT(CASE WHEN membership_type IN ('goalkeeper','board','veteran','collaborator') THEN 1 END) exempt
           FROM players WHERE active=1"""
    ).fetchone()
    contributors = db.execute(
        "SELECT id,football_join_date FROM players WHERE active=1 AND membership_type='regular'"
    ).fetchall()
    due_month = local_today().month
    paid_rows = db.execute(
        "SELECT player_id,month FROM membership_months WHERE month>=? AND month<=?",
        (f"{local_today().year}-01", f"{local_today().year}-{due_month:02d}"),
    ).fetchall()
    debts = []
    for player in contributors:
        first_month = _membership_start_month(player, local_today().year)
        if first_month is None or not due_month or first_month > due_month:
            continue
        paid = sum(
            1 for row in paid_rows
            if row["player_id"] == player["id"]
            and first_month <= int(str(row["month"])[-2:]) <= due_month
        )
        debts.append(max(0, due_month - first_month + 1 - paid))
    membership_chart = {
        "up_to_date": sum(debt == 0 for debt in debts),
        "owing": sum(debt > 0 for debt in debts),
        "over_2": sum(debt > 2 for debt in debts),
        "over_4": sum(debt > 4 for debt in debts),
        "over_6": sum(debt > 6 for debt in debts),
    }
    maintenance = db.execute(
        "SELECT COUNT(*) FROM maintenance_requests WHERE status!='completed'"
    ).fetchone()[0]
    load_conference = db.execute(
        """SELECT COUNT(*) total,
                  COUNT(CASE WHEN next_check_due_at IS NOT NULL
                                  AND date(next_check_due_at)>? THEN 1 END) checked,
                  COUNT(CASE WHEN next_check_due_at IS NULL
                                  OR date(next_check_due_at)<=? THEN 1 END) pending
                  ,COUNT(CASE WHEN next_check_due_at IS NOT NULL
                                   AND date(next_check_due_at)>?
                                   AND date(next_check_due_at)<=? THEN 1 END) due_soon
           FROM load_entries
           WHERE status NOT IN ('discharged','lost')""",
        (today, today, today, conference_due_soon),
    ).fetchone()
    if granularity == "day":
        chart_start = max(period_start, local_today() - timedelta(days=6)) if period == "month" else period_start
        trend_rows = db.execute(
            """SELECT date(COALESCE(paid_at,created_at)) business_date,
                      COALESCE(SUM(net_total_cents),0) total
               FROM sales_net WHERE paid=1 AND payment_method!='Cortesia'
                 AND date(COALESCE(paid_at,created_at))>=? AND date(COALESCE(paid_at,created_at))<?
               GROUP BY date(COALESCE(paid_at,created_at)) ORDER BY business_date""",
            (chart_start.isoformat(), period_end.isoformat()),
        ).fetchall()
        chart_points = [chart_start + timedelta(days=index) for index in range((period_end - chart_start).days)]
        chart_labels = [point.strftime("%d/%m") for point in chart_points]
        trend_values = {str(row["business_date"]): int(row["total"] or 0) for row in trend_rows}
        trend_data = [trend_values.get(point.isoformat(), 0) for point in chart_points]
    else:
        trend_rows = db.execute(
            """SELECT substr(CAST(date(COALESCE(paid_at,created_at)) AS TEXT),1,7) business_month,
                      COALESCE(SUM(net_total_cents),0) total
               FROM sales_net WHERE paid=1 AND payment_method!='Cortesia'
                 AND date(COALESCE(paid_at,created_at))>=? AND date(COALESCE(paid_at,created_at))<?
               GROUP BY substr(CAST(date(COALESCE(paid_at,created_at)) AS TEXT),1,7) ORDER BY business_month""",
            (start, end),
        ).fetchall()
        chart_points = []
        cursor = period_start.replace(day=1)
        while cursor < period_end:
            chart_points.append(cursor)
            cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
        trend_values = {str(row["business_month"]): int(row["total"] or 0) for row in trend_rows}
        month_names = ["Jan", "Fev", "Mar", "Abr", "Mai", "Jun", "Jul", "Ago", "Set", "Out", "Nov", "Dez"]
        chart_labels = [f"{month_names[point.month - 1]}/{point.year}" for point in chart_points]
        trend_data = [trend_values.get(point.strftime("%Y-%m"), 0) for point in chart_points]
    payment_rows = db.execute(
        """SELECT payment_method,COALESCE(SUM(net_total_cents),0) total
           FROM sales_net WHERE paid=1 AND payment_method!='Cortesia'
             AND COALESCE(paid_at,created_at)>=? AND COALESCE(paid_at,created_at)<?
           GROUP BY payment_method ORDER BY total DESC""",
        (start, end),
    ).fetchall()
    finance_flow = db.execute(
        """SELECT direction,COALESCE(SUM(amount_cents),0) total
           FROM finance_movements WHERE date(created_at) BETWEEN ? AND ?
           GROUP BY direction""",
        (start, end),
    ).fetchall()
    product_rows = db.execute(
        """SELECT p.name,COALESCE(SUM(i.quantity),0) quantity
           FROM sale_items_net i JOIN sales_net s ON s.id=i.sale_id
           JOIN products p ON p.id=i.product_id
           WHERE s.paid=1 AND COALESCE(s.paid_at,s.created_at)>=?
             AND COALESCE(s.paid_at,s.created_at)<?
           GROUP BY p.id,p.name ORDER BY quantity DESC,p.name LIMIT 8""",
        (start, end),
    ).fetchall()
    courtesy = db.execute(
        """SELECT COALESCE(SUM(i.quantity),0) quantity
           FROM sale_items_net i JOIN sales_net s ON s.id=i.sale_id
           WHERE s.paid=1 AND s.payment_method='Cortesia'
             AND COALESCE(s.paid_at,s.created_at)>=?
             AND COALESCE(s.paid_at,s.created_at)<?""",
        (start, end),
    ).fetchone()
    total_items = db.execute(
        """SELECT COALESCE(SUM(i.quantity),0)
           FROM sale_items_net i JOIN sales_net s ON s.id=i.sale_id
           WHERE s.paid=1 AND COALESCE(s.paid_at,s.created_at)>=?
             AND COALESCE(s.paid_at,s.created_at)<?""",
        (start, end),
    ).fetchone()
    player_rows = db.execute(
        """SELECT COALESCE(p.name,s.guest_name,'Convidado') name,p.war_name,COALESCE(SUM(s.net_total_cents),0) total
           FROM sales_net s LEFT JOIN players p ON p.id=s.player_id
           WHERE s.paid=1 AND s.payment_method!='Cortesia'
             AND COALESCE(s.paid_at,s.created_at)>=? AND COALESCE(s.paid_at,s.created_at)< ?
           GROUP BY COALESCE(p.name,s.guest_name,'Convidado'),p.war_name ORDER BY total DESC LIMIT 8""",
        (start, end),
    ).fetchall()
    player_product_rows = db.execute(
        """SELECT p.war_name,COALESCE(p.name,s.guest_name,'Convidado') player_name,pr.name product_name,COALESCE(SUM(i.quantity),0) quantity
           FROM sale_items_net i JOIN sales_net s ON s.id=i.sale_id
           LEFT JOIN players p ON p.id=s.player_id JOIN products pr ON pr.id=i.product_id
           WHERE s.paid=1 AND COALESCE(s.paid_at,s.created_at)>=? AND COALESCE(s.paid_at,s.created_at)< ?
           GROUP BY p.id,p.war_name,COALESCE(p.name,s.guest_name,'Convidado'),pr.id,pr.name
           ORDER BY quantity DESC,player_name,product_name LIMIT 12""",
        (start, end),
    ).fetchall()
    chart_data = {
        "trend_labels": chart_labels,
        "trend_values": trend_data,
        "payment_labels": [row["payment_method"] for row in payment_rows],
        "payment_values": [int(row["total"] or 0) for row in payment_rows],
        "flow_values": [
            int(next((row["total"] for row in finance_flow if row["direction"] == direction), 0) or 0)
            for direction in ("in", "out")
        ],
        "product_labels": [row["name"] for row in product_rows],
        "product_values": [int(row["quantity"] or 0) for row in product_rows],
        "courtesy_items": int(courtesy["quantity"] or 0),
        "total_items": int(total_items[0] or 0),
        "player_labels": [row["war_name"] or row["name"] for row in player_rows],
        "player_values": [int(row["total"] or 0) for row in player_rows],
        "player_product_labels": [f"{row['war_name'] or row['player_name']} — {row['product_name']}" for row in player_product_rows],
        "player_product_values": [int(row["quantity"] or 0) for row in player_product_rows],
        "ticket_labels": [f"Mês ({ticket_average['month_label']})", f"Ano ({ticket_average['year_label']})"],
        "ticket_values": [ticket_average["month"], ticket_average["year"]],
    }
    return render_template(
        "dashboard.html", metrics=metrics, low=low, recent=recent, month=month,
        finance=finance, bar=bar, membership=membership, maintenance_open=maintenance,
        chart_data=chart_data, membership_chart=membership_chart,
        ticket_average=ticket_average,
        load_conference=load_conference,
        dashboard_period=period, dashboard_start=period_start.isoformat(),
        dashboard_end=(period_end - timedelta(days=1)).isoformat(),
        dashboard_period_label=period_label,
        dashboard_trend_title=("Evolução mensal de vendas" if granularity == "month" else "Vendas por dia"),
    )

@bp.route("/reports")
@roles_allowed("manager")
def reports():
    db = get_db()
    month, start, end = month_bounds(request.args.get("month"))
    
    summary = db.execute("""SELECT COALESCE(SUM(CASE WHEN payment_method!='Cortesia' THEN net_total_cents END),0) revenue,
        COUNT(*) sales_count, COALESCE(SUM(CASE WHEN payment_method='Pix' THEN net_total_cents END),0) pix,
        COALESCE(SUM(CASE WHEN payment_method='Dinheiro' THEN net_total_cents END),0) cash,
        COALESCE(SUM(CASE WHEN payment_method='Débito' THEN net_total_cents END),0) debit,
        COALESCE(SUM(CASE WHEN payment_method='Cortesia' THEN net_total_cents END),0) courtesy
        FROM sales_net WHERE paid=1 AND COALESCE(paid_at,created_at)>=? AND COALESCE(paid_at,created_at)<?""", (start, end)).fetchone()

    courtesy_items = db.execute(
        """SELECT COALESCE(SUM(i.quantity),0)
           FROM sale_items_net i JOIN sales_net s ON s.id=i.sale_id
           WHERE s.paid=1 AND s.payment_method='Cortesia'
             AND COALESCE(s.paid_at,s.created_at)>=? AND COALESCE(s.paid_at,s.created_at)<?""",
        (start, end),
    ).fetchone()[0]
        
    by_product = db.execute("""SELECT p.name, SUM(i.quantity) quantity,
        SUM(CASE WHEN s.payment_method='Cortesia' THEN i.quantity ELSE 0 END) courtesy_quantity,
        SUM(CASE WHEN s.payment_method!='Cortesia' THEN i.quantity*i.unit_price_cents ELSE 0 END) total,
        SUM(CASE WHEN s.payment_method!='Cortesia' THEN i.quantity*(i.unit_price_cents-i.unit_cost_cents) ELSE 0 END) profit
        FROM sale_items_net i JOIN sales_net s ON s.id=i.sale_id JOIN products p ON p.id=i.product_id
        WHERE s.paid=1 AND COALESCE(s.paid_at,s.created_at)>=? AND COALESCE(s.paid_at,s.created_at)<? GROUP BY p.id, p.name ORDER BY quantity DESC""", (start, end)).fetchall()
        
    by_player = db.execute("""SELECT COALESCE(p.name,s.guest_name,'Convidado') name, COUNT(s.id) purchases, SUM(s.net_total_cents) total
        FROM sales_net s LEFT JOIN players p ON p.id=s.player_id
        WHERE s.paid=1 AND s.payment_method!='Cortesia' AND COALESCE(s.paid_at,s.created_at)>=? AND COALESCE(s.paid_at,s.created_at)<?
        GROUP BY COALESCE(p.name,s.guest_name,'Convidado') ORDER BY total DESC""", (start, end)).fetchall()
        
    sales_rows = db.execute("""SELECT s.*,COALESCE(p.name,s.guest_name,'Convidado') player_name,COALESCE(s.paid_at,s.created_at) sale_date
        FROM sales_net s LEFT JOIN players p ON p.id=s.player_id
        WHERE s.paid=1 AND COALESCE(s.paid_at,s.created_at)>=? AND COALESCE(s.paid_at,s.created_at)<?
        ORDER BY COALESCE(s.paid_at,s.created_at) DESC,s.id DESC""", (start, end)).fetchall()
        
    profit = sum(r["profit"] for r in by_product)
    report_year, due_month = int(month[:4]), int(month[5:7])
    
    contributors = db.execute("SELECT id FROM players WHERE active=1 AND membership_type='regular'").fetchall()
    
    # PERFORMANCE OPTIMIZATION: Resolving N+1 query issue for membership debts
    # Fetch all payment counts for the players in the year range in one query
    start_year_month = f"{report_year}-01"
    end_year_month = f"{report_year}-{due_month:02d}"
    paid_counts_rows = db.execute(
        "SELECT player_id, COUNT(*) FROM membership_months WHERE month>=? AND month<=? GROUP BY player_id",
        (start_year_month, end_year_month)
    ).fetchall()
    paid_counts = {row[0]: row[1] for row in paid_counts_rows}
    
    debts = []
    for player in contributors:
        paid = paid_counts.get(player["id"], 0)
        debts.append(max(0, due_month - paid))
        
    membership = {
        "up_to_date": sum(debt == 0 for debt in debts),
        "owing": sum(debt > 0 for debt in debts),
        "over_2": sum(debt > 2 for debt in debts),
        "over_4": sum(debt > 4 for debt in debts),
        "over_6": sum(debt > 6 for debt in debts),
        "active": db.execute("SELECT COUNT(*) FROM players WHERE active=1").fetchone()[0],
        "inactive": db.execute("SELECT COUNT(*) FROM players WHERE active=0").fetchone()[0],
        "exempt": db.execute("SELECT COUNT(*) FROM players WHERE active=1 AND membership_type IN ('goalkeeper','board','veteran','collaborator')").fetchone()[0],
    }
    
    return render_template("reports.html", month=month, summary=summary, by_product=by_product,
                           by_player=by_player, sales=sales_rows, profit=profit,
                           courtesy_items=courtesy_items, membership=membership)


@bp.get("/reports/monthly-sales.pdf")
@roles_allowed("manager")
def monthly_sales_pdf():
    data = monthly_sales_data(get_db(), request.args.get("month"))
    report = build_monthly_sales_pdf(data, local_today())
    return send_file(
        report, mimetype="application/pdf", as_attachment=True,
        download_name=f"vendas-mensais-{data['month']}.pdf",
    )

@bp.route("/finance", methods=["GET", "POST"])
@roles_allowed("manager")
def finance():
    db = get_db()
    monthly_fee = MONTHLY_FEE_CENTS
    if request.method == "POST":
        try:
            if not db.execute("SELECT 1 FROM finance_accounts WHERE id=1").fetchone():
                raise ValueError("Cadastre os saldos iniciais no Livro-caixa antes de registrar recebimentos.")
            player_id = int(request.form["player_id"])
            eligible = db.execute("SELECT 1 FROM players WHERE id=? AND active=1 AND membership_type='regular'", (player_id,)).fetchone()
            if not eligible:
                raise ValueError("Este peladeiro é isento ou está inativo.")
            start_month = request.form["start_month"]
            months_count = int(request.form["months_count"])
            covered_months = add_months(start_month, months_count)
            amount = monthly_fee * months_count
            with db:
                lock_membership_player(db, player_id)
                ensure_membership_months_not_reserved(
                    db, player_id, covered_months
                )
                cur = db.execute("""INSERT INTO membership_payments
                    (player_id,amount_cents,months_count,start_month,payment_method,notes)
                    VALUES(?,?,?,?,?,?)""", (player_id, amount, months_count, start_month,
                    request.form["payment_method"], request.form.get("notes", "").strip()))
                for covered_month in covered_months:
                    db.execute("INSERT INTO membership_months(payment_id,player_id,month) VALUES(?,?,?)",
                                 (cur.lastrowid, player_id, covered_month))
                payment_method = request.form["payment_method"]
                player = db.execute("SELECT name FROM players WHERE id=?", (player_id,)).fetchone()
                create_finance_movement(
                    db, "cash" if payment_method == "Dinheiro" else "bank", "in",
                    "membership", amount, f"Mensalidade de {player['name']}", g.user["id"],
                    source="membership", source_id=cur.lastrowid,
                )
            flash(f"Mensalidade registrada: {months_count} mês(es), total de {money(amount)}.", "success")
        except ValueError as exc:
            flash(str(exc), "danger")
        except Exception as exc:
            current_app.logger.error(f"Erro ao registrar mensalidade: {exc}")
            if "unique" in str(exc).lower():
                flash("Não foi possível registrar: Um ou mais meses selecionados já foram pagos por este peladeiro.", "danger")
            else:
                flash("Erro interno ao registrar mensalidade.", "danger")
        return redirect(url_for("finance.finance", year=request.args.get("year", local_today().year)))

    try:
        year = int(request.args.get("year", local_today().year))
    except ValueError:
        year = local_today().year
        
    players_rows = db.execute(
        """SELECT id,name,war_name,football_join_date
           FROM players WHERE active=1 AND membership_type='regular'"""
    ).fetchall()
    players_rows = sorted(players_rows, key=lambda player: alphabetical_key(player["name"]))
    exempt_count = db.execute("SELECT COUNT(*) FROM players WHERE active=1 AND membership_type IN ('goalkeeper','board','veteran','collaborator')").fetchone()[0]
    paid_rows = db.execute(
        """SELECT mm.player_id, mm.month,
                  pc.id AS pix_charge_id
           FROM membership_months mm
           LEFT JOIN membership_pix_charges pc
             ON pc.membership_payment_id=mm.payment_id
           WHERE mm.month LIKE ?""",
        (f"{year}-%",),
    ).fetchall()

    visual_status = {}

    pix_rows = db.execute(
        """SELECT cm.player_id, cm.month, c.status,
                  c.creation_attempted_at,
                  c.mercadopago_order_id
           FROM membership_pix_charge_months cm
           JOIN membership_pix_charges c ON c.id=cm.charge_id
           WHERE cm.month LIKE ?
             AND (
                 c.status='requires_review'
                 OR (
                     cm.reserved=1
                     AND c.status IN ('creating','pending','approved')
                 )
             )""",
        (f"{year}-%",),
    ).fetchall()

    for item in pix_rows:
        key = (item["player_id"], int(item["month"][-2:]))
        if item["status"] == "requires_review":
            visual_status[key] = "review"
        elif visual_status.get(key) != "review":
            visual_status[key] = "pending"

    for item in paid_rows:
        key = (item["player_id"], int(item["month"][-2:]))
        if visual_status.get(key) != "review":
            visual_status[key] = (
                "automatic" if item["pix_charge_id"] is not None
                else "manual"
            )

    
    paid_by_player = {}
    for row in paid_rows:
        paid_by_player.setdefault(row["player_id"], set()).add(int(row["month"][-2:]))
    all_status_rows = []
    for player in players_rows:
        all_status_rows.append({
            "player": player,
            "months": paid_by_player.get(player["id"], set()),
            "visual_status": {
                month: visual_status.get(
                    (player["id"], month), "unpaid"
                )
                for month in range(1, 13)
            },
            "start_month": _membership_start_month(player, year),
        })

    selected_player_id = None
    try:
        requested_player_id = int(request.args.get("player_id", ""))
    except (TypeError, ValueError):
        requested_player_id = None
    if requested_player_id is not None and any(
        row["player"]["id"] == requested_player_id for row in all_status_rows
    ):
        selected_player_id = requested_player_id
    
    try:
        members_page = max(1, int(request.args.get("members_page", 1)))
    except ValueError:
        members_page = 1
    members_per_page = 10
    if selected_player_id is not None:
        status_rows = [
            row for row in all_status_rows if row["player"]["id"] == selected_player_id
        ]
        members_page = 1
        members_pages = 1
        members_total = 1
    else:
        members_pages = max(1, (len(all_status_rows) + members_per_page - 1) // members_per_page)
        members_page = min(members_page, members_pages)
        status_rows = all_status_rows[(members_page - 1) * members_per_page:members_page * members_per_page]
        members_total = len(all_status_rows)
    
    try:
        history_page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        history_page = 1
    per_page = 10
    history_total = db.execute("SELECT COUNT(*) FROM membership_payments").fetchone()[0]
    history_pages = max(1, (history_total + per_page - 1) // per_page)
    history_page = min(history_page, history_pages)
    history = db.execute(
        """SELECT mp.*, p.name player_name,
                  pc.id AS pix_charge_id,
                  pc.status AS pix_status
           FROM membership_payments mp
           JOIN players p ON p.id=mp.player_id
           LEFT JOIN membership_pix_charges pc
             ON pc.membership_payment_id=mp.id
           ORDER BY mp.id DESC LIMIT ? OFFSET ?""",
        (per_page, (history_page - 1) * per_page),
    ).fetchall()

    history = [dict(row) for row in history]

    if history:
        payment_ids = [row["id"] for row in history]
        placeholders = ",".join("?" for _ in payment_ids)

        competencies = db.execute(
            f"""SELECT payment_id, month
                FROM membership_months
                WHERE payment_id IN ({placeholders})
                ORDER BY month""",
            tuple(payment_ids),
        ).fetchall()

        months_by_payment = {}

        for item in competencies:
            months_by_payment.setdefault(
                item["payment_id"], []
            ).append(item["month"])

        for item in history:
            item["competencies"] = months_by_payment.get(
                item["id"], []
            )

        
    collected = db.execute("SELECT COALESCE(SUM(amount_cents),0) FROM membership_payments WHERE created_at>=? AND created_at<?",
                             (f"{year}-01-01", f"{year + 1}-01-01")).fetchone()[0]
    today = local_today()
    due_month = 12 if year < today.year else (today.month if year == today.year else 0)
    expected_months = sum(
        max(0, due_month - row["start_month"] + 1)
        for row in all_status_rows
        if row["start_month"] is not None and row["start_month"] <= due_month
    )
    covered_months = sum(
        sum(1 for month in row["months"] if row["start_month"] is not None and row["start_month"] <= month <= due_month)
        for row in all_status_rows
    )
    expected_to_date = expected_months * monthly_fee
    covered_to_date = covered_months * monthly_fee
    
    return render_template("finance.html", players=players_rows, statuses=status_rows, history=history,
                           year=year, monthly_fee=monthly_fee, collected=collected,
                           expected=expected_to_date, outstanding=max(0, expected_to_date-covered_to_date),
                           current_month=local_today().strftime("%Y-%m"), history_page=history_page,
                           history_pages=history_pages, history_total=history_total,
                           members_page=members_page, members_pages=members_pages,
                           members_total=members_total, selected_player_id=selected_player_id,
                           exempt_count=exempt_count,
                           finance_account_initialized=bool(db.execute("SELECT 1 FROM finance_accounts WHERE id=1").fetchone()))

@bp.post("/finance/<int:payment_id>/delete")
@roles_allowed("manager")
def delete_membership_payment(payment_id):
    db = get_db()
    try:
        payment = db.execute(
            "SELECT mp.*,p.name player_name FROM membership_payments mp JOIN players p ON p.id=mp.player_id WHERE mp.id=?",
            (payment_id,),
        ).fetchone()
        if not payment:
            flash("Recebimento não encontrado.", "warning")
            return redirect(request.referrer or url_for("finance.finance"))
        with db:
            lock_membership_player(db, payment["player_id"])

            automatic = db.execute(
                """SELECT id FROM membership_pix_charges
                   WHERE membership_payment_id=?""",
                (payment_id,),
            ).fetchone()

            if automatic:
                flash(
                    "Pagamento automatico via Mercado Pago. "
                    "Utilize o procedimento de conciliacao ou estorno.",
                    "warning",
                )
                return redirect(
                    request.referrer or url_for("finance.finance")
                )

            original = db.execute(
                "SELECT * FROM finance_movements WHERE source='membership' AND source_id=?",
                (payment_id,),
            ).fetchone()
            if original:
                create_finance_movement(
                    db, original["account"], "out", "adjustment", original["amount_cents"],
                    f"Estorno de mensalidade apagada: {payment['player_name']}", g.user["id"],
                    source="membership_reversal", source_id=payment_id,
                    reversed_movement_id=original["id"],
                )
            db.execute("DELETE FROM membership_payments WHERE id=?", (payment_id,))
        flash("Recebimento apagado e saldo financeiro estornado.", "success")
    except Exception as exc:
        current_app.logger.error(f"Erro ao deletar recebimento {payment_id}: {exc}")
        flash("Erro interno ao apagar o recebimento.", "danger")
    return redirect(request.referrer or url_for("finance.finance"))


@bp.get("/finance/accounts")
@roles_allowed("manager")
def legacy_finance_accounts():
    return redirect(url_for("finance.finance_ledger"), code=302)


@bp.get("/finance/ledger")
@roles_allowed("manager")
def finance_ledger():
    db = get_db()
    start, end, account, category, query = _finance_ledger_filters()
    summary = finance_summary(db)
    bar = latest_bar_balances(db)
    ledger = finance_ledger_rows(db, start, end, account, category, query)
    ledger_total = len(ledger["movements"])
    try:
        ledger_per_page = int(request.args.get("ledger_per_page", 15))
    except ValueError:
        ledger_per_page = 15
    if ledger_per_page not in (15, 25, 50, 100):
        ledger_per_page = 15
    try:
        ledger_page = max(1, int(request.args.get("ledger_page", 1)))
    except ValueError:
        ledger_page = 1
    ledger_pages = max(1, (ledger_total + ledger_per_page - 1) // ledger_per_page)
    ledger_page = min(ledger_page, ledger_pages)
    ledger["movements"] = ledger["movements"][(ledger_page - 1) * ledger_per_page:ledger_page * ledger_per_page]
    transfers = db.execute(
        """SELECT t.*,u.name user_name FROM interaccount_transfers t
        LEFT JOIN users u ON u.id=t.created_by ORDER BY t.id DESC LIMIT 50"""
    ).fetchall()
    return render_template(
        "finance_accounts.html", summary=summary, bar=bar, ledger=ledger,
        transfers=transfers, finance_account_labels=FINANCE_ACCOUNT_LABELS,
        movement_category_labels=MOVEMENT_CATEGORY_LABELS, all_category_labels=ALL_CATEGORY_LABELS,
        consolidated_bank=summary["bank"] + bar["bank"],
        consolidated_cash=summary["cash"] + bar["cash"],
        start=start, end=end, account=account, category=category, query=query,
        ledger_page=ledger_page, ledger_pages=ledger_pages, ledger_per_page=ledger_per_page,
        ledger_total=ledger_total,
    )


@bp.post("/finance/ledger/initialize")
@roles_allowed("manager")
def initialize_finance_accounts():
    db = get_db()
    try:
        if db.execute("SELECT 1 FROM finance_accounts WHERE id=1").fetchone():
            raise ValueError("Os saldos iniciais do Financeiro já foram cadastrados.")
        opening_cash = cents(request.form.get("opening_cash", "0"))
        opening_bank = cents(request.form.get("opening_bank", "0"))
        if min(opening_cash, opening_bank) < 0:
            raise ValueError("Os saldos iniciais não podem ser negativos.")
        db.execute(
            """INSERT INTO finance_accounts
            (id,opening_cash_cents,opening_bank_cents,created_by) VALUES(1,?,?,?)""",
            (opening_cash, opening_bank, g.user["id"]),
        )
        db.commit()
        flash("Saldos iniciais do Financeiro cadastrados.", "success")
    except ValueError as exc:
        flash(str(exc), "danger")
    except Exception as exc:
        db.rollback()
        current_app.logger.error(f"Erro ao iniciar contas financeiras: {exc}")
        flash("Erro interno ao cadastrar os saldos iniciais.", "danger")
    return redirect(url_for("finance.finance_ledger"), code=303)


@bp.post("/finance/ledger/movements")
@roles_allowed("manager")
def add_finance_movement():
    db = get_db()
    try:
        if not db.execute("SELECT 1 FROM finance_accounts WHERE id=1").fetchone():
            raise ValueError("Cadastre os saldos iniciais do Financeiro antes de fazer lançamentos.")
        direction = request.form.get("direction")
        account = request.form.get("account")
        amount = cents(request.form.get("amount", "0"))
        if direction == "out":
            available = finance_summary(db)["cash" if account == "cash" else "bank"]
            if amount > available:
                raise ValueError(f"Saldo insuficiente em {FINANCE_ACCOUNT_LABELS.get(account, 'conta selecionada')}.")
        create_finance_movement(
            db, account, direction, request.form.get("category"), amount,
            request.form.get("description", ""), g.user["id"],
        )
        db.commit()
        flash("Movimentação financeira registrada.", "success")
    except ValueError as exc:
        flash(str(exc), "danger")
    except Exception as exc:
        db.rollback()
        current_app.logger.error(f"Erro ao lançar movimentação financeira: {exc}")
        flash("Erro interno ao registrar a movimentação.", "danger")
    return redirect(url_for("finance.finance_ledger"), code=303)


@bp.post("/finance/ledger/transfers")
@roles_allowed("manager")
def transfer_finance_bar():
    db = get_db()
    try:
        if not db.execute("SELECT 1 FROM finance_accounts WHERE id=1").fetchone():
            raise ValueError("Cadastre os saldos iniciais do Financeiro antes de transferir.")
        cash_session = get_session(db)
        if not cash_session or cash_session["status"] != "open":
            raise ValueError("Abra o caixa do Bar antes de transferir valores entre as áreas.")
        direction = request.form.get("direction")
        if direction not in {"finance_to_bar", "bar_to_finance"}:
            raise ValueError("Sentido da transferência inválido.")
        amount = cents(request.form.get("amount", "0"))
        if amount <= 0:
            raise ValueError("O valor deve ser maior que zero.")
        available = finance_summary(db)["bank"] if direction == "finance_to_bar" else session_summary(db, cash_session)["expected_bank"]
        if amount > available:
            origin = "Banco do Financeiro" if direction == "finance_to_bar" else "Banco do Bar"
            raise ValueError(f"Saldo insuficiente no {origin}.")
        description = request.form.get("description", "").strip() or "Transferência entre Financeiro e Bar"
        with db:
            transfer = db.execute(
                """INSERT INTO interaccount_transfers
                (cash_session_id,direction,amount_cents,description,created_by)
                VALUES(?,?,?,?,?)""",
                (cash_session["id"], direction, amount, description, g.user["id"]),
            )
            finance_direction = "out" if direction == "finance_to_bar" else "in"
            bar_direction = "in" if direction == "finance_to_bar" else "out"
            create_finance_movement(
                db, "bank", finance_direction, "transfer", amount, description, g.user["id"],
                source="interaccount_transfer", source_id=transfer.lastrowid,
            )
            create_movement(
                db, cash_session["id"], "bank", bar_direction, "transfer", amount,
                description, g.user["id"], source="finance_transfer", source_id=transfer.lastrowid,
            )
        flash("Transferência registrada nas contas do Financeiro e do Bar.", "success")
    except ValueError as exc:
        flash(str(exc), "danger")
    except Exception as exc:
        db.rollback()
        current_app.logger.error(f"Erro ao transferir entre Financeiro e Bar: {exc}")
        flash("Erro interno ao registrar a transferência.", "danger")
    return redirect(url_for("finance.finance_ledger"), code=303)


@bp.post("/finance/ledger/movements/<int:movement_id>/reverse")
@roles_allowed("manager")
def reverse_finance_movement(movement_id):
    db = get_db()
    try:
        reason = request.form.get("reason", "").strip()
        if len(reason) < 5:
            raise ValueError("Informe o motivo do estorno (mínimo de 5 caracteres).")
        movement = db.execute(
            "SELECT * FROM finance_movements WHERE id=?", (movement_id,)
        ).fetchone()
        if not movement:
            raise ValueError("Movimentação financeira não encontrada.")
        if movement["source"] == "membership":
            raise ValueError("Mensalidades devem ser estornadas pela tela de Visão financeira.")
        if movement["source"] == "interaccount_transfer":
            raise ValueError("Use a ação de estorno da transferência entre áreas.")
        already_reversed = db.execute(
            "SELECT 1 FROM finance_movements WHERE reversed_movement_id=?", (movement_id,)
        ).fetchone()
        if already_reversed:
            raise ValueError("Esta movimentação já foi estornada.")
        description = f"Estorno: {movement['description']} | Motivo: {reason}"
        with db:
            create_finance_movement(
                db, movement["account"], "out" if movement["direction"] == "in" else "in",
                "adjustment", movement["amount_cents"], description, g.user["id"],
                source="finance_reversal", source_id=movement_id,
                reversed_movement_id=movement_id,
            )
        flash("Movimentação estornada com auditoria; o lançamento original foi preservado.", "success")
    except ValueError as exc:
        flash(str(exc), "danger")
    except Exception as exc:
        db.rollback()
        current_app.logger.error(f"Erro ao estornar movimentação financeira {movement_id}: {exc}")
        flash("Erro interno ao estornar movimentação financeira.", "danger")
    return redirect(url_for("finance.finance_ledger"), code=303)


@bp.post("/finance/ledger/transfers/<int:transfer_id>/reverse")
@roles_allowed("manager")
def reverse_finance_bar_transfer(transfer_id):
    db = get_db()
    try:
        reason = request.form.get("reason", "").strip()
        if len(reason) < 5:
            raise ValueError("Informe o motivo do estorno (mínimo de 5 caracteres).")
        transfer = db.execute(
            "SELECT * FROM interaccount_transfers WHERE id=?", (transfer_id,)
        ).fetchone()
        if not transfer:
            raise ValueError("Transferência entre áreas não encontrada.")
        if transfer["reversed_at"]:
            raise ValueError("Esta transferência já foi estornada.")
        cash_session = db.execute(
            "SELECT * FROM cash_sessions WHERE id=?", (transfer["cash_session_id"],)
        ).fetchone()
        if not cash_session or cash_session["status"] != "open":
            raise ValueError("Abra o caixa do Bar para estornar esta transferência.")
        finance_movement = db.execute(
            """SELECT * FROM finance_movements
               WHERE source='interaccount_transfer' AND source_id=?""",
            (transfer_id,),
        ).fetchone()
        cash_movement = db.execute(
            """SELECT * FROM cash_movements
               WHERE source='finance_transfer' AND source_id=?""",
            (transfer_id,),
        ).fetchone()
        if not finance_movement or not cash_movement:
            raise ValueError("A transferência não possui os lançamentos correspondentes para estorno.")
        description = f"Estorno da transferência: {transfer['description']} | Motivo: {reason}"
        with db:
            create_finance_movement(
                db, finance_movement["account"],
                "out" if finance_movement["direction"] == "in" else "in",
                "transfer", finance_movement["amount_cents"], description, g.user["id"],
                source="interaccount_transfer_reversal", source_id=transfer_id,
                reversed_movement_id=finance_movement["id"],
            )
            create_movement(
                db, cash_session["id"], cash_movement["account"],
                "out" if cash_movement["direction"] == "in" else "in",
                "transfer", cash_movement["amount_cents"], description, g.user["id"],
                source="finance_transfer_reversal", source_id=transfer_id,
                reversed_movement_id=cash_movement["id"],
            )
            db.execute(
                "UPDATE interaccount_transfers SET reversed_at=CURRENT_TIMESTAMP,reversed_by=? WHERE id=?",
                (g.user["id"], transfer_id),
            )
        flash("Transferência estornada nas duas áreas com auditoria.", "success")
    except ValueError as exc:
        flash(str(exc), "danger")
    except Exception as exc:
        db.rollback()
        current_app.logger.error(f"Erro ao estornar transferência financeira {transfer_id}: {exc}")
        flash("Erro interno ao estornar transferência.", "danger")
    return redirect(url_for("finance.finance_ledger"), code=303)


@bp.get("/finance/ledger.pdf")
@roles_allowed("manager")
def finance_ledger_pdf():
    db = get_db()
    start, end, account, category, query = _finance_ledger_filters()
    summary = finance_summary(db)
    bar = latest_bar_balances(db)
    ledger = finance_ledger_rows(db, start, end, account, category, query)
    filters = [FINANCE_ACCOUNT_LABELS.get(account, ""), ALL_CATEGORY_LABELS.get(category, ""), query]
    report = build_finance_ledger_pdf(
        ledger, summary, bar, start, end, " | ".join(value for value in filters if value),
        FINANCE_ACCOUNT_LABELS, ALL_CATEGORY_LABELS, local_today(),
    )
    return send_file(
        report, mimetype="application/pdf", as_attachment=True,
        download_name=f"livro-caixa-financeiro-{start}-a-{end}.pdf",
    )


def smtp_configuration():
    return (
        current_app.config.get("GMAIL_SMTP_USER"),
        current_app.config.get("GMAIL_APP_PASSWORD"),
    )


@bp.get("/finance/reminders")
@roles_allowed("manager")
def reminders():
    db = get_db()
    settings = get_reminder_settings(db)
    try:
        legacy_payment_details_blocked = legacy_static_pix_blocked(db)
    except StaticPixPolicyError:
        current_app.logger.warning("Política de dados financeiros legados indisponível.")
        return "Lembretes temporariamente indisponíveis.", 503
    today = local_today()
    debtors = outstanding_players(db, today)
    history = db.execute(
        """SELECT rd.*,p.name player_name FROM reminder_dispatches rd
           JOIN players p ON p.id=rd.player_id ORDER BY rd.id DESC LIMIT 50"""
    ).fetchall()
    sender, password = smtp_configuration()
    return render_template(
        "reminders.html", settings=settings, debtors=debtors, history=history,
        smtp_ready=bool(sender and password), sender=sender or "diretoriagpcta@gmail.com",
        today=today, legacy_payment_details_blocked=legacy_payment_details_blocked,
    )


@bp.get("/finance/reminders/debtors.pdf")
@roles_allowed("manager")
def debtors_pdf():
    today = local_today()
    report = build_debtors_pdf(outstanding_players(get_db(), today), today)
    return send_file(
        report,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"devedores-{today.isoformat()}.pdf",
    )


@bp.post("/finance/reminders/settings")
@roles_allowed("manager")
def save_reminder_settings():
    db = get_db()
    settings = get_reminder_settings(db)
    try:
        protected = legacy_static_pix_blocked(db)
    except StaticPixPolicyError:
        return "Configuração temporariamente indisponível.", 503
    subject = request.form.get("subject", "").strip() if not protected else settings["subject"]
    body = request.form.get("body", "").strip() if not protected else settings["body"]
    try:
        day = int(request.form.get("schedule_day", "5"))
        if not 1 <= day <= 28:
            raise ValueError
    except ValueError:
        flash("O dia do envio deve estar entre 1 e 28.", "danger")
        return redirect(url_for("finance.reminders"))
    if not subject or not body:
        flash("Assunto e mensagem são obrigatórios.", "danger")
        return redirect(url_for("finance.reminders"))
    db.execute(
        """UPDATE reminder_settings SET enabled=?,push_enabled=?,schedule_day=?,subject=?,body=?,
           updated_at=CURRENT_TIMESTAMP WHERE id=?""",
        (1 if request.form.get("enabled") == "1" else 0,
         1 if request.form.get("push_enabled") == "1" else 0,
         day, subject, body, settings["id"]),
    )
    db.commit()
    flash("Configuração dos lembretes salva.", "success")
    return redirect(url_for("finance.reminders"))


@bp.post("/finance/reminders/send-now")
@roles_allowed("manager")
def send_reminders_now():
    sender, password = smtp_configuration()
    if not sender or not password:
        flash("Configure GMAIL_SMTP_USER e GMAIL_APP_PASSWORD na Vercel antes de enviar.", "danger")
        return redirect(url_for("finance.reminders"))
    try:
        result = dispatch_reminders(
            get_db(),
            get_reminder_settings(get_db()),
            sender,
            password,
            local_today(),
            config=current_app.config,
        )
    except StaticPixPolicyError:
        current_app.logger.warning("Envio bloqueado: política de dados financeiros indisponível.")
        flash("Não foi possível validar com segurança o conteúdo dos lembretes.", "danger")
        return redirect(url_for("finance.reminders"))
    category = "warning" if result["failed"] else "success"
    flash(
        f"Envio concluído: {result['sent']} enviado(s), {result['skipped']} já enviado(s), "
        f"{result['without_email']} sem e-mail e {result['failed']} falha(s).",
        category,
    )
    return redirect(url_for("finance.reminders"))


@bp.post("/finance/reminders/send-test")
@roles_allowed("manager")
def send_test_reminder():
    recipient = request.form.get("test_email", "").strip().lower()
    _, parsed = parseaddr(recipient)
    if not parsed or parsed != recipient or recipient.count("@") != 1 or any(char.isspace() for char in recipient):
        flash("Informe um endereço de e-mail válido para o teste.", "danger")
        return redirect(url_for("finance.reminders"))

    sender, password = smtp_configuration()
    if not sender or not password:
        flash("Configure GMAIL_SMTP_USER e GMAIL_APP_PASSWORD na Vercel antes de testar o envio.", "danger")
        return redirect(url_for("finance.reminders"))

    today = local_today()
    settings = get_reminder_settings(get_db())
    sample_debtor = {
        "name": "Peladeiro de teste",
        "amount_cents": 1500,
        "missing_month_names": "mês de teste",
    }
    context = reminder_context(sample_debtor, today)
    try:
        subject_template, body_template, _ = reminder_templates(get_db(), settings)
    except StaticPixPolicyError:
        current_app.logger.warning("Teste bloqueado: política de dados financeiros indisponível.")
        flash("Não foi possível validar com segurança o conteúdo do lembrete.", "danger")
        return redirect(url_for("finance.reminders"))
    subject = render_template_text(subject_template, context)
    body = render_template_text(body_template, context)
    try:
        send_gmail(sender, password, recipient, subject, body)
    except Exception as exc:
        current_app.logger.error("Erro ao enviar e-mail de teste: %s", exc)
        flash("Não foi possível enviar o e-mail de teste. Verifique as credenciais do Gmail.", "danger")
    else:
        flash(f"E-mail de teste enviado para {recipient}. Verifique também a pasta de spam.", "success")
    return redirect(url_for("finance.reminders"))


@bp.route("/cron/process-notification-outbox", methods=["GET", "POST"])
def process_notification_outbox_cron():
    if not _cron_authorized():
        return jsonify(error="Não autorizado."), 401
    from src.services.notification_outbox import process_notification_outbox
    result = process_notification_outbox(get_db())
    return jsonify(ok=True, **result)


@bp.post("/cron/process-purchase-observation")
def process_purchase_observation_cron():
    secret = current_app.config.get("PURCHASE_MONITOR_SECRET") or ""
    supplied = request.headers.get("Authorization", "")
    if not secret or not hmac.compare_digest(supplied.encode("utf-8"), ("Bearer " + secret).encode("utf-8")):
        return jsonify(error="Não autorizado."), 401
    from src.services.purchase_monitor import run_monitor
    from src.db import connect_db
    import time
    from src.services.purchase_alerts import process_alerts
    deadline = time.monotonic()+24
    db = None
    try:
        db = connect_db(current_app, connect_timeout=5)
        db.commit()
        result = run_monitor(db, source="periodic")
        result["alerts"] = process_alerts(db,deadline=deadline)
        return jsonify(result), 503 if result.get("failed") else 200
    except Exception:
        current_app.logger.warning("Monitoramento de compras indisponível")
        return jsonify(failed=True, error="Monitoramento indisponível"), 503
    finally:
        if db is not None:
            db.close()


@bp.get("/cron/close-expired-cash-registers")
def close_expired_cash_registers_cron():
    if not _cron_authorized():
        return jsonify(error="Nao autorizado."), 401

    if not current_app.config.get("CRON_ENABLED", False):
        return jsonify(error="Cron indisponivel neste ambiente."), 403

    from src.services.cash_register import close_expired_cash_registers

    try:
        result = close_expired_cash_registers(get_db())
    except Exception:
        current_app.logger.exception(
            "Falha no fechamento automatico dos caixas."
        )
        return jsonify(ok=False, error="Falha no fechamento automatico."), 503

    response = jsonify(ok=True, **result)
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/cron/expire-pix-checkouts")
def expire_pix_checkouts_cron():
    if not _cron_authorized():
        return jsonify(error="Não autorizado."), 401
    if not current_app.config.get('CRON_ENABLED', False) or not current_app.config.get('EXTERNAL_PAYMENTS_ENABLED', False):
        return jsonify(error="Expiração Pix indisponível neste ambiente."), 403
    cutoff = current_app.config.get('PIX_ABANDONMENT_NOT_BEFORE')
    if not cutoff:
        return jsonify(error="Configure o marco do deploy antes de habilitar a expiração."), 503
    from src.services.pix_checkout_abandonment import expire_recent_checkouts
    try:
        db = get_db()
        result = expire_recent_checkouts(
            db,
            PaymentProviderAccountService.from_config(db, current_app.config),
            cutoff,
        )
    except (ValueError, PaymentProviderAccountError) as exc:
        return jsonify(error=str(exc)), 503
    return jsonify(ok=True, **result)


@bp.get("/cron/reconcile-membership-pix")
def reconcile_membership_pix_cron():
    if not _cron_authorized():
        return jsonify(error="Nao autorizado."), 401

    if not current_app.config.get("CRON_ENABLED", False):
        return jsonify(error="Cron indisponivel."), 403

    if not current_app.config.get(
        "EXTERNAL_PAYMENTS_ENABLED", False
    ):
        return jsonify(error="Pagamentos externos desabilitados."), 403

    from src.services.membership_pix_recovery import (
        recover_membership_pix_charges,
    )

    try:
        result = recover_membership_pix_charges(
            get_db(), current_app.config, limit=1
        )
    except Exception:
        current_app.logger.error(
            "Falha na recuperacao de mensalidades Pix."
        )
        return jsonify(ok=False, error="Falha na conciliacao."), 503

    success = result["failed"] == 0

    response = jsonify(ok=success, **result)
    response.headers["Cache-Control"] = "no-store"

    return response, 200 if success else 503


@bp.get("/cron/payment-reminders")
def payment_reminders_cron():
    batch_only = request.args.get("batch") == "1"

    secret_key = (
        "MEMBERSHIP_REMINDER_CRON_SECRET"
        if batch_only
        else "CRON_SECRET"
    )

    secret = current_app.config.get(secret_key) or ""
    authorization = request.headers.get("Authorization", "")
    expected = f"Bearer {secret}"
    if not secret or not hmac.compare_digest(authorization, expected):
        return jsonify(error="Não autorizado."), 401
    if not current_app.config.get("CRON_ENABLED", True):
        return jsonify(error="Cron de lembretes indisponível na homologação."), 403

    pix_enabled = (
        current_app.config.get("MEMBERSHIP_PIX_ENABLED") is True
        and current_app.config.get("EXTERNAL_PAYMENTS_ENABLED") is True
    )

    if batch_only and not pix_enabled:
        return jsonify(
            ok=True, sent=0,
            reason="Pix de mensalidades desativado."
        )

    db = get_db()
    settings = get_reminder_settings(db)
    today = local_today()
    transfer_push_sent = 0
    birthday_push_sent = 0

    if not batch_only:
        transfer_push_sent = send_transfer_window_notifications(
            db, today.year
        ) if today.month == 2 else 0

        birthday_push_sent = send_birthday_notifications(
            db, today
        )
    if not settings["enabled"]:
        return jsonify(ok=True, sent=0, transfer_push_sent=transfer_push_sent, birthday_push_sent=birthday_push_sent, reason="Lembretes desativados.")
    if today.day != settings["schedule_day"]:
        return jsonify(ok=True, sent=0, transfer_push_sent=transfer_push_sent, birthday_push_sent=birthday_push_sent, reason="Fora do dia programado.")
    sender, password = smtp_configuration()
    if not sender or not password:
        current_app.logger.error("Lembretes habilitados sem configuração SMTP completa.")
        return jsonify(error="Configuração de e-mail incompleta.", transfer_push_sent=transfer_push_sent, birthday_push_sent=birthday_push_sent), 503
    try:
        result = dispatch_reminders(
            db, settings, sender, password, today,
            config=current_app.config,
            limit=1 if pix_enabled else None,
            email_only=batch_only,
        )
    except StaticPixPolicyError:
        current_app.logger.warning("Cron bloqueado: política de dados financeiros indisponível.")
        return jsonify(error="Não foi possível validar com segurança o conteúdo dos lembretes."), 503
    return jsonify(ok=result["failed"] == 0, transfer_push_sent=transfer_push_sent, birthday_push_sent=birthday_push_sent, **result), 200 if result["failed"] == 0 else 502


@bp.get("/cron/weekly-tribute")
def weekly_tribute_cron():
    if not _weekly_tribute_cron_authorized():
        return jsonify(error="Não autorizado."), 401

    now = datetime.now(SAO_PAULO)
    today = now.date()
    schedule = get_db().execute(
        "SELECT enabled,hour FROM tribute_schedules WHERE weekday=?", (today.weekday(),)
    ).fetchone()
    if not schedule or not int(schedule["enabled"] or 0) or int(schedule["hour"]) != now.hour:
        return jsonify(ok=True, sent=0, reason="Fora do horário programado.")

    sent = send_weekly_tribute_notifications(get_db(), today)
    return jsonify(ok=True, sent=sent)
