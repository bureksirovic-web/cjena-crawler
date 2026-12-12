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
-- RC5-T7 (issue #291): the SET search_path clause is load-bearing. Every
-- successful CREATE OR REPLACE FUNCTION resets proconfig, so without it the
-- very next statements (idx_chain_products_name_trgm / _category_trgm below)
-- fail on PG 17+/18 with "function unaccent(unknown, text) does not exist"
-- even when those indexes already exist (parse analysis runs before the
-- IF NOT EXISTS existence check). Pinning here makes the whole file
-- re-runnable and lets create_tables() complete on the DDL-capable happy
-- path; see service/db/schema_ready.py for the mechanism.
CREATE OR REPLACE FUNCTION immutable_unaccent(text)
RETURNS text
LANGUAGE sql
IMMUTABLE PARALLEL SAFE STRICT
SET search_path = public, pg_catalog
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

-- Category-only matches use the same folded trigram lookup as name matches.
CREATE INDEX IF NOT EXISTS idx_chain_products_category_trgm
  ON chain_products USING gin (lower(immutable_unaccent(COALESCE(category, ''))) gin_trgm_ops);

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

-- ---------------------------------------------------------------------------
-- product_info — EU 1169/2011 label facts per EAN (issue #178).
--
-- WHAT
--     One canonical record per EAN, merging Open Food Facts (ODbL; images
--     CC-BY-SA) and chain product-page FACTUAL fields (nutrition table,
--     ingredients, allergens, net quantity, storage, origin, producer, brand).
--     Facts only — chain photos are NEVER re-hosted and marketing descriptions
--     / ratings are never copied (owner ruling 2026-12-08, issue #178).
--
--     Matching is by EXACT valid EAN (GS1 check digit) only — never by product
--     name (owner ruling). The check-digit validation lives in the merge module
--     (service/product_info.py); this table stores the EAN key the merge
--     produced, in the same normalized (leading-zero-stripped) form as
--     public.products.ean, so the /v2/products/{ean}/ endpoint joins on it.
--
--     Every column except the ean PK is NULLABLE: a field the sources do not
--     carry stays NULL and the UI renders only the fields that are present.
--     nutrition and sources are JSONB; allergens is text[].
--
--     sources: per-field provenance so the UI can show "the source and date of
--     each field" (issue #178 acceptance) —
--       { "<field>": { "source": "off" | "<chain code>",
--                      "retrieved": "YYYY-MM-DD" } }
--
--     image_url / image_license: Open Food Facts images ONLY (CC-BY-SA with
--     attribution). Where OFF has no image, image_url is NULL: the UI shows no
--     image and links "Pogledaj u trgovini" to the chain's page (owner ruling).
--
-- IDEMPOTENCY
--     CREATE TABLE IF NOT EXISTS: re-running is a no-op; no data is rewritten.
--
-- UNACCENT / PG-17+ NOTE
--     This migration adds NO function and NO index — in particular nothing that
--     depends on unaccent. The PG-17+/18 fresh-DB quirk documented in
--     service/db/schema_ready.py (the untyped 'unaccent' literal in
--     idx_chain_products_name_trgm) therefore does NOT apply here: product_info
--     applies cleanly on PostgreSQL 16, 17 and 18. It lives in psql.sql only so
--     a fresh bootstrap creates it; it never touches immutable_unaccent or the
--     trigram index.
--
-- WHO APPLIES IT
--     The OPERATOR applies it (hard rule: this lane never touches prod). It is
--     part of service/db/psql.sql, so applying the schema (ops/apply_schema.sh,
--     or create_tables() as the schema owner) creates it. schema_ready.
--     REQUIRED_TABLES lists product_info, so a database WITHOUT this table is
--     reported not-current (fail loud) instead of being silently accepted.
--
-- ROLLBACK (additive; dropping is safe once nothing reads product_info):
--     DROP TABLE IF EXISTS public.product_info;
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS product_info (
    ean           TEXT PRIMARY KEY,
    brand         TEXT,
    net_qty       TEXT,
    ingredients   TEXT,
    allergens     TEXT[],
    nutrition     JSONB,
    storage       TEXT,
    origin        TEXT,
    producer      TEXT,
    image_url     TEXT,
    image_license TEXT,
    sources       JSONB,
    updated_at    TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    -- Shape guard: a real GTIN (8-14 digits), in the normalized form the merge
    -- module stores. The GS1 check digit itself is validated in the merge
    -- module (service/product_info.py), not here.
    CONSTRAINT product_info_ean_shape CHECK (ean ~ '^[0-9]{8,14}$')
);

COMMENT ON COLUMN product_info.ean IS 'Exact valid EAN (GS1 check digit) this record is keyed by (issue #178). Matching is by EAN only, never by name. Normalized (leading-zero-stripped) form, same as public.products.ean.';
COMMENT ON COLUMN product_info.nutrition IS 'Nutrition table per 100 g/ml as JSONB (EU 1169/2011 label data); values exactly as on the label.';
COMMENT ON COLUMN product_info.allergens IS 'Allergen list (EU 1169/2011 Annex II); the UI renders these bold.';
COMMENT ON COLUMN product_info.image_url IS 'Open Food Facts image URL (CC-BY-SA). NULL = OFF has no image; the UI shows no image and links "Pogledaj u trgovini" to the chain page. Chain photos are NEVER re-hosted.';
COMMENT ON COLUMN product_info.image_license IS 'License of image_url, e.g. ''CC-BY-SA 4.0'' (Open Food Facts); required for attribution.';
COMMENT ON COLUMN product_info.sources IS 'Per-field provenance: { field: { source, retrieved } }; source is ''off'' or a chain code (issue #178).';

-- ---------------------------------------------------------------------------
-- product_photo — stored product photos, one row per (EAN, source)
-- (issue #388, epic #306 item 2).
--
-- WHAT
--     The photo store (crawler/store/photo_store.py) downloads product
--     images per EAN — Open Food Facts (CC-BY-SA) preferred over chain
--     page photos — and records each stored photo here. The files live
--     under PHOTO_ROOT/<source>/<ean>.<ext> with WebP thumbnails under
--     PHOTO_ROOT/thumb/<ean>.webp; /v2/products/{ean}/photo streams them.
--     licence carries the attribution that must be displayed with the
--     image. Lanes never apply prod DDL: the same statement ships as
--     service/db/migrations/2026-12-11_product_photo.sql for the normal
--     release; a test keeps the three copies (psql.sql, migration,
--     crawler.store.photo_store.PRODUCT_PHOTO_DDL) in sync.
--
-- IDEMPOTENCY
--     CREATE TABLE IF NOT EXISTS: re-running is a no-op.
--
-- WHO APPLIES IT
--     The OPERATOR applies it (hard rule: this lane never touches prod).
--     schema_ready.REQUIRED_TABLES lists product_photo, so a database
--     WITHOUT this table is reported not-current (fail loud) instead of
--     being silently accepted.
--
-- ROLLBACK (additive; dropping is safe once nothing reads product_photo):
--     DROP TABLE IF EXISTS public.product_photo;
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS product_photo (
    ean        TEXT NOT NULL,
    source     TEXT NOT NULL,
    source_url TEXT,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    sha256     TEXT NOT NULL,
    width      INTEGER,
    height     INTEGER,
    licence    TEXT,
    CONSTRAINT product_photo_pk PRIMARY KEY (ean, source),
    CONSTRAINT product_photo_ean_shape CHECK (ean ~ '^[0-9]{8,14}$')
);

COMMENT ON TABLE product_photo IS 'Stored product photos, one row per (ean, source) (issue #388, epic #306). Files live under PHOTO_ROOT/<source>/<ean>.<ext> + PHOTO_ROOT/thumb/<ean>.webp; licence carries the attribution that must be displayed with the image.';
COMMENT ON COLUMN product_photo.ean IS 'Exact valid EAN (GS1 check digit), normalized (leading-zero-stripped) form, same as public.products.ean and product_info.ean.';
COMMENT ON COLUMN product_photo.source IS 'Photo source: ''off'' (Open Food Facts) or a chain code. Display priority: off > chain (issue #388 item 4).';
COMMENT ON COLUMN product_photo.source_url IS 'URL the photo was fetched from (provenance).';
COMMENT ON COLUMN product_photo.sha256 IS 'SHA-256 of the stored original bytes; identical sha256 means the file was not rewritten (issue #388 item 3).';
COMMENT ON COLUMN product_photo.licence IS 'License/attribution string that must travel with the image (CC-BY-SA for OFF; proprietary/display-only for chain photos).';

-- Existing large installations can create this index CONCURRENTLY.
CREATE INDEX IF NOT EXISTS idx_chain_prices_price_date ON chain_prices (price_date);
