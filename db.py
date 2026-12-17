"""Доступ к данным: схема, загрузка тестовых данных, запись операций, отчёты.

Деньги хранятся и считаются в копейках (INTEGER); рубли — только на границе
интерфейса. Любая запись поступления или продажи выполняется в одной
транзакции вместе с полным пересчётом FIFO: это делает корректными данные,
пришедшие задним числом.
"""
import json
import os
import sqlite3
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Dict, List, Optional

from fifo import OversellError, allocate

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SCHEMA_PATH = os.path.join(BASE_DIR, "schema.sql")
SEED_PATH = os.path.join(BASE_DIR, "seed.json")
REPORT_SQL_PATH = os.path.join(BASE_DIR, "sql", "report.sql")

EXPENSE_TYPES = ("commission", "logistics", "ads")

# Границы значений: суммы и количества должны помещаться в INTEGER SQLite
# (64 бита) с запасом на произведения «количество × цена» и суммы по отчёту.
MAX_AMOUNT_KOP = 100_000_000_000  # 1 млрд ₽ за единицу
MAX_QTY = 1_000_000               # 1 млн шт в одной операции
_KOPECK = Decimal("0.01")

# Остатки на дату: партии, поступившие до даты, минус списания по продажам
# до этой же даты. Ограничение по обеим датам обязательно, иначе остаток
# «на прошлую дату» уменьшался бы будущими продажами.
STOCK_SQL = """
SELECT r.id                AS receipt_id,
       r.product_id        AS product_id,
       p.name              AS product_name,
       r.date              AS date,
       r.qty               AS qty,
       r.unit_cost_kop     AS unit_cost_kop,
       r.qty - COALESCE((
           SELECT SUM(ca.qty)
           FROM cogs_allocation ca
           JOIN sale s ON s.id = ca.sale_id
           WHERE ca.receipt_id = r.id AND s.date <= :date_to
       ), 0)               AS remaining
FROM receipt r
JOIN product p ON p.id = r.product_id
WHERE r.date <= :date_to
ORDER BY p.name, r.date, r.id
"""


def connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Создать схему и, если БД пуста, загрузить тестовые данные из seed.json."""
    with open(SCHEMA_PATH, encoding="utf-8") as fh:
        conn.executescript(fh.read())
    if conn.execute("SELECT COUNT(*) FROM product").fetchone()[0] == 0:
        _load_seed(conn)


def _load_seed(conn: sqlite3.Connection) -> None:
    with open(SEED_PATH, encoding="utf-8") as fh:
        seed = json.load(fh)
    with conn:
        conn.executemany(
            "INSERT INTO product (id, name) VALUES (:id, :name)", seed["products"]
        )
        conn.executemany(
            "INSERT INTO marketplace (id, code, name) VALUES (:id, :code, :name)",
            seed["marketplaces"],
        )
        conn.executemany(
            "INSERT INTO marketplace_listing (product_id, marketplace_id, external_sku)"
            " VALUES (:product_id, :marketplace_id, :external_sku)",
            seed["listings"],
        )
        for row in seed["receipts"]:
            conn.execute(
                "INSERT INTO receipt (id, product_id, date, qty, unit_cost_kop)"
                " VALUES (?, ?, ?, ?, ?)",
                (row["id"], row["product_id"], row["date"], row["qty"],
                 to_kop(row["unit_cost"])),
            )
        for row in seed["sales"]:
            conn.execute(
                "INSERT INTO sale (id, product_id, marketplace_id, date, qty, unit_price_kop)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (row["id"], row["product_id"], row["marketplace_id"], row["date"],
                 row["qty"], to_kop(row["unit_price"])),
            )
        for row in seed["financial_operations"]:
            sale = conn.execute(
                "SELECT product_id, marketplace_id, date FROM sale WHERE id = ?",
                (row["sale_id"],),
            ).fetchone()
            conn.execute(
                "INSERT INTO financial_operation"
                " (sale_id, product_id, marketplace_id, date, type, amount_kop)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (row["sale_id"], sale["product_id"], sale["marketplace_id"],
                 sale["date"], row["type"], to_kop(row["amount"])),
            )
        _rebuild_cogs(conn)


def to_kop(rubles) -> int:
    """Рубли -> копейки через Decimal (половина копейки — вверх).

    Через float «0.285» дало бы 28 копеек вместо 29. Некорректное или
    непредставимое значение -> ValueError с текстом для интерфейса.
    """
    try:
        amount = Decimal(str(rubles).strip())
    except (InvalidOperation, ValueError):
        raise ValueError("сумма в рублях должна быть числом, например 1000.50.") from None
    if not amount.is_finite():
        raise ValueError("сумма в рублях должна быть конечным числом.")
    if abs(amount) * 100 > MAX_AMOUNT_KOP:
        raise ValueError(
            f"сумма не должна превышать {MAX_AMOUNT_KOP // 100:,} ₽.".replace(",", "\u00a0")
        )
    return int(amount.quantize(_KOPECK, rounding=ROUND_HALF_UP) * 100)


# --- FIFO -------------------------------------------------------------------

def _rebuild_cogs(conn: sqlite3.Connection) -> None:
    """Полностью пересчитать списания партий. Вызывается внутри транзакции."""
    receipts = [dict(r) for r in conn.execute(
        "SELECT id, product_id, date, qty, unit_cost_kop FROM receipt")]
    sales = [dict(r) for r in conn.execute(
        "SELECT id, product_id, date, qty FROM sale")]
    allocations = allocate(receipts, sales)
    conn.execute("DELETE FROM cogs_allocation")
    conn.executemany(
        "INSERT INTO cogs_allocation (sale_id, receipt_id, qty, unit_cost_kop)"
        " VALUES (?, ?, ?, ?)",
        allocations,
    )


# --- Запись операций --------------------------------------------------------

def add_receipt(conn, product_id: int, date: str, qty: int, unit_cost_kop: int) -> int:
    with conn:
        cur = conn.execute(
            "INSERT INTO receipt (product_id, date, qty, unit_cost_kop) VALUES (?, ?, ?, ?)",
            (product_id, date, qty, unit_cost_kop),
        )
        _rebuild_cogs(conn)
    return cur.lastrowid


def add_sale(conn, product_id: int, marketplace_id: int, date: str, qty: int,
             unit_price_kop: int, expenses_kop: Dict[str, int]) -> int:
    """Добавить продажу с расходами по ней. Нехватка остатка -> OversellError, откат."""
    with conn:
        cur = conn.execute(
            "INSERT INTO sale (product_id, marketplace_id, date, qty, unit_price_kop)"
            " VALUES (?, ?, ?, ?, ?)",
            (product_id, marketplace_id, date, qty, unit_price_kop),
        )
        sale_id = cur.lastrowid
        for expense_type in EXPENSE_TYPES:
            amount = expenses_kop.get(expense_type) or 0
            if amount:
                conn.execute(
                    "INSERT INTO financial_operation"
                    " (sale_id, product_id, marketplace_id, date, type, amount_kop)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (sale_id, product_id, marketplace_id, date, expense_type, amount),
                )
        _rebuild_cogs(conn)
    return sale_id


# --- Отчётность -------------------------------------------------------------

def report_rows(conn, date_from: str, date_to: str) -> List[dict]:
    """Показатели по парам «товар — маркетплейс» за период (sql/report.sql)."""
    with open(REPORT_SQL_PATH, encoding="utf-8") as fh:
        query = fh.read()
    return [dict(r) for r in conn.execute(
        query, {"date_from": date_from, "date_to": date_to})]


def totals(rows: List[dict]) -> dict:
    """Свод по строкам отчёта: выручка, себестоимость, расходы, прибыль, маржа."""
    agg = {key: sum(r[key] for r in rows) for key in
           ("qty", "revenue_kop", "cogs_kop", "commission_kop", "logistics_kop",
            "ads_kop", "expenses_kop", "profit_kop")}
    agg["margin_pct"] = (
        100.0 * agg["profit_kop"] / agg["revenue_kop"] if agg["revenue_kop"] else 0.0
    )
    return agg


def group_rows(rows: List[dict], key_id: str, key_name: str) -> List[dict]:
    """Свернуть строки отчёта по товару или по маркетплейсу."""
    grouped: Dict[int, dict] = {}
    for row in rows:
        item = grouped.setdefault(row[key_id], {"id": row[key_id],
                                                "name": row[key_name], "qty": 0,
                                                "revenue_kop": 0, "cogs_kop": 0,
                                                "commission_kop": 0, "logistics_kop": 0,
                                                "ads_kop": 0, "expenses_kop": 0,
                                                "profit_kop": 0})
        for key in ("qty", "revenue_kop", "cogs_kop", "commission_kop",
                    "logistics_kop", "ads_kop", "expenses_kop", "profit_kop"):
            item[key] += row[key]
    result = list(grouped.values())
    for item in result:
        item["margin_pct"] = (
            100.0 * item["profit_kop"] / item["revenue_kop"] if item["revenue_kop"] else 0.0
        )
    return sorted(result, key=lambda i: i["profit_kop"], reverse=True)


def stock_rows(conn, date_to: str) -> List[dict]:
    """Остатки по партиям на дату: количество и стоимость по цене закупки."""
    rows = []
    for row in conn.execute(STOCK_SQL, {"date_to": date_to}):
        item = dict(row)
        if item["remaining"] <= 0:
            continue
        item["value_kop"] = item["remaining"] * item["unit_cost_kop"]
        rows.append(item)
    return rows


# --- Списки и детализация ---------------------------------------------------

def list_receipts(conn, date_from: str, date_to: str) -> List[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT r.id, r.date, r.qty, r.unit_cost_kop, p.name AS product_name,"
        "       r.qty * r.unit_cost_kop AS total_kop"
        " FROM receipt r JOIN product p ON p.id = r.product_id"
        " WHERE r.date BETWEEN :date_from AND :date_to"
        " ORDER BY r.date, r.id",
        {"date_from": date_from, "date_to": date_to})]


def list_sales(conn, date_from: str, date_to: str, product_id: Optional[int] = None,
               marketplace_id: Optional[int] = None) -> List[dict]:
    """Продажи периода с себестоимостью, расходами и прибылью по каждой строке."""
    sql = (
        "SELECT s.id, s.date, s.qty, s.unit_price_kop,"
        "       p.name AS product_name, m.name AS marketplace_name,"
        "       s.qty * s.unit_price_kop AS revenue_kop,"
        "       COALESCE((SELECT SUM(ca.qty * ca.unit_cost_kop) FROM cogs_allocation ca"
        "                 WHERE ca.sale_id = s.id), 0) AS cogs_kop,"
        "       COALESCE((SELECT SUM(fo.amount_kop) FROM financial_operation fo"
        "                 WHERE fo.sale_id = s.id), 0) AS expenses_kop"
        " FROM sale s"
        " JOIN product p ON p.id = s.product_id"
        " JOIN marketplace m ON m.id = s.marketplace_id"
        " WHERE s.date BETWEEN :date_from AND :date_to"
    )
    params = {"date_from": date_from, "date_to": date_to}
    if product_id:
        sql += " AND s.product_id = :product_id"
        params["product_id"] = product_id
    if marketplace_id:
        sql += " AND s.marketplace_id = :marketplace_id"
        params["marketplace_id"] = marketplace_id
    sql += " ORDER BY s.date, s.id"
    rows = []
    for row in conn.execute(sql, params):
        item = dict(row)
        item["profit_kop"] = item["revenue_kop"] - item["cogs_kop"] - item["expenses_kop"]
        item["margin_pct"] = (
            100.0 * item["profit_kop"] / item["revenue_kop"] if item["revenue_kop"] else 0.0
        )
        rows.append(item)
    return rows


def sale_detail(conn, sale_id: int) -> Optional[dict]:
    """Продажа, списанные партии FIFO и расходы — для детализации расчёта."""
    sale = conn.execute(
        "SELECT s.*, p.name AS product_name, m.name AS marketplace_name"
        " FROM sale s JOIN product p ON p.id = s.product_id"
        " JOIN marketplace m ON m.id = s.marketplace_id WHERE s.id = ?",
        (sale_id,),
    ).fetchone()
    if sale is None:
        return None
    lots = [dict(r) for r in conn.execute(
        "SELECT ca.receipt_id, ca.qty, ca.unit_cost_kop, r.date,"
        "       ca.qty * ca.unit_cost_kop AS total_kop"
        " FROM cogs_allocation ca JOIN receipt r ON r.id = ca.receipt_id"
        " WHERE ca.sale_id = ? ORDER BY r.date, r.id", (sale_id,))]
    expenses = [dict(r) for r in conn.execute(
        "SELECT type, amount_kop FROM financial_operation WHERE sale_id = ?"
        " ORDER BY type", (sale_id,))]
    revenue_kop = sale["qty"] * sale["unit_price_kop"]
    cogs_kop = sum(lot["total_kop"] for lot in lots)
    expenses_kop = sum(e["amount_kop"] for e in expenses)
    profit_kop = revenue_kop - cogs_kop - expenses_kop
    return {
        "sale": dict(sale),
        "lots": lots,
        "expenses": expenses,
        "revenue_kop": revenue_kop,
        "cogs_kop": cogs_kop,
        "expenses_kop": expenses_kop,
        "profit_kop": profit_kop,
        "margin_pct": 100.0 * profit_kop / revenue_kop if revenue_kop else 0.0,
    }


def products(conn) -> List[dict]:
    return [dict(r) for r in conn.execute("SELECT id, name FROM product ORDER BY name")]


def marketplaces(conn) -> List[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT id, code, name FROM marketplace ORDER BY name")]


__all__ = [
    "OversellError", "connect", "init_db", "to_kop", "add_receipt", "add_sale",
    "report_rows", "totals", "group_rows", "stock_rows", "list_receipts",
    "list_sales", "sale_detail", "products", "marketplaces", "EXPENSE_TYPES",
]
