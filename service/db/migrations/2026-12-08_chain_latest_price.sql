-- Issue #168 (cjena-hr, S2 Speed): /v2/freshness/ takes ~4.9 s because it
-- recomputes max(price_date) per chain with a parallel sequential scan of
-- public.prices (45.7M rows, 7 GB) on EVERY call — measured 4887 ms with
-- EXPLAIN ANALYZE on the live DB, 2026-12-08. This migration adds the
-- summary table the endpoint reads instead: one row per chain, PK lookup,
-- O(1). The same value is what the old query computed, so the served dates
-- do not change — only the time to serve them.
--
-- ADDITIVE migration for the LIVE cjena database. Apply as a superuser
-- (the cjena schema is owned by postgres, like the rest of it):
--
--     sudo -u postgres psql -v ON_ERROR_STOP=1 -d cjena \
--         -f service/db/migrations/2026-12-08_chain_latest_price.sql
--
-- cjena-crawler#164: create, seed and grant access in one transaction.
-- The grouped scan runs during this explicit migration. Reapply the file
-- to seed databases where an earlier run created an empty or partial table.
-- Arrange the cutover between imports and resume with the importer that
-- maintains the summary. To repair it later, use scripts/backfill_freshness.py.
--
-- ROLLBACK (issue #168 acceptance criterion): drop the table and revert
-- the endpoint query in service/routers/v2.py to the legacy GROUP BY form
-- (kept verbatim there as _FRESHNESS_LEGACY_SQL):
--
--     DROP TABLE IF EXISTS cjena.chain_latest_price;
--
BEGIN;

CREATE TABLE IF NOT EXISTS cjena.chain_latest_price (
    chain_id integer PRIMARY KEY REFERENCES public.chains (id),
    latest_price date NOT NULL
);

INSERT INTO cjena.chain_latest_price (chain_id, latest_price)
SELECT cp.chain_id, MAX(p.price_date)
FROM public.prices p
JOIN public.chain_products cp ON cp.id = p.chain_product_id
GROUP BY cp.chain_id
ON CONFLICT (chain_id) DO UPDATE
SET latest_price = EXCLUDED.latest_price
WHERE cjena.chain_latest_price.latest_price < EXCLUDED.latest_price;

-- Role grants, mirroring the live role split (cjena_ro reads, cjena_rw
-- writes; same pattern as the grants in .github/workflows/ci.yml).
-- Conditional so the file also applies on databases where a role has not
-- been created yet (CI creates the roles AFTER the schema load).
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cjena_ro') THEN
        GRANT SELECT ON cjena.chain_latest_price TO cjena_ro;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'cjena_rw') THEN
        GRANT SELECT, INSERT, UPDATE ON cjena.chain_latest_price TO cjena_rw;
    END IF;
END
$$;

COMMIT;
