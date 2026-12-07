-- FIX verification: with the raised threshold (0.3) the issue queries
-- complete inside the 2000 ms statement_timeout on the live DB.
\set ON_ERROR_STOP 0
\timing on
SET statement_timeout='2000ms';
SET "pg_trgm.similarity_threshold"=0.3;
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
-- Regression queries (>=6 chars, still on the historic 0.15 path):
SET "pg_trgm.similarity_threshold"=0.15;
SELECT count(*) FROM public.chain_products cp
WHERE cp.product_id IS NOT NULL
  AND lower(immutable_unaccent(cp.name || ' ' || COALESCE(cp.brand, ''))) % immutable_unaccent('mlijeko')
  LIMIT 20;
-- Typo tradeoff measurement: 'mljeko' matches at both thresholds.
SELECT count(*) AS at_015 FROM public.chain_products cp
WHERE cp.product_id IS NOT NULL
  AND lower(immutable_unaccent(cp.name || ' ' || COALESCE(cp.brand, ''))) % immutable_unaccent('mljeko')
  LIMIT 20;
SET "pg_trgm.similarity_threshold"=0.3;
SELECT count(*) AS at_030 FROM public.chain_products cp
WHERE cp.product_id IS NOT NULL
  AND lower(immutable_unaccent(cp.name || ' ' || COALESCE(cp.brand, ''))) % immutable_unaccent('mljeko')
  LIMIT 20;
