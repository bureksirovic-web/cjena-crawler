-- Apply as the schema owner before deploying the #180 reader. The initial
-- backfill takes a write lock, so schedule it in an import-free window.
-- App rollback can leave this additive projection in place.
BEGIN;
SET LOCAL lock_timeout = '5s';
LOCK TABLE public.prices, public.chain_products IN SHARE ROW EXCLUSIVE MODE;

CREATE SCHEMA IF NOT EXISTS cjena;
CREATE TABLE IF NOT EXISTS cjena.current_store_prices (
    store_id integer NOT NULL,
    chain_product_id integer NOT NULL,
    product_id integer,
    chain_id integer NOT NULL,
    price_date date NOT NULL,
    regular_price numeric(10,2) NOT NULL,
    special_price numeric(10,2),
    eff_price numeric(10,2) GENERATED ALWAYS AS (LEAST(regular_price, special_price)) STORED,
    unit_price numeric(10,2),
    best_price_30 numeric(10,2),
    anchor_price numeric(10,2),
    anchor_price_date date,
    special_sale_type varchar(255),
    available boolean,
    PRIMARY KEY (store_id, chain_product_id)
);

-- Rebuild from retained observations. Availability is evaluated by readers
-- after selecting the latest observation, so false rows stay in the table.
-- Descending key order matches a backward scan of the existing unique index.
TRUNCATE cjena.current_store_prices;
INSERT INTO cjena.current_store_prices (
    store_id, chain_product_id, product_id, chain_id, price_date,
    regular_price, special_price, unit_price, best_price_30,
    anchor_price, anchor_price_date, special_sale_type, available
)
SELECT latest.store_id, latest.chain_product_id, cp.product_id, cp.chain_id,
       latest.price_date, latest.regular_price, latest.special_price,
       latest.unit_price, latest.best_price_30, latest.anchor_price,
       latest.anchor_price_date, latest.special_sale_type, latest.available
FROM (
    SELECT DISTINCT ON (p.chain_product_id, p.store_id) p.*
    FROM public.prices p
    ORDER BY p.chain_product_id DESC, p.store_id DESC, p.price_date DESC
) latest
JOIN public.chain_products cp ON cp.id = latest.chain_product_id;

CREATE INDEX IF NOT EXISTS current_store_prices_product_store_idx
    ON cjena.current_store_prices (product_id, store_id)
    INCLUDE (eff_price, chain_id, price_date);

CREATE INDEX IF NOT EXISTS current_store_prices_listing_store_idx
    ON cjena.current_store_prices (chain_product_id, store_id);

-- Statement triggers cover the importer's per-chain COPY/UPSERT transaction
-- as well as SQL-based corrections and the retention job. Acquire chain
-- locks in ID order, then read the latest row under a fresh snapshot so a
-- simultaneous import or deletion in that chain cannot overwrite it.
CREATE OR REPLACE FUNCTION cjena.refresh_current_store_prices() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    affected_chain integer;
BEGIN
    FOR affected_chain IN
        SELECT DISTINCT cp.chain_id
        FROM changed_prices changed
        JOIN public.chain_products cp ON cp.id = changed.chain_product_id
        ORDER BY cp.chain_id
    LOOP
        PERFORM pg_advisory_xact_lock(hashtext('cjena.current_store_prices'), affected_chain);
    END LOOP;

    MERGE INTO cjena.current_store_prices AS current
    USING (
        SELECT keys.store_id, keys.chain_product_id, cp.product_id, cp.chain_id,
               latest.price_date, latest.regular_price, latest.special_price,
               latest.unit_price, latest.best_price_30, latest.anchor_price,
               latest.anchor_price_date, latest.special_sale_type, latest.available
        FROM (
            SELECT DISTINCT changed.store_id, changed.chain_product_id
            FROM changed_prices changed
            WHERE TG_NARGS = 0 OR EXISTS (
                SELECT 1
                FROM cjena.current_store_prices projected
                WHERE projected.store_id = changed.store_id
                  AND projected.chain_product_id = changed.chain_product_id
                  AND projected.price_date = changed.price_date
            )
        ) keys
        JOIN public.chain_products cp ON cp.id = keys.chain_product_id
        LEFT JOIN LATERAL (
            SELECT p.*
            FROM public.prices p
            WHERE p.chain_product_id = keys.chain_product_id AND p.store_id = keys.store_id
            ORDER BY p.price_date DESC
            LIMIT 1
        ) latest ON true
    ) AS incoming
    ON current.store_id = incoming.store_id
       AND current.chain_product_id = incoming.chain_product_id
    WHEN MATCHED AND incoming.price_date IS NULL THEN DELETE
    WHEN MATCHED AND ROW(
        current.product_id, current.chain_id, current.price_date,
        current.regular_price, current.special_price, current.unit_price,
        current.best_price_30, current.anchor_price, current.anchor_price_date,
        current.special_sale_type, current.available
    ) IS DISTINCT FROM ROW(
        incoming.product_id, incoming.chain_id, incoming.price_date,
        incoming.regular_price, incoming.special_price, incoming.unit_price,
        incoming.best_price_30, incoming.anchor_price, incoming.anchor_price_date,
        incoming.special_sale_type, incoming.available
    ) THEN UPDATE SET
        product_id = incoming.product_id, chain_id = incoming.chain_id,
        price_date = incoming.price_date, regular_price = incoming.regular_price,
        special_price = incoming.special_price, unit_price = incoming.unit_price,
        best_price_30 = incoming.best_price_30, anchor_price = incoming.anchor_price,
        anchor_price_date = incoming.anchor_price_date,
        special_sale_type = incoming.special_sale_type, available = incoming.available
    WHEN NOT MATCHED AND incoming.price_date IS NOT NULL THEN INSERT (
        store_id, chain_product_id, product_id, chain_id, price_date,
        regular_price, special_price, unit_price, best_price_30,
        anchor_price, anchor_price_date, special_sale_type, available
    ) VALUES (
        incoming.store_id, incoming.chain_product_id, incoming.product_id,
        incoming.chain_id, incoming.price_date, incoming.regular_price,
        incoming.special_price, incoming.unit_price, incoming.best_price_30,
        incoming.anchor_price, incoming.anchor_price_date,
        incoming.special_sale_type, incoming.available
    );
    RETURN NULL;
