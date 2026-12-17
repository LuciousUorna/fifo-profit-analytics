"""Веб-интерфейс управленческой аналитики: дашборд, списки, формы, детализация."""
import datetime as dt
import os
from typing import Optional

from flask import Flask, abort, g, redirect, render_template, request, url_for

import db
from fifo import OversellError

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "analytics.db"))

app = Flask(__name__)


# --- Подключение к БД -------------------------------------------------------

def get_conn():
    if "conn" not in g:
        g.conn = db.connect(DB_PATH)
    return g.conn


@app.teardown_appcontext
def close_conn(_exc):
    conn = g.pop("conn", None)
    if conn is not None:
        conn.close()


# --- Форматирование ---------------------------------------------------------

@app.template_filter("rub")
def rub(amount_kop):
    """Копейки -> строка в рублях с разделителем разрядов."""
    rubles = (amount_kop or 0) / 100
    text = f"{rubles:,.2f}".replace(",", "\u00a0").replace(".", ",")
    if text.endswith(",00"):
        text = text[:-3]
    return f"{text}\u00a0₽"


@app.template_filter("pct")
def pct(value):
    return f"{value:.1f}%".replace(".", ",")


EXPENSE_NAMES = {"commission": "Комиссия", "logistics": "Логистика", "ads": "Реклама"}


@app.template_filter("expense_name")
def expense_name(expense_type):
    return EXPENSE_NAMES.get(expense_type, expense_type)


# --- Период -----------------------------------------------------------------

def get_period():
    """Период из query-параметров; по умолчанию — весь диапазон данных.

    Границы периода участвуют в сравнении дат-строк в SQL, поэтому некорректная
    дата в адресе не «фильтрует как-нибудь», а отклоняется с кодом 400.
    """
    conn = get_conn()
    bounds = conn.execute(
        "SELECT MIN(d) AS lo, MAX(d) AS hi FROM ("
        "  SELECT date AS d FROM receipt UNION ALL SELECT date FROM sale)"
    ).fetchone()
    today = dt.date.today().isoformat()
    default_from = bounds["lo"] or today
    default_to = max(bounds["hi"] or today, today)
    date_from = _period_bound(request.args.get("from"), default_from, "с")
    date_to = _period_bound(request.args.get("to"), default_to, "по")
    if date_from > date_to:
        abort(400, description="Начало периода позже его конца.")
    return date_from, date_to


def _period_bound(value: Optional[str], default: str, label: str) -> str:
    if not value:
        return default
    try:
        return _require_date(value)
    except ValueError as exc:
        abort(400, description=f"Период «{label}»: {exc}")


def period_args(date_from, date_to, **extra):
    args = {"from": date_from, "to": date_to}
    args.update({k: v for k, v in extra.items() if v})
    return args


@app.context_processor
def inject_helpers():
    return {"period_args": period_args}


# --- Страницы ---------------------------------------------------------------

@app.route("/")
def dashboard():
    conn = get_conn()
    date_from, date_to = get_period()
    rows = db.report_rows(conn, date_from, date_to)
    stock = db.stock_rows(conn, date_to)
    return render_template(
        "dashboard.html",
        date_from=date_from,
        date_to=date_to,
        totals=db.totals(rows),
        by_product=db.group_rows(rows, "product_id", "product_name"),
        by_marketplace=db.group_rows(rows, "marketplace_id", "marketplace_name"),
        rows=rows,
        stock=stock,
        stock_qty=sum(r["remaining"] for r in stock),
        stock_value_kop=sum(r["value_kop"] for r in stock),
    )


@app.route("/receipts")
def receipts():
    return _render_receipts()


def _render_receipts(error=None, status=200):
    conn = get_conn()
    date_from, date_to = get_period()
    html = render_template(
        "receipts.html",
        date_from=date_from,
        date_to=date_to,
        receipts=db.list_receipts(conn, date_from, date_to),
        products=db.products(conn),
        today=dt.date.today().isoformat(),
        error=error,
    )
    return html if status == 200 else (html, status)


@app.route("/receipts", methods=["POST"])
def add_receipt():
    conn = get_conn()
    try:
        product_id = _require_reference(request.form["product_id"], db.products(conn), "товар")
        date = _require_date(request.form["date"])
        qty = _require_qty(request.form["qty"])
        unit_cost_kop = _require_money(request.form["unit_cost"], "цена закупки")
    except (KeyError, ValueError) as exc:
        return _render_receipts(error=f"Некорректные данные: {exc}", status=400)
    db.add_receipt(conn, product_id, date, qty, unit_cost_kop)
    return redirect(url_for("receipts", **{"from": request.args.get("from"),
                                           "to": request.args.get("to")}))


@app.route("/sales")
def sales():
    return _render_sales()


