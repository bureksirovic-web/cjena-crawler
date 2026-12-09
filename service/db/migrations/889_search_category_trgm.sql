-- Run outside a transaction before deploying category-aware search.
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_chain_products_category_trgm
    ON public.chain_products USING gin (
        lower(immutable_unaccent(COALESCE(category, ''))) gin_trgm_ops
    );
