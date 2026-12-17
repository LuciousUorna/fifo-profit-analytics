-- Управленческая аналитика товарного бизнеса — структура БД (SQLite).
-- Денежные суммы хранятся в копейках (INTEGER) — без ошибок округления float.
-- Даты — ISO-строки 'YYYY-MM-DD'.

PRAGMA foreign_keys = ON;

-- Справочник товаров.
CREATE TABLE IF NOT EXISTS product (
    id   INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);

-- Справочник площадок (Ozon, Wildberries, ...).
CREATE TABLE IF NOT EXISTS marketplace (
    id   INTEGER PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL
);

-- Карточка товара на площадке: у одного товара на разных маркетплейсах
-- разные внешние идентификаторы (SKU/артикул). Карточек у товара на одной
-- площадке может быть несколько (FBO/FBS, размеры, штрихкоды), поэтому
-- уникален только внешний артикул в пределах площадки.
CREATE TABLE IF NOT EXISTS marketplace_listing (
    id             INTEGER PRIMARY KEY,
    product_id     INTEGER NOT NULL REFERENCES product(id),
    marketplace_id INTEGER NOT NULL REFERENCES marketplace(id),
    external_sku   TEXT NOT NULL,
    UNIQUE (marketplace_id, external_sku)
);

-- Поступление товара. Одна строка = одна партия (лот) FIFO со своей ценой закупки.
CREATE TABLE IF NOT EXISTS receipt (
    id            INTEGER PRIMARY KEY,
    product_id    INTEGER NOT NULL REFERENCES product(id),
    date          TEXT    NOT NULL,
    qty           INTEGER NOT NULL CHECK (qty > 0),
    unit_cost_kop INTEGER NOT NULL CHECK (unit_cost_kop >= 0)
);

-- Продажа на площадке.
-- (source, external_id) — ключ идемпотентности импорта: повторная загрузка
-- той же операции маркетплейса не создаёт дубль.
CREATE TABLE IF NOT EXISTS sale (
    id             INTEGER PRIMARY KEY,
    product_id     INTEGER NOT NULL REFERENCES product(id),
    marketplace_id INTEGER NOT NULL REFERENCES marketplace(id),
    date           TEXT    NOT NULL,
    qty            INTEGER NOT NULL CHECK (qty > 0),
    unit_price_kop INTEGER NOT NULL CHECK (unit_price_kop >= 0),
    source         TEXT    NOT NULL DEFAULT 'manual',
    external_id    TEXT,
    UNIQUE (source, external_id)
);

-- Возврат по продаже. Таблица входит в структуру данных (возвраты названы
-- в исходных условиях), прототип возвраты не обрабатывает — см. README.
CREATE TABLE IF NOT EXISTS sale_return (
    id          INTEGER PRIMARY KEY,
    sale_id     INTEGER NOT NULL REFERENCES sale(id),
    date        TEXT    NOT NULL,
    qty         INTEGER NOT NULL CHECK (qty > 0),
    source      TEXT    NOT NULL DEFAULT 'manual',
    external_id TEXT,
    UNIQUE (source, external_id)
);

-- Финансовая операция (расход), отнесённая к продаже.
-- Типы ограничены тремя значениями из задания; добавление типа = миграция.
CREATE TABLE IF NOT EXISTS financial_operation (
    id             INTEGER PRIMARY KEY,
    sale_id        INTEGER          REFERENCES sale(id),
    product_id     INTEGER NOT NULL REFERENCES product(id),
    marketplace_id INTEGER NOT NULL REFERENCES marketplace(id),
    date           TEXT    NOT NULL,
    type           TEXT    NOT NULL CHECK (type IN ('commission', 'logistics', 'ads')),
    amount_kop     INTEGER NOT NULL CHECK (amount_kop >= 0),
    source         TEXT    NOT NULL DEFAULT 'manual',
    external_id    TEXT,
    UNIQUE (source, external_id)
);

-- Списание партий в себестоимость продаж (FIFO). ПРОИЗВОДНАЯ таблица:
-- полностью пересчитывается при каждой записи поступления/продажи.
CREATE TABLE IF NOT EXISTS cogs_allocation (
    sale_id       INTEGER NOT NULL REFERENCES sale(id),
    receipt_id    INTEGER NOT NULL REFERENCES receipt(id),
    qty           INTEGER NOT NULL CHECK (qty > 0),
    unit_cost_kop INTEGER NOT NULL,
    PRIMARY KEY (sale_id, receipt_id)
);

CREATE INDEX IF NOT EXISTS idx_sale_date              ON sale (date);
CREATE INDEX IF NOT EXISTS idx_receipt_product_date   ON receipt (product_id, date);
CREATE INDEX IF NOT EXISTS idx_finop_sale             ON financial_operation (sale_id);
