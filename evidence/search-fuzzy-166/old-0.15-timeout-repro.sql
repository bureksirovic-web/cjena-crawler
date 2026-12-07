-- Issue #166/#167 reproduction: the OLD pool-wide setting.
-- At pg_trgm.similarity_threshold=0.15 every issue query of <=5 chars is
-- cancelled by the 2000 ms statement_timeout on the live 977K-row DB.
\set ON_ERROR_STOP 0
\timing on
SET statement_timeout='2000ms';
SET "pg_trgm.similarity_threshold"=0.15;
SELECT count(*) FROM public.chain_products cp
WHERE cp.product_id IS NOT NULL
  AND lower(immutable_unaccent(cp.name || ' ' || COALESCE(cp.brand, ''))) % immutable_unaccent('secer')
  LIMIT 20;
SELECT count(*) FROM public.chain_products cp
WHERE cp.product_id IS NOT NULL
  AND lower(immutable_unaccent(cp.name || ' ' || COALESCE(cp.brand, ''))) % immutable_unaccent('sace')
  LIMIT 20;
SELECT count(*) FROM public.chain_products cp
WHERE cp.product_id IS NOT NULL
  AND lower(immutable_unaccent(cp.name || ' ' || COALESCE(cp.brand, ''))) % immutable_unaccent('sok')
  LIMIT 20;