def _render_sales(error=None, status=200):
    conn = get_conn()
    date_from, date_to = get_period()
    product_id = request.args.get("product_id", type=int)
    marketplace_id = request.args.get("marketplace_id", type=int)
    rows = db.list_sales(conn, date_from, date_to, product_id, marketplace_id)
    html = render_template(
        "sales.html",
        date_from=date_from,
        date_to=date_to,
        product_id=product_id,
        marketplace_id=marketplace_id,
        sales=rows,
        sum_revenue=sum(r["revenue_kop"] for r in rows),
        sum_cogs=sum(r["cogs_kop"] for r in rows),
        sum_expenses=sum(r["expenses_kop"] for r in rows),
        sum_profit=sum(r["profit_kop"] for r in rows),
        products=db.products(conn),
        marketplaces=db.marketplaces(conn),
        today=dt.date.today().isoformat(),
        error=error,
    )
    return html if status == 200 else (html, status)


@app.route("/sales", methods=["POST"])
def add_sale():
    conn = get_conn()
    try:
        product_id = _require_reference(request.form["product_id"], db.products(conn), "товар")
        marketplace_id = _require_reference(
            request.form["marketplace_id"], db.marketplaces(conn), "площадка")
        date = _require_date(request.form["date"])
        qty = _require_qty(request.form["qty"])
        unit_price_kop = _require_money(request.form["unit_price"], "цена продажи")
        expenses_kop = {
            expense_type: _require_money(request.form.get(expense_type) or 0,
                                         EXPENSE_NAMES[expense_type].lower())
            for expense_type in db.EXPENSE_TYPES
        }
    except (KeyError, ValueError) as exc:
        return _render_sales(error=f"Некорректные данные: {exc}", status=400)
    try:
        db.add_sale(conn, product_id, marketplace_id, date, qty, unit_price_kop,
                    expenses_kop)
    except OversellError as exc:
        names = {p["id"]: p["name"] for p in db.products(conn)}
        return _render_sales(
            error=(f"Продажа отклонена: не хватает остатка. Товар «{names[exc.product_id]}», "
                   f"продажа от {exc.date}: доступно {exc.available} шт, "
                   f"требуется {exc.required} шт."),
            status=400,
        )
    return redirect(url_for("sales", **{"from": request.args.get("from"),
                                        "to": request.args.get("to")}))


@app.route("/sales/<int:sale_id>")
def sale_detail(sale_id):
    detail = db.sale_detail(get_conn(), sale_id)
    date_from, date_to = get_period()
    if detail is None:
        return render_template("not_found.html", what=f"Продажа #{sale_id}",
                               date_from=date_from, date_to=date_to), 404
    return render_template("sale_detail.html", date_from=date_from, date_to=date_to,
                           **detail)


# --- Проверка данных на границе ---------------------------------------------
# Всё, что приходит из формы или адреса, проверяется здесь и превращается либо
# в корректное значение, либо в ValueError с текстом для пользователя (ответ 400).
# В базу не уходит ничего непроверенного.

def _require_date(value: str) -> str:
    """Строго канонический ISO-формат ГГГГ-ММ-ДД.

    `fromisoformat` принимает и другие формы (`20261204`, `2026-W49-1`), а даты
    хранятся и сравниваются как строки — неканоническая запись ломала бы порядок
    FIFO и фильтр периода. Поэтому результат разбора сверяется с исходной строкой.
    """
    try:
        parsed = dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError("дата должна быть в формате ГГГГ-ММ-ДД.") from None
    if parsed.isoformat() != value:
        raise ValueError("дата должна быть в формате ГГГГ-ММ-ДД.")
    return value


def _require_qty(value) -> int:
    try:
        qty = int(str(value).strip())
    except ValueError:
        raise ValueError("количество должно быть целым числом штук.") from None
    if qty <= 0:
        raise ValueError("количество должно быть больше нуля.")
    if qty > db.MAX_QTY:
        raise ValueError(f"количество не должно превышать {db.MAX_QTY} шт.")
    return qty


def _require_money(value, label: str) -> int:
    """Рубли -> копейки; отрицательных сумм в операциях не бывает."""
    try:
        kopecks = db.to_kop(value)
    except ValueError as exc:
        raise ValueError(f"{label} — {exc}") from None
    if kopecks < 0:
        raise ValueError(f"{label} — сумма не может быть отрицательной.")
    return kopecks


def _require_reference(value, rows, label: str) -> int:
    """Идентификатор из справочника: неизвестный -> 400, а не нарушение FK."""
    try:
        ident = int(str(value).strip())
    except ValueError:
        raise ValueError(f"{label} — нужен числовой идентификатор.") from None
    if not any(row["id"] == ident for row in rows):
        raise ValueError(f"{label} #{ident} — нет такой записи в справочнике.")
    return ident


def _bootstrap():
    """Создать схему и загрузить тестовые данные при старте (если БД пуста)."""
    conn = db.connect(DB_PATH)
    try:
        db.init_db(conn)
    finally:
        conn.close()


_bootstrap()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)), debug=False)
