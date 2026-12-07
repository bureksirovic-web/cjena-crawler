"""Same proof as run_scratch_import.py but against the FULL live file
(67,450 products). add_ean is one round-trip per product (~20 ms), so this
takes ~25 min; run in background."""

import os
import subprocess
import sys

sys.path.insert(0, ".")
from tests._db_provision import provision_scratch, deprovision, _pg

prov = provision_scratch(with_schema=True)
db, role = prov.database, prov.role


def su(sql):
    r = subprocess.run(
        [
            "sudo",
            "-n",
            "-u",
            "postgres",
            "psql",
            "-d",
            db,
            "-v",
            "ON_ERROR_STOP=1",
            "-tAc",
            sql,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, r.stderr
    return r.stdout


su(
    "DROP FUNCTION IF EXISTS immutable_unaccent(text);"
    "CREATE FUNCTION immutable_unaccent(text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT AS $function$ SELECT unaccent('unaccent'::regdictionary, $1) $function$;"
    "ALTER FUNCTION immutable_unaccent(text) SET search_path = public, pg_catalog;"
    "CREATE INDEX IF NOT EXISTS idx_chain_products_name_trgm ON chain_products USING gin (lower(immutable_unaccent(name || ' ' || COALESCE(brand, ''))) gin_trgm_ops);"
    f"GRANT ALL ON ALL TABLES IN SCHEMA public TO {role}; GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO {role};"
)
su(
    "CREATE SCHEMA IF NOT EXISTS cjena;"
    "CREATE TABLE IF NOT EXISTS cjena.fold_runs (chain_id integer NOT NULL REFERENCES public.chains (id), price_date date NOT NULL, folded_at timestamptz NOT NULL DEFAULT now(), verdict text NOT NULL, gate_reason text, failure_code text, prices_in integer NOT NULL DEFAULT 0, n_stores integer, spans_opened integer NOT NULL DEFAULT 0, spans_closed integer NOT NULL DEFAULT 0, UNIQUE (chain_id, price_date));"
    f"GRANT ALL ON SCHEMA cjena TO {role}; GRANT ALL ON ALL TABLES IN SCHEMA cjena TO {role}; GRANT ALL ON ALL SEQUENCES IN SCHEMA cjena TO {role};"
)
env = dict(os.environ, DB_DSN=prov.dsn)
r = subprocess.run(
    [sys.executable, "-m", "service.db.import", "/tmp/ekupi-scratch/2026-12-07"],
    env=env,
    capture_output=True,
    text=True,
    timeout=3600,
)
print("importer exit:", r.returncode)
print(r.stdout[-1500:])
print(r.stderr[-1500:])
EK = "(SELECT id FROM public.chains WHERE code='ekupi')"
for q, label in [
    ("SELECT count(*) FROM public.chains WHERE code='ekupi'", "chains(ekupi)"),
    (f"SELECT count(*) FROM public.stores WHERE chain_id={EK}", "stores"),
    (
        f"SELECT count(*) FROM public.chain_products WHERE chain_id={EK}",
        "chain_products",
    ),
    (
        f"SELECT count(*) FROM public.prices p JOIN public.chain_products cp ON cp.id=p.chain_product_id WHERE cp.chain_id={EK}",
        "prices",
    ),
    (
        f"SELECT count(*) FROM public.prices p JOIN public.chain_products cp ON cp.id=p.chain_product_id WHERE cp.chain_id={EK} AND p.available IS TRUE",
        "prices available=true",
    ),
    (
        f"SELECT count(*) FROM public.prices p JOIN public.chain_products cp ON cp.id=p.chain_product_id WHERE cp.chain_id={EK} AND p.special_sale_type IS NOT NULL",
        "prices with sale type",
    ),
    (
        f"SELECT count(*) FROM public.prices p JOIN public.chain_products cp ON cp.id=p.chain_product_id WHERE cp.chain_id={EK} AND p.anchor_price IS NOT NULL",
        "prices with anchor price",
    ),
    (
        "SELECT verdict, prices_in, n_stores FROM cjena.fold_runs fr JOIN public.chains c ON c.id=fr.chain_id WHERE c.code='ekupi'",
        "fold_runs",
    ),
]:
    if r.returncode == 0:
        print(f"{label}: {_pg(q, database=db).strip()}")
deprovision(prov)
print("deprovisioned")
