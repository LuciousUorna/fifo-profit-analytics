-- Отчёт «показатели по товарам и маркетплейсам» за период.
-- Выполняется дашбордом (app.py -> db.report_rows); параметры :date_from, :date_to.
-- Расходы и себестоимость агрегируются ДО соединения с продажами,
-- иначе соединение двух «многих» размножило бы строки и суммы.
WITH period_sale AS (
    SELECT id, product_id, marketplace_id, qty, unit_price_kop
    FROM sale
    WHERE date BETWEEN :date_from AND :date_to
),
sale_cogs AS (
    SELECT ca.sale_id, SUM(ca.qty * ca.unit_cost_kop) AS cogs_kop
    FROM cogs_allocation ca
    JOIN period_sale ps ON ps.id = ca.sale_id
    GROUP BY ca.sale_id
),
sale_expense AS (
    SELECT fo.sale_id,
           SUM(CASE WHEN fo.type = 'commission' THEN fo.amount_kop ELSE 0 END) AS commission_kop,
           SUM(CASE WHEN fo.type = 'logistics'  THEN fo.amount_kop ELSE 0 END) AS logistics_kop,
           SUM(CASE WHEN fo.type = 'ads'        THEN fo.amount_kop ELSE 0 END) AS ads_kop
    FROM financial_operation fo
    JOIN period_sale ps ON ps.id = fo.sale_id
    GROUP BY fo.sale_id
)
SELECT p.id                                        AS product_id,
       p.name                                      AS product_name,
       m.id                                        AS marketplace_id,
       m.name                                      AS marketplace_name,
       SUM(ps.qty)                                 AS qty,
       SUM(ps.qty * ps.unit_price_kop)             AS revenue_kop,
       COALESCE(SUM(sc.cogs_kop), 0)               AS cogs_kop,
       COALESCE(SUM(se.commission_kop), 0)         AS commission_kop,
       COALESCE(SUM(se.logistics_kop), 0)          AS logistics_kop,
       COALESCE(SUM(se.ads_kop), 0)                AS ads_kop,
       COALESCE(SUM(se.commission_kop + se.logistics_kop + se.ads_kop), 0) AS expenses_kop,
       SUM(ps.qty * ps.unit_price_kop)
         - COALESCE(SUM(sc.cogs_kop), 0)
         - COALESCE(SUM(se.commission_kop + se.logistics_kop + se.ads_kop), 0) AS profit_kop
FROM period_sale ps
JOIN product p            ON p.id = ps.product_id
JOIN marketplace m        ON m.id = ps.marketplace_id
LEFT JOIN sale_cogs sc    ON sc.sale_id = ps.id
LEFT JOIN sale_expense se ON se.sale_id = ps.id
GROUP BY p.id, p.name, m.id, m.name
ORDER BY profit_kop DESC;
