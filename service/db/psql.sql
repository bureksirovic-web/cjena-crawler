-- Users table to store API users
CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    name VARCHAR(255) NOT NULL,
    api_key VARCHAR(64) UNIQUE NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_users_api_key ON users (api_key);

-- Add new columns to existing users table if they don't exist (issue #68:
-- optional contact details at registration; owner decision 2026-12-07,
-- #68 comment 7471803187). NULL = not provided; retention is forever
-- (issue #21 comment 7471803458). Bounds match service/routers/users.py
-- (MAX_EMAIL_LEN=320 per RFC 5321, MAX_PHONE_LEN=32). Rollback:
-- ALTER TABLE users DROP COLUMN email, DROP COLUMN phone;
ALTER TABLE users
ADD COLUMN IF NOT EXISTS email VARCHAR(320),
ADD COLUMN IF NOT EXISTS phone VARCHAR(32);

-- Issue #634 (cjena-hr#608 consent half): GDPR Art. 7 consent at
-- registration. Both columns are NULLABLE with NO default: NULL means
-- "consent not recorded" — existing rows and registrations without an
-- explicit true stay NULL, never backfilled to false or true (a consent
-- that was never given must not be fabricated; GDPR Art. 7 requires
-- provable consent, so only an explicit true is stored, with the
-- server-side consent_at timestamp). Additive and idempotent. Rollback:
-- ALTER TABLE users DROP COLUMN consent, DROP COLUMN consent_at;
ALTER TABLE users
ADD COLUMN IF NOT EXISTS consent BOOLEAN,
ADD COLUMN IF NOT EXISTS consent_at TIMESTAMPTZ;

-- Chains table to store retailer chains
CREATE TABLE IF NOT EXISTS chains (
    id SERIAL PRIMARY KEY,
    code VARCHAR(50) UNIQUE NOT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- Retail segment of a chain, needed by the NN 101/2026 daily price-list
-- obligation so grocery search/compare can exclude non-grocery chains by
-- default (issue #511; field-name contract on #491, comments 7494686520
-- and 7494806867: VARCHAR(20), NULL behaves as grocery, allowed values
-- pinned by service/chain_categories.py CATEGORIES). Additive and
-- idempotent; no backfill required. Rollback:
-- ALTER TABLE chains DROP COLUMN category;
ALTER TABLE chains
ADD COLUMN IF NOT EXISTS category VARCHAR(20);

-- Chain stats table to store statistics of loaded data per chain
CREATE TABLE IF NOT EXISTS chain_stats (
    id SERIAL PRIMARY KEY,
    chain_id INTEGER NOT NULL REFERENCES chains (id),
    price_date DATE NOT NULL,
    price_count INTEGER NOT NULL,
    store_count INTEGER NOT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (chain_id, price_date)
);

-- Stores table to store retailer locations
CREATE TABLE IF NOT EXISTS stores (
    id SERIAL PRIMARY KEY,
    chain_id INTEGER NOT NULL REFERENCES chains (id),
    code VARCHAR(100) NOT NULL,
    type VARCHAR(100),
    address VARCHAR(255),
    city VARCHAR(100),
    zipcode VARCHAR(20),
    lat DOUBLE PRECISION,
    lon DOUBLE PRECISION,
    phone VARCHAR(50),
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (chain_id, code)
);

-- Add new columns to existing stores table if they don't exist
ALTER TABLE stores
ADD COLUMN IF NOT EXISTS lat DOUBLE PRECISION,
ADD COLUMN IF NOT EXISTS lon DOUBLE PRECISION,
ADD COLUMN IF NOT EXISTS phone VARCHAR(50);

-- Requires "cube" and "earthdistance" extensions for geospatial queries
CREATE EXTENSION IF NOT EXISTS cube;
CREATE EXTENSION IF NOT EXISTS earthdistance;

-- Required extensions for fuzzy text search
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS unaccent;

-- Create immutable wrapper for unaccent function (needed for indexes)
CREATE OR REPLACE FUNCTION immutable_unaccent(text)
RETURNS text
LANGUAGE sql
IMMUTABLE PARALLEL SAFE STRICT
AS $function$
    SELECT unaccent('unaccent', $1)
$function$;
ALTER TABLE stores
ADD COLUMN IF NOT EXISTS earth_point earth GENERATED ALWAYS AS (ll_to_earth (lat, lon)) STORED;
CREATE INDEX IF NOT EXISTS idx_stores_earth_point ON stores USING GIST (earth_point);

-- Products table to store global product information
CREATE TABLE IF NOT EXISTS products (
    id SERIAL PRIMARY KEY,
    ean VARCHAR(50) UNIQUE NOT NULL,
    brand VARCHAR(255),
    name VARCHAR(255),
    quantity DECIMAL(10, 3),
    unit VARCHAR(10) CHECK (unit IN ('L', 'kg', 'm', 'kom')),
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_products_ean ON products (ean);

-- Chain products table to store retailer-specific product information
CREATE TABLE IF NOT EXISTS chain_products (
    id SERIAL PRIMARY KEY,
    chain_id INTEGER NOT NULL REFERENCES chains (id),
    product_id INTEGER REFERENCES products (id),
    code VARCHAR(100) NOT NULL,
    brand VARCHAR(255),
    name VARCHAR(255) NOT NULL,
    category VARCHAR(255),
    unit VARCHAR(50),
    quantity VARCHAR(50),
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (chain_id, code)
);

CREATE INDEX IF NOT EXISTS idx_chain_products_product_id ON chain_products (product_id);

-- Trigram index for fuzzy search on product names (with diacritics stripped).
-- cjena-hr#785 (S2): the expression CASEs out the placeholder brands
-- ("no brand"/"nema brend") so placeholder brand text cannot pull spurious
-- candidates into trigram/LIKE matches (e.g. "mrkva no brand" scored 0.2222
-- vs the accent-free query "brahno" at the 0.15 pool threshold; the
-- name-only fold scores 0). MUST stay byte-equivalent to MATCH_EXPR_SQL in
-- service/db/psql.py (modulo the table alias, which PostgreSQL strips when
-- matching index expressions) and to the expr used by
-- service/routers/v2.py::_search_matched_product_ids — a mismatched
-- expression means the planner cannot use this index and every search
-- degrades to a seq scan.
-- DEPLOY NOTE: on an existing database the index already exists under the
-- OLD definition and CREATE INDEX IF NOT EXISTS will NOT replace it. Apply
-- the reindex after deploying this schema (CONCURRENTLY, outside a
-- transaction, to avoid locking the table):
--   CREATE INDEX CONCURRENTLY idx_chain_products_name_trgm_new
--     ON chain_products USING gin (lower(immutable_unaccent(name || ' ' ||
--       CASE WHEN lower(immutable_unaccent(COALESCE(brand, '')))
--            IN ('no brand', 'nema brend') THEN ''
--            ELSE COALESCE(brand, '') END)) gin_trgm_ops);
--   DROP INDEX idx_chain_products_name_trgm;
--   ALTER INDEX idx_chain_products_name_trgm_new
--     RENAME TO idx_chain_products_name_trgm;
CREATE INDEX IF NOT EXISTS idx_chain_products_name_trgm
  ON chain_products USING gin (lower(immutable_unaccent(name || ' ' ||
    CASE WHEN lower(immutable_unaccent(COALESCE(brand, '')))
         IN ('no brand', 'nema brend') THEN ''
         ELSE COALESCE(brand, '') END)) gin_trgm_ops);

-- Prices table to store product prices
CREATE TABLE IF NOT EXISTS prices (
    id BIGSERIAL PRIMARY KEY,
    chain_product_id INTEGER NOT NULL REFERENCES chain_products (id),
    store_id INTEGER NOT NULL REFERENCES stores (id),
    price_date DATE NOT NULL,
    regular_price DECIMAL(10, 2) NOT NULL,
    special_price DECIMAL(10, 2),
    unit_price DECIMAL(10, 2),
    -- current_price DECIMAL(10, 2) NOT NULL,
    best_price_30 DECIMAL(10, 2),
    anchor_price DECIMAL(10, 2),
    available BOOLEAN,
    special_sale_type VARCHAR(255),
    anchor_price_date DATE,
    -- Per-price provenance (crawler #110 / cjena-hr#660): where the price
    -- came from. NULL when the chain publishes no provenance, and for prices
    -- imported before crawler #110.
    source_file TEXT,
    source_row TEXT,
    published_date DATE,
    source_url TEXT,
    UNIQUE (chain_product_id, store_id, price_date)
);

-- Mark regular_price as required if the table already exists
ALTER TABLE prices ALTER COLUMN regular_price SET NOT NULL;

-- Add new columns to existing prices table if they don't exist. NULL when
-- the chain doesn't publish the value, and for prices imported before.
-- The provenance columns (source_file, source_row, published_date,
-- source_url) arrive with crawler #110 / cjena-hr#660 part 1.
ALTER TABLE prices
ADD COLUMN IF NOT EXISTS available BOOLEAN,
ADD COLUMN IF NOT EXISTS special_sale_type VARCHAR(255),
ADD COLUMN IF NOT EXISTS anchor_price_date DATE,
ADD COLUMN IF NOT EXISTS source_file TEXT,
ADD COLUMN IF NOT EXISTS source_row TEXT,
ADD COLUMN IF NOT EXISTS published_date DATE,
ADD COLUMN IF NOT EXISTS source_url TEXT;

-- To speed up compute_chain_prices() and compute_chain_stats()
CREATE INDEX IF NOT EXISTS idx_prices_price_date_chain_product
ON prices (price_date, chain_product_id);

-- Prices table to store min/max/avg prices per chain
CREATE TABLE IF NOT EXISTS chain_prices (
    id SERIAL PRIMARY KEY,
    chain_product_id INTEGER NOT NULL REFERENCES chain_products (id),
    price_date DATE NOT NULL,
    min_price DECIMAL(10, 2) NOT NULL,
    max_price DECIMAL(10, 2) NOT NULL,
    avg_price DECIMAL(10, 2) NOT NULL,
    UNIQUE (chain_product_id, price_date)
);
