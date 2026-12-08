-- cjena_schema.sql — the cjena.hr additions schema (public-schema base is
-- service/db/psql.sql, which MUST be loaded first: the cjena objects below
-- reference public.chains / public.stores / public.products /
-- public.chain_products and the public.unaccent / pg_trgm extensions).
--
-- Verbatim DDL of the cjena schema as it exists on the rig (pg_dump of the
-- cjena schema, 2026-12), with three CI-safe changes:
--   * the schema is dropped and recreated (DROP ... CASCADE) so the file is
--     idempotent and always yields a clean, consistent cjena schema — this is
--     a TEST/CI fixture loader, not a migration for the live cjena DB;
--   * OWNER TO / COMMENT ON / GRANT / ALTER DEFAULT PRIVILEGES lines are
--     omitted: the loader runs as the postgres superuser and the role grants
--     (cjena_ro / cjena_rw / cjena_reg) are applied in .github/workflows/ci.yml
--     AFTER the roles are created, so this file loads cleanly even before the
--     roles exist;
--   * check_function_bodies is off while loading, matching pg_dump.
--
-- Loaded by CI provisioning into cjena_api_test and cjena (the live stand-in).
-- Fail-closed: any unexpected error fails the CI job.


SET check_function_bodies = off;

DROP SCHEMA IF EXISTS cjena CASCADE;
CREATE SCHEMA cjena;

-- f_unaccent must exist before cjena.towns: the generated column
-- name_norm calls it at CREATE TABLE time.

CREATE FUNCTION cjena.f_unaccent(p_text text) RETURNS text
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
    SET search_path TO 'pg_catalog', 'public'
    AS $$
    SELECT public.unaccent('public.unaccent', p_text)
$$;

CREATE TABLE cjena.chain_daily (
    chain_id integer NOT NULL,
    product_id integer NOT NULL,
    day date NOT NULL,
    min_price numeric(10,2) NOT NULL,
    max_price numeric(10,2) NOT NULL,
    avg_price numeric(10,2) NOT NULL,
    n_stores integer NOT NULL,
    n_prices integer NOT NULL
);

CREATE TABLE cjena.chain_weekly (
    chain_id integer NOT NULL,
    product_id integer NOT NULL,
    week_start date NOT NULL,
    min_price numeric(10,2) NOT NULL,
    max_price numeric(10,2) NOT NULL,
    avg_price numeric(10,2) NOT NULL,
    n_stores integer NOT NULL,
    n_days integer NOT NULL
);

-- Issue #168 (cjena-hr): per-chain newest price date, maintained by
-- service.db.import (GREATEST upsert) and scripts/backfill_freshness.py,
-- read by GET /v2/freshness/ instead of the 4.9 s grouped scan of
-- public.prices. Migration for the live DB:
-- service/db/migrations/2026-12-08_chain_latest_price.sql.
CREATE TABLE cjena.chain_latest_price (
    chain_id integer NOT NULL,
    latest_price date NOT NULL
);

CREATE TABLE cjena.fold_runs (
    chain_id integer NOT NULL,
    price_date date NOT NULL,
    folded_at timestamp with time zone DEFAULT now() NOT NULL,
    verdict text NOT NULL,
    gate_reason text,
    prices_in integer DEFAULT 0 NOT NULL,
    spans_opened integer DEFAULT 0 NOT NULL,
    spans_closed integer DEFAULT 0 NOT NULL,
    spans_unchanged integer DEFAULT 0 NOT NULL,
    open_before integer DEFAULT 0 NOT NULL,
    close_ratio real,
    duration_ms integer,
    n_stores integer,
    failure_code text,
    spans_changed integer DEFAULT 0 NOT NULL,
    spans_product_absent integer DEFAULT 0 NOT NULL,
    spans_store_absent integer DEFAULT 0 NOT NULL,
    guard_armed boolean,
    CONSTRAINT fold_runs_verdict CHECK ((verdict = ANY (ARRAY['folded'::text, 'blocked'::text, 'no_data'::text, 'aborted_close_ratio'::text])))
);

