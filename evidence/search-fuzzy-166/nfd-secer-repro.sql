-- Review S2 repro (PR #16): 'šećer' sent NFD-composed (7 code points)
-- bypassed the raw-len() <=5 rule and still ran at 0.15 -> timeout.
-- At 0.15 it is cancelled; at 0.3 it completes. The fix measures the
-- unaccented base length, so NFD and NFC take the same override path.
\set ON_ERROR_STOP 0
\timing on
SET statement_timeout='2000ms';
SET "pg_trgm.similarity_threshold"=0.15;
SELECT count(*) FROM public.chain_products cp
WHERE cp.product_id IS NOT NULL
  AND lower(immutable_unaccent(cp.name || ' ' || COALESCE(cp.brand, '')))
      % immutable_unaccent(E's\u030Cec\u0301er')
  LIMIT 20;
SET "pg_trgm.similarity_threshold"=0.3;
SELECT count(*) FROM public.chain_products cp
WHERE cp.product_id IS NOT NULL
  AND lower(immutable_unaccent(cp.name || ' ' || COALESCE(cp.brand, '')))
      % immutable_unaccent(E's\u030Cec\u0301er')
  LIMIT 20;
