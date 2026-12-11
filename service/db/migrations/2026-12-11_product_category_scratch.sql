-- One statement keeps the scratch guard and DDL atomic in any client.
DO $$
BEGIN
    IF current_database() !~ '^cjena_scratchdb_[0-9]+_[a-z0-9]+$' THEN
        RAISE EXCEPTION 'product category DDL requires a scratch database';
    END IF;
    CREATE TABLE IF NOT EXISTS public.product_category_batch (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        previous_id bigint REFERENCES public.product_category_batch (id),
        report jsonb NOT NULL
    );

    CREATE TABLE IF NOT EXISTS public.product_category_head (
        singleton boolean PRIMARY KEY CHECK (singleton),
        batch_id bigint REFERENCES public.product_category_batch (id)
    );

    INSERT INTO public.product_category_head (singleton) VALUES (true)
    ON CONFLICT DO NOTHING;

    CREATE TABLE IF NOT EXISTS public.product_category (
        product_id integer NOT NULL REFERENCES public.products (id),
        leaf_id text NOT NULL CHECK (leaf_id <> ''),
        provenance text NOT NULL CHECK (provenance IN ('off', 'rule')),
        confidence numeric NOT NULL CHECK (confidence BETWEEN 0.8 AND 1),
        reviewed boolean NOT NULL DEFAULT false,
        batch_id bigint NOT NULL REFERENCES public.product_category_batch (id),
        PRIMARY KEY (batch_id, product_id)
    );

    CREATE TABLE IF NOT EXISTS public.product_category_quarantine (
        product_id integer NOT NULL REFERENCES public.products (id),
        reason text NOT NULL CHECK (reason <> ''),
        batch_id bigint NOT NULL REFERENCES public.product_category_batch (id),
        PRIMARY KEY (batch_id, product_id)
    );

    CREATE OR REPLACE VIEW public.product_category_active AS
    SELECT c.* FROM public.product_category c
    JOIN public.product_category_head h USING (batch_id);

    CREATE OR REPLACE VIEW public.product_category_quarantine_active AS
    SELECT q.* FROM public.product_category_quarantine q
    JOIN public.product_category_head h USING (batch_id);
END
$$;