CREATE TABLE cjena.ingest_runs (
    id bigint NOT NULL,
    chain_id integer NOT NULL,
    price_date date NOT NULL,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    stores_count integer,
    products_count integer,
    prices_count integer,
    status text DEFAULT 'running'::text NOT NULL,
    note text,
    source_fingerprint text,
    failure_code text,
    recording_error text,
    CONSTRAINT ingest_runs_status_check CHECK ((status = ANY (ARRAY['running'::text, 'ok'::text, 'partial'::text, 'failed'::text, 'skipped'::text]))),
    CONSTRAINT ingest_runs_time_check CHECK (((finished_at IS NULL) OR (finished_at >= started_at)))
);

CREATE TABLE cjena.price_spans (
    chain_product_id integer NOT NULL,
    store_id integer NOT NULL,
    chain_id integer NOT NULL,
    valid_from date NOT NULL,
    valid_to date,
    regular_price numeric(10,2) NOT NULL,
    special_price numeric(10,2),
    unit_price numeric(10,2),
    best_price_30 numeric(10,2),
    anchor_price numeric(10,2),
    available boolean,
    special_sale_type character varying(255),
    anchor_price_date date,
    CONSTRAINT price_spans_interval CHECK (((valid_to IS NULL) OR (valid_to > valid_from)))
);

CREATE TABLE cjena.store_town (
    store_key text NOT NULL,
    chain_code text NOT NULL,
    store_code text NOT NULL,
    city text,
    zipcode text,
    town_slug text,
    town_name text,
    method text NOT NULL,
    method_detail text,
    confidence numeric(4,3) NOT NULL,
    flags text,
    distance_km numeric(8,3),
    address text,
    lat double precision,
    lon double precision,
    upstream_id text,
    duplicate_harvest boolean DEFAULT false NOT NULL,
    checked_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT store_town_confidence_check CHECK (((confidence >= (0)::numeric) AND (confidence <= (1)::numeric))),
    CONSTRAINT store_town_method_check CHECK ((method = ANY (ARRAY['zipcode'::text, 'city'::text, 'geocode'::text, 'manual'::text, 'manual-pending'::text])))
);

CREATE TABLE cjena.towns (
    id integer NOT NULL,
    slug text NOT NULL,
    name text NOT NULL,
    name_norm text GENERATED ALWAYS AS (cjena.f_unaccent(lower(name))) STORED,
    municipality text,
    county text,
    postal_codes text[] DEFAULT '{}'::text[] NOT NULL,
    lat double precision,
    lon double precision,
    source text,
    loaded_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT towns_lat_check CHECK (((lat IS NULL) OR ((lat >= ('-90'::integer)::double precision) AND (lat <= (90)::double precision)))),
    CONSTRAINT towns_lon_check CHECK (((lon IS NULL) OR ((lon >= ('-180'::integer)::double precision) AND (lon <= (180)::double precision))))
);

ALTER TABLE cjena.ingest_runs ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME cjena.ingest_runs_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

ALTER TABLE cjena.towns ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME cjena.towns_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

ALTER TABLE ONLY cjena.chain_daily
    ADD CONSTRAINT chain_daily_pkey PRIMARY KEY (chain_id, product_id, day);

ALTER TABLE ONLY cjena.chain_weekly
    ADD CONSTRAINT chain_weekly_pkey PRIMARY KEY (chain_id, product_id, week_start);

ALTER TABLE ONLY cjena.chain_latest_price
    ADD CONSTRAINT chain_latest_price_pkey PRIMARY KEY (chain_id);

ALTER TABLE ONLY cjena.fold_runs
    ADD CONSTRAINT fold_runs_pkey PRIMARY KEY (chain_id, price_date);

ALTER TABLE ONLY cjena.ingest_runs
    ADD CONSTRAINT ingest_runs_pkey PRIMARY KEY (id);

ALTER TABLE ONLY cjena.price_spans
    ADD CONSTRAINT price_spans_pkey PRIMARY KEY (chain_product_id, store_id, valid_from);

ALTER TABLE ONLY cjena.store_town
    ADD CONSTRAINT store_town_pkey PRIMARY KEY (store_key);

