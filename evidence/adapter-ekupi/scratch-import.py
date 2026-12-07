"""Scratch-DB import proof for the eKupi adapter (issue #522).

Provisions a private scratch DB + role (tests/_db_provision.py pattern),
completes the schema as the postgres superuser (the documented unaccent
quirk leaves the trgm index and the function's search_path stamp missing),
grants the role its DML rights, creates the cjena.fold_runs ledger the
importer's record_freshness needs, runs service.db.import against the
archive built by instantiating EkupiCrawler directly, then verifies row
counts. DB_DSN points ONLY at the scratch DB; the live cjena DB is never
touched.
"""

import os
import subprocess
import sys

sys.path.insert(0, ".")
from tests._db_provision import provision_scratch, deprovision, _pg  # noqa: E402

prov = provision_scratch(with_schema=True)
print(f"provisioned scratch DB {prov.database} with role {prov.role}")
db = prov.database
role = prov.role


def superuser_sql(sql):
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
    if r.returncode != 0:
        raise SystemExit(f"superuser SQL failed: {r.stderr.strip()}")
    return r.stdout


# Complete the schema: the unaccent('unaccent', $1) literal cannot be
# resolved during IMMUTABLE inlining on a fresh DB (documented quirk), so
# recreate the function with an explicit regdictionary cast, stamp its
# search_path, and build the trgm index that failed with it.
superuser_sql(
    "DROP FUNCTION IF EXISTS immutable_unaccent(text);"
    "CREATE FUNCTION immutable_unaccent(text) RETURNS text "
    "LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT "
    "AS $function$ SELECT unaccent('unaccent'::regdictionary, $1) $function$;"
    "ALTER FUNCTION immutable_unaccent(text) SET search_path = public, pg_catalog;"
    "CREATE INDEX IF NOT EXISTS idx_chain_products_name_trgm "
    "ON chain_products USING gin "
    "(lower(immutable_unaccent(name || ' ' || COALESCE(brand, ''))) gin_trgm_ops);"
)
print("schema completed: immutable_unaccent + trgm index")

# The role needs DML on the superuser-owned tables and on the sequences
superuser_sql(
    f"GRANT ALL ON ALL TABLES IN SCHEMA public TO {role};"
    f"GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO {role};"
)

# The importer's record_freshness writes cjena.fold_runs (issue #129). The
# table DDL lives in cjena_etl/spans.sql (job repo), not in this repo;
# create the minimal shape the upsert needs.
superuser_sql(
    "CREATE SCHEMA IF NOT EXISTS cjena;"
    "CREATE TABLE IF NOT EXISTS cjena.fold_runs ("
    "  chain_id integer NOT NULL REFERENCES public.chains (id),"
    "  price_date date NOT NULL,"
    "  folded_at timestamptz NOT NULL DEFAULT now(),"
    "  verdict text NOT NULL,"
    "  gate_reason text,"
    "  failure_code text,"
    "  prices_in integer NOT NULL DEFAULT 0,"
    "  n_stores integer,"
    "  spans_opened integer NOT NULL DEFAULT 0,"
    "  spans_closed integer NOT NULL DEFAULT 0,"
    "  UNIQUE (chain_id, price_date));"
    f"GRANT ALL ON SCHEMA cjena TO {role};"
    f"GRANT ALL ON ALL TABLES IN SCHEMA cjena TO {role};"
    f"GRANT ALL ON ALL SEQUENCES IN SCHEMA cjena TO {role};"
)
print("cjena.fold_runs created")

# Build the archive from the fixture by instantiating the crawler directly
# (not registered in CRAWLERS), in the required YYYY-MM-DD/<chain>/ layout.
from pathlib import Path  # noqa: E402

from crawler.store.ekupi import EkupiCrawler  # noqa: E402
from crawler.store.output import ChainWriter  # noqa: E402

fixture = Path("tests/fixtures/ekupi/20261207-excerpt.xml")
FILE_URL = (
    "https://www.ekupi.hr/medias/sys_master/price-list-reports/price-list-reports/"
    "h0f/h77/17059255648286/67567085531-ekupi-d.o.o-internetska-trgovina-"
    "Buzinski-prilaz-10-10010-Buzin-WEB01-CJENIK-ROBE-069-20261207-0700.xml?attachment=true"
)
archive_root = Path("/tmp/ekupi-scratch-fixture")
store = EkupiCrawler().parse_xml(fixture.read_text(encoding="utf-8"), FILE_URL)
writer = ChainWriter(archive_root / "2026-12-07" / "ekupi")
writer.add(store)
writer.finish()
print(
    f"archive built: {writer.n_stores} store, {writer.n_products} products, "
    f"{writer.n_prices} prices"
)

env = dict(os.environ, DB_DSN=prov.dsn)
r = subprocess.run(
    [
        sys.executable,
        "-m",
        "service.db.import",
        "/tmp/ekupi-scratch-fixture/2026-12-07",
    ],
    env=env,
    capture_output=True,
    text=True,
    timeout=3600,
)
print("importer exit:", r.returncode)
print(r.stdout[-2000:])
print(r.stderr[-2000:])
if r.returncode != 0:
    deprovision(prov)
    raise SystemExit("import failed")

EK = "(SELECT id FROM public.chains WHERE code='ekupi')"
for q, label in [
    ("SELECT count(*) FROM public.chains WHERE code='ekupi'", "chains(ekupi)"),
    (f"SELECT count(*) FROM public.stores WHERE chain_id={EK}", "stores"),
    (
        f"SELECT count(*) FROM public.chain_products WHERE chain_id={EK}",
        "chain_products",
    ),
    (
        "SELECT count(*) FROM public.prices p JOIN public.chain_products cp ON cp.id=p.chain_product_id JOIN public.chains c ON c.id=cp.chain_id WHERE c.code='ekupi'",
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
        f"SELECT count(*) FROM public.prices p JOIN public.chain_products cp ON cp.id=p.chain_product_id WHERE cp.chain_id={EK} AND p.anchor_price_date IS NOT NULL",
        "prices with anchor date",
    ),
    (
        "SELECT verdict, prices_in, n_stores, gate_reason LIKE '%A1 NOT enforced%' AS ungated FROM cjena.fold_runs fr JOIN public.chains c ON c.id=fr.chain_id WHERE c.code='ekupi'",
        "fold_runs",
    ),
    (
        f"SELECT count(*) FROM public.chain_products cp JOIN public.products p ON p.id=cp.product_id WHERE cp.chain_id={EK} AND p.ean LIKE 'ekupi:%'",
        "products with synthetic barcode",
    ),
]:
    out = _pg(q, database=db).strip()
    print(f"{label}: {out}")

deprovision(prov)
print("deprovisioned")
