"""Автотесты ключевой бизнес-логики: FIFO, отчётные показатели, остатки,
а также проверки данных на границе веб-интерфейса.

Полностью офлайн: БД SQLite в памяти (расчёты) или во временном каталоге (веб-тесты),
данные — из seed.json.
"""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Веб-тестам нужна файловая БД: каждый запрос открывает своё соединение.
# Путь задаётся до импорта app, который создаёт схему при старте, — каталог
# проекта остаётся чистым.
_TMP_DIR = tempfile.TemporaryDirectory(prefix="analytics-tests-")
os.environ["DB_PATH"] = os.path.join(_TMP_DIR.name, "web.db")

import app as web
import db
from fifo import OversellError, allocate


@pytest.fixture()
def conn():
    c = db.connect(":memory:")
    db.init_db(c)
    yield c
    c.close()


@pytest.fixture()
def client():
    """Тестовый клиент Flask на чистой БД с тестовыми данными."""
    if os.path.exists(web.DB_PATH):
        os.remove(web.DB_PATH)
    web._bootstrap()
    with web.app.test_client() as c:
        yield c


def _sale_form(**overrides):
    form = {"product_id": "1", "marketplace_id": "1", "date": "2026-12-08",
            "qty": "1", "unit_price": "1500"}
    form.update(overrides)
    return form


def _receipt_form(**overrides):
    form = {"product_id": "1", "date": "2026-12-08", "qty": "1", "unit_cost": "1000"}
    form.update(overrides)
    return form


def _count(table):
    conn_ = db.connect(web.DB_PATH)
    try:
        return conn_.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        conn_.close()


def test_fifo_splits_lots_and_matches_golden_cogs(conn):
    """Продажа 2 шт товара А списывается из двух партий: 1x800 + 1x1000.

    Проверяет частичное списание партии и остаток партии для следующей продажи.
    """
    alloc = {
        (row["sale_id"], row["receipt_id"]): (row["qty"], row["unit_cost_kop"])
        for row in conn.execute("SELECT * FROM cogs_allocation")
    }
    # Продажа 1 (05.12, Ozon, 2 шт): партия 1 (01.12, 800) + партия 2 (03.12, 1000)
    assert alloc[(1, 1)] == (1, 80000)
    assert alloc[(1, 2)] == (1, 100000)
    # Продажа 2 (06.12, WB, 1 шт): остаток партии 2
    assert alloc[(2, 2)] == (1, 100000)
    # Продажа 3 (07.12, Ozon, товар Б, 2 шт): партия 3
    assert alloc[(3, 3)] == (2, 60000)

    cogs_by_sale = dict(
        conn.execute(
            "SELECT sale_id, SUM(qty * unit_cost_kop) FROM cogs_allocation GROUP BY sale_id"
        )
    )
    assert cogs_by_sale == {1: 180000, 2: 100000, 3: 120000}


def test_oversell_is_rejected(conn):
    """Продажа больше доступного остатка отклоняется, БД не меняется."""
    with pytest.raises(OversellError):
        db.add_sale(
            conn,
            product_id=2,  # Товар Б: 5 поступило, 2 продано -> доступно 3
            marketplace_id=1,
            date="2026-12-10",
            qty=4,
            unit_price_kop=120000,
            expenses_kop={},
        )
    assert conn.execute("SELECT COUNT(*) FROM sale").fetchone()[0] == 3
    # Пересчёт FIFO не пострадал от отката
    assert conn.execute("SELECT SUM(qty) FROM cogs_allocation").fetchone()[0] == 5

    # Партия, поступившая ПОЗЖЕ продажи, в списание не идёт
    db.add_receipt(conn, product_id=2, date="2026-12-20", qty=10, unit_cost_kop=70000)
    with pytest.raises(OversellError):
        db.add_sale(
            conn,
            product_id=2,
            marketplace_id=1,
            date="2026-12-10",
            qty=4,
            unit_price_kop=120000,
            expenses_kop={},
        )


def test_report_totals_and_stock(conn):
    """Выручка, расходы, себестоимость, прибыль, маржинальность и остатки."""
    rows = db.report_rows(conn, "2026-12-01", "2026-12-31")
    t = db.totals(rows)
    assert t["revenue_kop"] == 690000
    assert t["expenses_kop"] == 129000
    assert t["cogs_kop"] == 400000
    assert t["profit_kop"] == 161000
    assert round(t["margin_pct"], 1) == 23.3

    stock = db.stock_rows(conn, "2026-12-31")
    assert sum(r["remaining"] for r in stock) == 4  # 1 шт товара А + 3 шт товара Б
    assert sum(r["value_kop"] for r in stock) == 280000  # 1x1000 + 3x600

    # Остатки на дату: до первой продажи списаний нет
    early = db.stock_rows(conn, "2026-12-04")
    assert sum(r["value_kop"] for r in early) == 680000  # все закупки 800+3000+3000

    # Период сужается -> в отчёт попадают только продажи периода
    only_first = db.totals(db.report_rows(conn, "2026-12-01", "2026-12-05"))
    assert only_first["revenue_kop"] == 300000
    assert only_first["cogs_kop"] == 180000
    assert only_first["expenses_kop"] == 55000