ALTER TABLE ONLY cjena.towns
    ADD CONSTRAINT towns_pkey PRIMARY KEY (id);

ALTER TABLE ONLY cjena.towns
    ADD CONSTRAINT towns_slug_key UNIQUE (slug);

ALTER TABLE ONLY cjena.chain_daily
    ADD CONSTRAINT chain_daily_chain_id_fkey FOREIGN KEY (chain_id) REFERENCES public.chains(id);

ALTER TABLE ONLY cjena.chain_daily
    ADD CONSTRAINT chain_daily_product_id_fkey FOREIGN KEY (product_id) REFERENCES public.products(id);

ALTER TABLE ONLY cjena.chain_weekly
    ADD CONSTRAINT chain_weekly_chain_id_fkey FOREIGN KEY (chain_id) REFERENCES public.chains(id);

ALTER TABLE ONLY cjena.chain_weekly
    ADD CONSTRAINT chain_weekly_product_id_fkey FOREIGN KEY (product_id) REFERENCES public.products(id);

ALTER TABLE ONLY cjena.chain_latest_price
    ADD CONSTRAINT chain_latest_price_chain_id_fkey FOREIGN KEY (chain_id) REFERENCES public.chains(id);

ALTER TABLE ONLY cjena.fold_runs
    ADD CONSTRAINT fold_runs_chain_id_fkey FOREIGN KEY (chain_id) REFERENCES public.chains(id);

ALTER TABLE ONLY cjena.ingest_runs
    ADD CONSTRAINT ingest_runs_chain_id_fkey FOREIGN KEY (chain_id) REFERENCES public.chains(id) ON DELETE CASCADE;

ALTER TABLE ONLY cjena.price_spans
    ADD CONSTRAINT price_spans_chain_id_fkey FOREIGN KEY (chain_id) REFERENCES public.chains(id);

ALTER TABLE ONLY cjena.price_spans
    ADD CONSTRAINT price_spans_chain_product_id_fkey FOREIGN KEY (chain_product_id) REFERENCES public.chain_products(id);

ALTER TABLE ONLY cjena.price_spans
    ADD CONSTRAINT price_spans_store_id_fkey FOREIGN KEY (store_id) REFERENCES public.stores(id);

CREATE INDEX chain_daily_day ON cjena.chain_daily USING btree (day);

CREATE INDEX chain_daily_product_day ON cjena.chain_daily USING btree (product_id, day);

CREATE INDEX chain_weekly_product_week ON cjena.chain_weekly USING btree (product_id, week_start);

CREATE INDEX idx_ingest_runs_chain_date ON cjena.ingest_runs USING btree (chain_id, price_date DESC);

CREATE INDEX idx_store_town_method ON cjena.store_town USING btree (method);

CREATE INDEX idx_store_town_town ON cjena.store_town USING btree (town_slug);

CREATE INDEX idx_towns_name_norm_trgm ON cjena.towns USING gin (name_norm public.gin_trgm_ops);

CREATE INDEX price_spans_closed_by_valid_to ON cjena.price_spans USING btree (valid_to) WHERE (valid_to IS NOT NULL);

CREATE INDEX price_spans_key_from_desc ON cjena.price_spans USING btree (chain_product_id, store_id, valid_from DESC);

CREATE UNIQUE INDEX price_spans_one_open_per_key ON cjena.price_spans USING btree (chain_product_id, store_id) WHERE (valid_to IS NULL);

CREATE INDEX price_spans_open_by_chain ON cjena.price_spans USING btree (chain_id, chain_product_id, store_id) WHERE (valid_to IS NULL);

CREATE INDEX price_spans_store ON cjena.price_spans USING btree (store_id, chain_product_id, valid_from);

-- v_store_town: derived store_id/town_id surface over cjena.store_town.

CREATE VIEW cjena.v_store_town AS
 SELECT s.id AS store_id,
    t.id AS town_id,
    st.method,
    st.confidence,
    st.checked_at
   FROM (((cjena.store_town st
     JOIN cjena.towns t ON ((t.slug = st.town_slug)))
     LEFT JOIN public.chains ch ON (((ch.code)::text = st.chain_code)))
     LEFT JOIN public.stores s ON (((s.chain_id = ch.id) AND ((s.code)::text = st.store_code))));

