-- cjena-crawler #34: the OLD query (availability filtered BEFORE DISTINCT ON)
-- vs the NEW query (latest row picked first, then the outer availability
-- filter) against the issue's scenario, injected as read-only synthetic rows.
-- Scenario: (cp 1, store 10) 12-05 available @2.99, 12-06 unavailable @3.49.
-- OLD must wrongly revive 2.99; NEW must return nothing for store 10.
WITH synth AS (
    SELECT * FROM (VALUES
        (1, 10, DATE '2026-12-05', TRUE,  2.99::numeric),
        (1, 10, DATE '2026-12-06', FALSE, 3.49::numeric),
        (1, 20, DATE '2026-12-06', TRUE,  2.50::numeric)
    ) AS v(chain_product_id, store_id, price_date, available, regular_price)
),
old_query AS (
    SELECT DISTINCT ON (p.chain_product_id, p.store_id)
           p.chain_product_id, p.store_id, p.price_date, p.regular_price AS eff_price
    FROM synth p
    WHERE p.chain_product_id = ANY(ARRAY[1]::int[])
      AND p.price_date <= DATE '2026-12-07'
      AND (NULL::int[] IS NULL OR p.store_id = ANY(NULL::int[]))
      AND (false::bool OR p.available IS DISTINCT FROM FALSE)
    ORDER BY p.chain_product_id, p.store_id, p.price_date DESC
),
new_query AS (
    SELECT latest.chain_product_id, latest.store_id, latest.price_date, latest.eff_price
    FROM (
        SELECT DISTINCT ON (p.chain_product_id, p.store_id)
               p.chain_product_id, p.store_id, p.price_date, p.available,
               p.regular_price AS eff_price
        FROM synth p
        WHERE p.chain_product_id = ANY(ARRAY[1]::int[])
          AND p.price_date <= DATE '2026-12-07'
          AND (NULL::int[] IS NULL OR p.store_id = ANY(NULL::int[]))
        ORDER BY p.chain_product_id, p.store_id, p.price_date DESC
    ) latest
    WHERE (false::bool OR latest.available IS DISTINCT FROM FALSE)
)
SELECT 'OLD' AS variant, store_id, price_date, eff_price FROM old_query
UNION ALL
SELECT 'NEW' AS variant, store_id, price_date, eff_price FROM new_query
ORDER BY variant, store_id;