def test_allocate_is_pure_and_handles_backdated_receipt():
    """Чистая функция FIFO: задним числом добавленное поступление меняет списание."""
    receipts = [
        {"id": 1, "product_id": 1, "date": "2026-12-03", "qty": 2, "unit_cost_kop": 100000},
        {"id": 2, "product_id": 1, "date": "2026-12-01", "qty": 1, "unit_cost_kop": 80000},
    ]
    sales = [{"id": 1, "product_id": 1, "date": "2026-12-05", "qty": 2}]
    result = allocate(receipts, sales)
    assert [(a.receipt_id, a.qty, a.unit_cost_kop) for a in result] == [
        (2, 1, 80000),
        (1, 1, 100000),
    ]


# --- Проверка данных на границе интерфейса ---------------------------------

def test_to_kop_rounds_half_up_without_float_errors():
    """Рубли -> копейки через Decimal: половина копейки округляется вверх."""
    assert db.to_kop("0.285") == 29       # через float было бы 28
    assert db.to_kop("0.284") == 28
    assert db.to_kop("1000.50") == 100050
    assert db.to_kop(1500) == 150000
    assert db.to_kop("0") == 0
    for bad in ("inf", "-inf", "nan", "1000,50", "", "абв", "1e400"):
        with pytest.raises(ValueError):
            db.to_kop(bad)
    with pytest.raises(ValueError):
        db.to_kop("1e30")                 # не помещается в INTEGER SQLite


def test_date_must_be_canonical_iso(client):
    """Дата принимается только как ГГГГ-ММ-ДД и хранится нормализованной."""
    before = _count("sale")
    for bad_date in ("20261204", "2026-W49-1", "2026-13-01", "04.12.2026", "", "2026-12-4"):
        resp = client.post("/sales", data=_sale_form(date=bad_date))
        assert resp.status_code == 400, bad_date
        resp = client.post("/receipts", data=_receipt_form(date=bad_date))
        assert resp.status_code == 400, bad_date
    assert _count("sale") == before

    assert client.post("/sales", data=_sale_form(date="2026-12-08")).status_code == 302
    conn_ = db.connect(web.DB_PATH)
    try:
        assert conn_.execute("SELECT date FROM sale ORDER BY id DESC").fetchone()[0] == "2026-12-08"
    finally:
        conn_.close()


def test_invalid_numbers_are_rejected_with_400(client):
    """Некорректные цена и количество -> 400 с понятным текстом, а не 500."""
    before = _count("sale")
    bad_forms = [
        _sale_form(unit_price="inf"),
        _sale_form(unit_price="nan"),
        _sale_form(unit_price="1e30"),
        _sale_form(unit_price="1000,50"),
        _sale_form(unit_price="абв"),
        _sale_form(unit_price="-1"),
        _sale_form(qty="0"),
        _sale_form(qty="-3"),
        _sale_form(qty="1.5"),
        _sale_form(qty="абв"),
        _sale_form(qty="1000000000"),
        _sale_form(commission="inf"),
        _receipt_form(unit_cost="inf"),
        _receipt_form(unit_cost="1e30"),
        _receipt_form(qty="0"),
    ]
    for form in bad_forms:
        route = "/receipts" if "unit_cost" in form else "/sales"
        resp = client.post(route, data=form)
        assert resp.status_code == 400, form
        assert "Некорректные данные" in resp.get_data(as_text=True)
    assert _count("sale") == before


def test_unknown_reference_ids_are_rejected_with_400(client):
    """Несуществующие товар и площадка -> 400, а не 500 по нарушению FK."""
    for form, route in ((_sale_form(product_id="999"), "/sales"),
                        (_sale_form(marketplace_id="999"), "/sales"),
                        (_receipt_form(product_id="999"), "/receipts")):
        resp = client.post(route, data=form)
        assert resp.status_code == 400
        text = resp.get_data(as_text=True)
        assert "999" in text


def test_period_params_are_validated(client):
    """Некорректный период -> 400; корректный -> 200."""
    assert client.get("/?from=2026-12-01&to=2026-12-31").status_code == 200
    for query in ("?from=abc", "?to=zzz", "?from=20261201", "?from=2026-13-01",
                  "?from=2026-12-31&to=2026-12-01"):
        for page in ("/", "/receipts", "/sales"):
            assert client.get(page + query).status_code == 400, page + query


def test_oversell_message_names_product_and_available_qty(client):
    """Отказ по остатку называет товар по имени и доступное количество на дату."""
    resp = client.post("/sales", data=_sale_form(product_id="2", date="2026-12-10", qty="4"))
    assert resp.status_code == 400
    text = resp.get_data(as_text=True)
    assert "Товар Б" in text
    assert "2026-12-10" in text
    assert "доступно 3" in text
    assert "требуется 4" in text


def test_listing_allows_several_skus_of_one_product_on_one_marketplace(conn):
    """Один товар может иметь несколько карточек на площадке (FBO/FBS, размеры)."""
    with conn:
        conn.execute(
            "INSERT INTO marketplace_listing (product_id, marketplace_id, external_sku)"
            " VALUES (1, 1, 'OZ-A-001-FBS')"
        )
    assert conn.execute(
        "SELECT COUNT(*) FROM marketplace_listing WHERE product_id = 1 AND marketplace_id = 1"
    ).fetchone()[0] == 2