-- Helper / ETL functions. Bodies are not validated at creation
-- (check_function_bodies=off); they reference the tables and view above.

CREATE FUNCTION cjena.gtin_is_valid(p_code text) RETURNS boolean
    LANGUAGE plpgsql IMMUTABLE STRICT
    AS $_$
DECLARE
    s     text    := btrim(p_code);
    n     integer;
    i     integer;
    d     integer;
    w     integer;
    total integer := 0;
BEGIN
    IF s !~ '^[0-9]{8}$'
       AND s !~ '^[0-9]{12}$'
       AND s !~ '^[0-9]{13}$'
       AND s !~ '^[0-9]{14}$' THEN
        RETURN FALSE;
    END IF;
    n := length(s);
    FOR i IN 1 .. n - 1 LOOP
        d := substr(s, i, 1)::integer;
        -- weights alternate 3/1 reading from the digit left of the check digit
        w := CASE WHEN (n - i) % 2 = 1 THEN 3 ELSE 1 END;
        total := total + d * w;
    END LOOP;
    RETURN ((10 - total % 10) % 10) = substr(s, n, 1)::integer;
END
$_$;

CREATE FUNCTION cjena.week_start_of(p_day date) RETURNS date
    LANGUAGE sql IMMUTABLE
    AS $$ SELECT date_trunc('week', p_day)::date $$;

CREATE FUNCTION cjena.spans_to_days(p_from date, p_to date, p_chain_id integer DEFAULT NULL::integer, p_chain_product_ids integer[] DEFAULT NULL::integer[], p_store_ids integer[] DEFAULT NULL::integer[]) RETURNS TABLE(chain_id integer, chain_product_id integer, store_id integer, day date, regular_price numeric, special_price numeric, unit_price numeric, best_price_30 numeric, anchor_price numeric, available boolean, special_sale_type character varying, anchor_price_date date)
    LANGUAGE sql STABLE
    AS $$
    SELECT s.chain_id,
           s.chain_product_id,
           s.store_id,
           greatest(s.valid_from, p_from) + g.n                       AS day,
           s.regular_price,
           s.special_price,
           s.unit_price,
           s.best_price_30,
           s.anchor_price,
           s.available,
           s.special_sale_type,
           s.anchor_price_date
    FROM cjena.price_spans s
    CROSS JOIN LATERAL generate_series(
        0,
        least(
            COALESCE(s.valid_to, p_to + 1) - 1,   -- open span runs to the window end
            p_to
        ) - greatest(s.valid_from, p_from)
    ) AS g(n)
    WHERE s.valid_from <= p_to
      AND (s.valid_to IS NULL OR s.valid_to >= p_from)
      AND (p_chain_id          IS NULL OR s.chain_id         =  p_chain_id)
      AND (p_chain_product_ids IS NULL OR s.chain_product_id = ANY (p_chain_product_ids))
      AND (p_store_ids         IS NULL OR s.store_id         = ANY (p_store_ids))
$$;

CREATE FUNCTION cjena.chain_town_series(p_chain_id integer, p_product_id integer, p_store_ids integer[], p_from date, p_to date) RETURNS TABLE(day date, min_price numeric, max_price numeric, avg_price numeric, n_stores integer)
    LANGUAGE sql STABLE
    AS $$
    WITH days AS (
        SELECT t.day,
               t.store_id,
               LEAST(COALESCE(t.regular_price, t.special_price),
                     COALESCE(t.special_price, t.regular_price)) AS eff_price
        FROM cjena.spans_to_days(
                 p_from,
                 p_to,
                 p_chain_id,
                 (SELECT array_agg(cp.id)
                  FROM public.chain_products cp
                  WHERE cp.chain_id = p_chain_id
                    AND cp.product_id = p_product_id),
                 p_store_ids) t
        -- same availability rule as upstream compute_chain_prices(): an
        -- unavailable item's price cannot be paid, so it is not charted.
        WHERE t.available IS DISTINCT FROM FALSE
    )
    SELECT d.day,
           MIN(d.eff_price),
           MAX(d.eff_price),
           ROUND(AVG(d.eff_price), 2),
           COUNT(DISTINCT d.store_id)
    FROM days d
    GROUP BY d.day
    ORDER BY d.day
