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
--     sudo -u postgres psql -d cjena \
--         -f service/db/migrations/2026-12-08_chain_latest_price.sql
--
-- Idempotent (CREATE TABLE IF NOT EXISTS + conditional GRANTs): safe to
-- re-run. Deploy order is free — service/routers/v2.py falls back to the
-- legacy grouped-scan query while the table is missing or empty, so the
-- code and the migration can land in either order without a downtime.
--
-- AFTER applying, seed the table (the endpoint keeps using the legacy
-- query until it is non-empty):
--
--     CJENA_BACKFILL_DSN="postgresql://cjena_rw:${PW}@127.0.0.1:5432/cjena" \
--         uv run python scripts/backfill_freshness.py --apply
--
-- The table is then kept current by service.db.import at every import
-- (update_chain_latest_price, an O(1) GREATEST upsert next to
-- record_freshness) and can be re-seeded at any time with the backfill
-- script above (it sets the exact per-chain max, never a stale value).
--
-- ROLLBACK (issue #168 acceptance criterion): drop the table and revert
-- the endpoint query in service/routers/v2.py to the legacy GROUP BY form
-- (kept verbatim there as _FRESHNESS_LEGACY_SQL):
--
--     DROP TABLE IF EXISTS cjena.chain_latest_price;
--
-- Nothing else references the table, so the drop is the whole rollback.

CREATE TABLE IF NOT EXISTS cjena.chain_latest_price (
    chain_id integer PRIMARY KEY REFERENCES public.chains (id),
    latest_price date NOT NULL
);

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