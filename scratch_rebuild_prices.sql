-- Scratch-only rebuild of public.prices from cjena.current_store_prices.
-- The nightly pg_dump deliberately excludes public.prices (~7GB, rebuilt from
-- crawl ZIPs by the importer). For the #314 AFTER measurement we need search to
-- have prices to read, so we reconstruct the table from the current snapshot
-- table, which holds the latest price per (chain_product_id, store_id).
-- This file runs ONLY against a scratch DB (never 'cjena').
BEGIN;

CREATE TABLE IF NOT EXISTS public.prices (
    id BIGSERIAL PRIMARY KEY,
    chain_product_id INTEGER NOT NULL REFERENCES chain_products (id),
    store_id INTEGER NOT NULL REFERENCES stores (id),
    price_date DATE NOT NULL,
    regular_price DECIMAL(10, 2) NOT NULL,
    special_price DECIMAL(10, 2),
    unit_price DECIMAL(10, 2),
    best_price_30 DECIMAL(10, 2),
    anchor_price DECIMAL(10, 2),
    available BOOLEAN,
    special_sale_type VARCHAR(255),
    anchor_price_date DATE,
    source_file TEXT,
    source_row TEXT,
    published_date DATE,
    source_url TEXT,
    UNIQUE (chain_product_id, store_id, price_date)
);

-- One row per (chain_product_id, store_id): the latest snapshot row.
-- current_store_prices is already the current-state table, so we take the
-- newest price_date per pair defensively (DISTINCT ON) to satisfy the UNIQUE
-- constraint by construction.
INSERT INTO public.prices (
    chain_product_id, store_id, price_date,
    regular_price, special_price, unit_price,
    best_price_30, anchor_price, available,
    special_sale_type, anchor_price_date
)
SELECT DISTINCT ON (chain_product_id, store_id)
    chain_product_id, store_id, price_date,
    regular_price, special_price, unit_price,
    best_price_30, anchor_price, available,
    special_sale_type, anchor_price_date
FROM cjena.current_store_prices
WHERE regular_price IS NOT NULL
ORDER BY chain_product_id, store_id, price_date DESC;

COMMIT;