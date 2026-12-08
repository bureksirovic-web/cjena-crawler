-- Canonical card title built offline from the retailer listings for this EAN.
-- The published retailer names stay in chain_products.name.
ALTER TABLE public.products ADD COLUMN IF NOT EXISTS display_name text;
