-- #314 Luna BLOCK round 2 (PR #396): refresh lemma rows when a listing is renamed.
--
-- The nightly batch (scripts/backfill_name_lemmas.py) previously only
-- lemmatised listings that had NO lemma row yet (WHERE l.chain_product_id IS
-- NULL), so a renamed product kept its stale lemmas and inflected searches
-- could show the wrong product. This adds product_name_lemmas.name_hash: the
-- md5 of chain_products.name as of the lemmatisation run. The batch now
-- re-lemmatises ONLY rows whose stored hash differs from md5(chain_products.name)
-- (or that have no row), and deletes lemma rows whose listing is gone.
--
-- Additive: ADD COLUMN IF NOT EXISTS, nullable. Rows lemmatised BEFORE this
-- migration carry NULL and are refreshed on the next batch run (one full
-- re-lemmatise pass after the migration, incremental thereafter) — the script
-- is idempotent and re-runnable. NOT part of schema_ready.REQUIRED_TABLES:
-- the migration is applied by the operator / nightly job, and a database
-- without the column still serves search (the script fails loud and points
-- here rather than degrading silently).
--
-- Rollback: ALTER TABLE public.product_name_lemmas DROP COLUMN IF EXISTS name_hash;

ALTER TABLE public.product_name_lemmas
    ADD COLUMN IF NOT EXISTS name_hash text;

COMMENT ON COLUMN public.product_name_lemmas.name_hash IS
    '#314: md5 of chain_products.name at lemmatisation time; the batch refreshes rows whose stored hash differs';