END;
$$;

-- After UPDATE, refresh both sets in case a correction moved a price to
-- another store or listing. An unchanged projection incurs no row update.
CREATE OR REPLACE TRIGGER current_store_prices_insert
    AFTER INSERT ON public.prices REFERENCING NEW TABLE AS changed_prices
    FOR EACH STATEMENT EXECUTE FUNCTION cjena.refresh_current_store_prices();
CREATE OR REPLACE TRIGGER current_store_prices_update
    AFTER UPDATE ON public.prices REFERENCING NEW TABLE AS changed_prices
    FOR EACH STATEMENT EXECUTE FUNCTION cjena.refresh_current_store_prices();
CREATE OR REPLACE TRIGGER current_store_prices_update_old
    AFTER UPDATE ON public.prices REFERENCING OLD TABLE AS changed_prices
    FOR EACH STATEMENT EXECUTE FUNCTION cjena.refresh_current_store_prices('removed');
CREATE OR REPLACE TRIGGER current_store_prices_delete
    AFTER DELETE ON public.prices REFERENCING OLD TABLE AS changed_prices
    FOR EACH STATEMENT EXECUTE FUNCTION cjena.refresh_current_store_prices('removed');

CREATE OR REPLACE FUNCTION cjena.clear_current_store_prices() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    DELETE FROM cjena.current_store_prices;
    RETURN NULL;
END;
$$;

CREATE OR REPLACE TRIGGER current_store_prices_truncate
    AFTER TRUNCATE ON public.prices
    FOR EACH STATEMENT EXECUTE FUNCTION cjena.clear_current_store_prices();

CREATE OR REPLACE FUNCTION cjena.remap_current_store_prices() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('cjena.current_store_prices'), LEAST(OLD.chain_id, NEW.chain_id));
    IF OLD.chain_id <> NEW.chain_id THEN
        PERFORM pg_advisory_xact_lock(hashtext('cjena.current_store_prices'), GREATEST(OLD.chain_id, NEW.chain_id));
    END IF;
    UPDATE cjena.current_store_prices
    SET product_id = NEW.product_id, chain_id = NEW.chain_id
    WHERE chain_product_id = NEW.id;
    RETURN NULL;
END;
$$;

CREATE OR REPLACE TRIGGER current_store_prices_remap
    AFTER UPDATE OF product_id, chain_id ON public.chain_products
    FOR EACH ROW
    WHEN (OLD.product_id IS DISTINCT FROM NEW.product_id OR OLD.chain_id IS DISTINCT FROM NEW.chain_id)
    EXECUTE FUNCTION cjena.remap_current_store_prices();

DO $$
BEGIN
    IF to_regrole('cjena_ro') IS NOT NULL THEN
        GRANT USAGE ON SCHEMA cjena TO cjena_ro;
        GRANT SELECT ON cjena.current_store_prices TO cjena_ro;
    END IF;
    IF to_regrole('cjena_rw') IS NOT NULL THEN
        GRANT USAGE ON SCHEMA cjena TO cjena_rw;
        GRANT SELECT, INSERT, UPDATE, DELETE ON cjena.current_store_prices TO cjena_rw;
    END IF;
END;
$$;

ANALYZE cjena.current_store_prices;
COMMIT;