$$;

CREATE FUNCTION cjena.chain_town_series_by_town(p_chain_id integer, p_product_id integer, p_town_id integer, p_from date, p_to date) RETURNS TABLE(day date, min_price numeric, max_price numeric, avg_price numeric, n_stores integer)
    LANGUAGE sql STABLE
    AS $$
                SELECT cjena.chain_town_series(
                    p_chain_id, p_product_id,
                    (SELECT array_agg(st.store_id)
                     FROM cjena.v_store_town st
                     WHERE st.town_id = p_town_id),
                    p_from, p_to)
            $$;

CREATE FUNCTION cjena.compute_chain_daily(p_chain_id integer, p_day date) RETURNS integer
    LANGUAGE plpgsql
    AS $$
DECLARE
    n integer;
BEGIN
    INSERT INTO cjena.chain_daily
        (chain_id, product_id, day, min_price, max_price, avg_price, n_stores, n_prices)
    SELECT cp.chain_id,
           cp.product_id,
           p.price_date,
           MIN(LEAST(COALESCE(p.regular_price, p.special_price),
                     COALESCE(p.special_price, p.regular_price))),
           MAX(LEAST(COALESCE(p.regular_price, p.special_price),
                     COALESCE(p.special_price, p.regular_price))),
           ROUND(AVG(LEAST(COALESCE(p.regular_price, p.special_price),
                           COALESCE(p.special_price, p.regular_price))), 2),
           COUNT(DISTINCT p.store_id),
           COUNT(*)
    FROM public.prices p
    JOIN public.chain_products cp ON cp.id = p.chain_product_id
    WHERE p.price_date = p_day
      AND cp.chain_id = p_chain_id
      AND cp.product_id IS NOT NULL          -- cross-chain grain needs a global product
      AND p.available IS DISTINCT FROM FALSE
    GROUP BY cp.chain_id, cp.product_id, p.price_date
    ON CONFLICT (chain_id, product_id, day) DO UPDATE SET
        min_price  = EXCLUDED.min_price,
        max_price  = EXCLUDED.max_price,
        avg_price  = EXCLUDED.avg_price,
        n_stores   = EXCLUDED.n_stores,
        n_prices   = EXCLUDED.n_prices;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END
$$;

CREATE FUNCTION cjena.compute_chain_weekly(p_week_start date) RETURNS integer
    LANGUAGE plpgsql
    AS $$
DECLARE
    n integer;
BEGIN
    INSERT INTO cjena.chain_weekly
        (chain_id, product_id, week_start, min_price, max_price, avg_price,
         n_stores, n_days)
    SELECT d.chain_id,
           cp.product_id,
           p_week_start,
           MIN(LEAST(COALESCE(d.regular_price, d.special_price),
                     COALESCE(d.special_price, d.regular_price))),
           MAX(LEAST(COALESCE(d.regular_price, d.special_price),
                     COALESCE(d.special_price, d.regular_price))),
           ROUND(AVG(LEAST(COALESCE(d.regular_price, d.special_price),
                           COALESCE(d.special_price, d.regular_price))), 2),
           COUNT(DISTINCT d.store_id),
           COUNT(DISTINCT d.day)
    FROM cjena.spans_to_days(p_week_start, p_week_start + 6) d
    JOIN public.chain_products cp ON cp.id = d.chain_product_id
    WHERE cp.product_id IS NOT NULL
      AND d.available IS DISTINCT FROM FALSE
    GROUP BY d.chain_id, cp.product_id, p_week_start
    ON CONFLICT (chain_id, product_id, week_start) DO UPDATE SET
        min_price  = EXCLUDED.min_price,
        max_price  = EXCLUDED.max_price,
        avg_price  = EXCLUDED.avg_price,
        n_stores   = EXCLUDED.n_stores,
        n_days     = EXCLUDED.n_days;
    GET DIAGNOSTICS n = ROW_COUNT;
    RETURN n;
END
$$;
