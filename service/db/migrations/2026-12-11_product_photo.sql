-- Issue #388 (epic #306 item 2): product photos, one row per (EAN, source).
--
-- WHAT
--     The photo store (crawler/store/photo_store.py) downloads product
--     images per EAN — Open Food Facts (CC-BY-SA) preferred over chain
--     page photos — and records each stored photo here: which source it
--     came from, where, when, its sha256, pixel size and the license that
--     must travel with it (attribution). The /v2/products/{ean}/photo
--     route streams the files; this table is their index/provenance.
--
--     Columns exactly as specified in issue #388:
--     ean, source, source_url, fetched_at, sha256, width, height, licence.
--     The PK is (ean, source) so per-source provenance survives; the
--     display priority (OFF > chain) is a read-time policy applied by
--     photo_store.find_stored_photo / SOURCE_PRIORITY.
--
-- WHO APPLIES IT
--     ADDITIVE migration for the LIVE cjena database — lanes never apply
--     prod DDL (incident hr#1528 rule). Apply as a superuser via the
--     normal release:
--
--     sudo -u postgres psql -v ON_ERROR_STOP=1 -d cjena \
--         -f service/db/migrations/2026-12-11_product_photo.sql
--
--     Staging (cjena_facts_konzum): the local user has CREATE on schema
--     public, so the table can be created there without admin rights
--     (scripts/photo_store_dryrun.py does it idempotently).
--
-- IDEMPOTENCY
--     CREATE TABLE IF NOT EXISTS: re-running is a no-op; no data is
--     rewritten. The ean shape guard matches product_info's rule
--     (8-14 digits, normalized leading-zero-stripped form).
--
-- ROLLBACK (additive; dropping is safe once nothing reads product_photo):
--     DROP TABLE IF EXISTS public.product_photo;

BEGIN;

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

COMMIT;