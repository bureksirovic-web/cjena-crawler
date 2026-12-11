-- #314 (RC2 search relevance): offline CLASSLA lemmatisation support.
--
-- The nightly batch (scripts/backfill_name_lemmas.py) lemmatises every
-- chain_products.name with the CLASSLA Croatian lemmatiser and stores the
-- lemma list per listing in product_name_lemmas.name_lemmas. Query-time
-- matching reads those arrays (GIN-indexed, @> containment) so an inflected
-- query form ("jogurta", "piva") matches the base-form listings ("JOGURT",
-- "PIVO") without running CLASSLA in the request path.
--
-- query_lemma_lookup is the small surface->lemma map the API loads once and
-- caches: query tokens are resolved to lemmas through it instead of a live
-- lemmatiser. Its rows are built by the same batch run by lemmatising the
-- bundled Croatian dictionary's headwords (the inflected forms "jogurta",
-- "piva", "pelene" that product-name tokens alone would not carry); the
-- repo's reviewed _INFLECTIONS form groups are merged client-side at load.
--
-- Additive and optional: a database without these tables serves search with
-- the pre-#314 behaviour (service.lemma_lookup degrades to an empty lookup,
-- service/routers/v2.py skips the lemma branch). NOT part of
-- schema_ready.REQUIRED_TABLES — the migration is applied by the operator /
-- nightly job, and its absence must not make the schema not-current.
--
-- Rollback: DROP TABLE IF EXISTS public.product_name_lemmas;
--           DROP TABLE IF EXISTS public.query_lemma_lookup;

CREATE TABLE IF NOT EXISTS public.product_name_lemmas (
    chain_product_id integer PRIMARY KEY
        REFERENCES public.chain_products (id) ON DELETE CASCADE,
    name_lemmas text[] NOT NULL
);

-- GIN containment (@>) lets the search predicate
--   name_lemmas @> ARRAY[$lemma]::text[]
-- use the index; the table is ~1 row per listing (~1.5M), the array is small.
CREATE INDEX IF NOT EXISTS idx_product_name_lemmas_gin
    ON public.product_name_lemmas USING gin (name_lemmas);

CREATE TABLE IF NOT EXISTS public.query_lemma_lookup (
    surface text PRIMARY KEY,
    lemma text NOT NULL
);

COMMENT ON TABLE public.product_name_lemmas IS
    '#314: CLASSLA lemmas of chain_products.name, rebuilt by the nightly batch';
COMMENT ON TABLE public.query_lemma_lookup IS
    '#314: surface token -> lemma map cached by the API at query time';