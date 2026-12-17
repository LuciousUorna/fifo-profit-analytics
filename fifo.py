"""Расчёт себестоимости реализованного товара методом FIFO.

Чистая функция без обращений к БД: на вход — поступления и продажи,
на выход — список списаний партий (sale_id, receipt_id, qty, unit_cost_kop).

Правила:
- партии (лоты) упорядочены по (дата, id), продажи — по (дата, id);
- продажа списывается из самой ранней партии с ненулевым остатком,
  поступившей НЕ ПОЗЖЕ даты продажи;
- частичное списание допускается: одна партия может покрыть несколько продаж
  (одна строка списания на пару «продажа — партия»);
- нехватка остатка на дату продажи -> OversellError (отрицательных остатков
  и частичных списаний не бывает); пересчёт идёт по всем продажам, поэтому
  запись задним числом может сделать дефицитной уже существующую более позднюю
  продажу — ошибка называет товар, дату и количества именно этой продажи.
"""
from typing import Iterable, List, NamedTuple


class OversellError(Exception):
    """Продажа превышает доступный остаток на дату продажи.

    Несёт данные для сообщения интерфейсу: товар, дата продажи, сколько
    требуется и сколько доступно. Название товара подставляет интерфейс —
    расчёт FIFO работает с идентификаторами, а не со справочником.
    """

    def __init__(self, product_id: int, date: str, required: int, available: int):
        self.product_id = product_id
        self.date = date
        self.required = required
        self.available = available
        super().__init__(
            f"недостаточно остатка товара #{product_id} на {date}: "
            f"доступно {available} шт, требуется {required} шт"
        )


class Allocation(NamedTuple):
    sale_id: int
    receipt_id: int
    qty: int
    unit_cost_kop: int


class _Lot:
    __slots__ = ("id", "date", "remaining", "unit_cost_kop")

    def __init__(self, receipt):
        self.id = receipt["id"]
        self.date = receipt["date"]
        self.remaining = receipt["qty"]
        self.unit_cost_kop = receipt["unit_cost_kop"]


def allocate(receipts: Iterable[dict], sales: Iterable[dict]) -> List[Allocation]:
    """Вернуть списания партий в себестоимость продаж.

    receipts: записи с ключами id, product_id, date, qty, unit_cost_kop.
    sales:    записи с ключами id, product_id, date, qty.
    """
    lots_by_product = {}
    for receipt in sorted(receipts, key=lambda r: (r["date"], r["id"])):
        lots_by_product.setdefault(receipt["product_id"], []).append(_Lot(receipt))

    allocations: List[Allocation] = []
    for sale in sorted(sales, key=lambda s: (s["date"], s["id"])):
        need = sale["qty"]
        for lot in lots_by_product.get(sale["product_id"], ()):
            if need == 0:
                break
            if lot.remaining == 0 or lot.date > sale["date"]:
                continue
            taken = min(lot.remaining, need)
            lot.remaining -= taken
            need -= taken
            allocations.append(
                Allocation(sale["id"], lot.id, taken, lot.unit_cost_kop)
            )
        if need > 0:
            raise OversellError(
                product_id=sale["product_id"],
                date=sale["date"],
                required=sale["qty"],
                available=sale["qty"] - need,
            )
    return allocations
