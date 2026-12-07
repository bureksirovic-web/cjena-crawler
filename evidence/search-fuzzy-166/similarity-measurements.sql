-- Similarity measurements behind the threshold decision (issue #167):
-- the stale comment claim similarity('mljeko','mlijeko punomasno…')=0.217
-- was wrong (measured 0.25); the best live-catalog matches for 'mljeko'
-- are listed, so raising the bar to 0.3 for <=5-char queries is measured,
-- not guessed.
\timing on
SELECT similarity('mljeko', 'mlijeko punomasno') AS old_claim_pair;
SELECT name, brand,
       similarity(lower(immutable_unaccent(name || ' ' || COALESCE(brand, ''))), immutable_unaccent('mljeko')) AS sim
FROM public.chain_products
ORDER BY sim DESC LIMIT 3;
