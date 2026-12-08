-- geo_migration_177.sql — issue #177 (store map locations), lane 3.
--
-- WHAT
--     Adds the geo-provenance columns and the county column to public.stores:
--
--       geo_source  TEXT  — which source produced the coordinates:
--                           'chain' | 'geocoder' | 'town'
--       geo_quality TEXT  — how precise they are:
--                           'exact' | 'street' | 'town'
--       county      TEXT  — the Croatian county-level unit (županija or
--                           Grad Zagreb) the store's city belongs to,
--                           populated from cjena.towns.county (see below).
--
--     All three are nullable with NO default: existing rows stay NULL and
--     the migration never rewrites data. ops/geo_backfill.py fills them in
--     incrementally afterwards.
--
-- IDENTITY OF THE COUNTY DECISION (lane-3 call, documented in
-- geo-migration-177-report.md)
--     Issue acceptance #4 references stores.county, but no such column
--     exists. Rather than a hand-curated city->county list (1,113 distinct
--     store cities; invented data is fabrication), the county is sourced
--     from cjena.towns.county — the towns table already carries the county
--     for all 6,791 towns (measured 2026-12-08 via cjena_ro), and 2,928 of
--     the 3,010 coordinate-less stores match a town by normalized city name.
--     The column is added HERE (schema) and populated by ops/geo_backfill.py
--     (data), so the migration stays pure DDL like everything else in
--     service/db/.
--
-- IDEMPOTENCY
--     ADD COLUMN IF NOT EXISTS is idempotent per statement. ADD CONSTRAINT
--     has no IF NOT EXISTS, so the CHECK constraints are guarded by a
--     pg_constraint lookup inside a DO block. Running this file twice (or
--     against a database that already has the columns) is a no-op.
--
-- WHO APPLIES IT
--     The OPERATOR applies this to prod (hard rule: this lane never touches
--     prod). As a role that owns the schema, e.g.:
--
--         sudo -u postgres psql -d cjena -f service/db/geo_migration_177.sql
--
--     service/db/schema_ready.py REQUIRED_COLUMNS lists the new columns, so
--     an importer bootstrap against a database WITHOUT this migration fails
--     loudly (SchemaNotCurrent) instead of silently accepting a stale
--     schema.
--
-- ROLLBACK (for the record; columns are additive, dropping is safe once
-- ops/geo_backfill.py is gone or the values are no longer read):
--
--     ALTER TABLE public.stores DROP COLUMN IF EXISTS geo_source;
--     ALTER TABLE public.stores DROP COLUMN IF EXISTS geo_quality;
--     ALTER TABLE public.stores DROP COLUMN IF EXISTS county;
--
-- Allowed values are enforced by CHECK constraints below (NULL passes —
-- a CHECK expression yielding NULL is satisfied). The county value set is
-- the 21 official Croatian county-level units (20 županija + Grad Zagreb);
-- it matches cjena.towns.county exactly as measured 2026-12-08.

ALTER TABLE public.stores ADD COLUMN IF NOT EXISTS geo_source TEXT;
ALTER TABLE public.stores ADD COLUMN IF NOT EXISTS geo_quality TEXT;
ALTER TABLE public.stores ADD COLUMN IF NOT EXISTS county TEXT;

COMMENT ON COLUMN public.stores.geo_source IS
    'Source of the store coordinates (issue #177): chain | geocoder | town. NULL = pre-migration row, provenance unknown. Town coordinates are NEVER used for nearest-store ranking (see geo_quality).';
COMMENT ON COLUMN public.stores.geo_quality IS
    'Precision of the store coordinates (issue #177): exact | street | town. Rows with geo_quality = ''town'' carry town-centroid coordinates and must be excluded from nearest-store ranking.';
COMMENT ON COLUMN public.stores.county IS
    'Croatian county-level unit of the store city (issue #177): one of the 20 zupanija names or ''Grad Zagreb''. Populated from cjena.towns.county by ops/geo_backfill.py; NULL = no town match yet.';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'stores_geo_source_check'
          AND conrelid = 'public.stores'::regclass
    ) THEN
        ALTER TABLE public.stores ADD CONSTRAINT stores_geo_source_check
            CHECK (geo_source IN ('chain', 'geocoder', 'town'));
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'stores_geo_quality_check'
          AND conrelid = 'public.stores'::regclass
    ) THEN
        ALTER TABLE public.stores ADD CONSTRAINT stores_geo_quality_check
            CHECK (geo_quality IN ('exact', 'street', 'town'));
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'stores_county_check'
          AND conrelid = 'public.stores'::regclass
    ) THEN
        ALTER TABLE public.stores ADD CONSTRAINT stores_county_check
            CHECK (county IN (
                'Bjelovarsko-bilogorska županija',
                'Brodsko-posavska županija',
                'Dubrovačko-neretvanska županija',
                'Grad Zagreb',
                'Istarska županija',
                'Karlovačka županija',
                'Koprivničko-križevačka županija',
                'Krapinsko-zagorska županija',
                'Ličko-senjska županija',
                'Međimurska županija',
                'Osječko-baranjska županija',
                'Požeško-slavonska županija',
                'Primorsko-goranska županija',
                'Sisačko-moslavačka županija',
                'Splitsko-dalmatinska županija',
                'Varaždinska županija',
                'Virovitičko-podravska županija',
                'Vukovarsko-srijemska županija',
                'Zadarska županija',
                'Zagrebačka županija',
                'Šibensko-kninska županija'
            ));
    END IF;
END
$$;