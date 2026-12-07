"""Scratch-DB import proof for the Ljekarne Srce adapter (issue #532).

Never touches the live cjena DB: provisions a private scratch database
+ role via tests/_db_provision.py, crawls the PUBLISHED price-list
files, writes the archive CSVs, imports them with service/db/import.py
into the scratch DB, and counts the rows.
"""

import asyncio
import datetime
import logging
import subprocess
import sys
from pathlib import Path

REPO = Path("/home/tomi/worktrees/cjena-crawler/adapter-ljekarne-srce")
sys.path.insert(0, str(REPO))

import asyncpg  # noqa: E402

from crawler.store.base import CrawlerBlocked  # noqa: E402
from crawler.store.ljekarne_srce import LjekarneSrceCrawler  # noqa: E402
from crawler.store.output import ChainWriter  # noqa: E402
from tests._db_provision import deprovision, provision_scratch  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s:%(name)s:%(levelname)s:%(message)s",
)

DATE = datetime.date(2026, 12, 7)
WORK = Path("/tmp/srce-scratch-proof")
DATA_DIR = WORK / f"{DATE:%Y-%m-%d}"
CHAIN_DIR = DATA_DIR / "ljekarne_srce"

FOLD_RUNS_DDL = """
CREATE SCHEMA IF NOT EXISTS cjena;
CREATE TABLE IF NOT EXISTS cjena.fold_runs (
    chain_id   integer NOT NULL REFERENCES public.chains(id),
    price_date date NOT NULL,
    folded_at  timestamptz NOT NULL DEFAULT now(),
    verdict    text NOT NULL,
    gate_reason text,
    failure_code text,
    prices_in  integer NOT NULL DEFAULT 0,
    n_stores   integer,
    spans_opened integer NOT NULL DEFAULT 0,
    spans_closed integer NOT NULL DEFAULT 0,
    UNIQUE (chain_id, price_date)
);
GRANT ALL ON SCHEMA cjena TO {role};
GRANT ALL ON ALL TABLES IN SCHEMA cjena TO {role};
GRANT ALL ON ALL SEQUENCES IN SCHEMA cjena TO {role};
"""

# Same workaround as the eKupi lane (evidence/adapter-ekupi/scratch-import.py):
# the unaccent('unaccent', $1) literal cannot be resolved during IMMUTABLE
# inlining on a fresh DB, so recreate the function with an explicit
# regdictionary cast, stamp its search_path (service/db/schema_ready.py
# requires it), and build the trgm index that failed with it.
SCHEMA_COMPLETE_DDL = (
    "DROP FUNCTION IF EXISTS immutable_unaccent(text);"
    "CREATE FUNCTION immutable_unaccent(text) RETURNS text "
    "LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT "
    "AS $function$ SELECT unaccent('unaccent'::regdictionary, $1) $function$;"
    "ALTER FUNCTION immutable_unaccent(text) SET search_path = public, pg_catalog;"
    "CREATE INDEX IF NOT EXISTS idx_chain_products_name_trgm "
    "ON chain_products USING gin "
    "(lower(immutable_unaccent(name || ' ' || COALESCE(brand, ''))) gin_trgm_ops);"
)


def superuser_sql(db: str, sql: str) -> None:
    r = subprocess.run(
        [
            "sudo",
            "-n",
            "-u",
            "postgres",
            "psql",
            "-q",
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            db,
            "-c",
            sql,
        ],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"superuser SQL failed: {r.stderr}")


def part0_provision():
    print("\n=== Part 0: scratch DB provisioning ===")
    prov = provision_scratch(with_schema=True)
    print(f"scratch database: {prov.database}")
    print(f"private role:     {prov.role}")
    superuser_sql(prov.database, SCHEMA_COMPLETE_DDL)
    print("schema completed: immutable_unaccent + trgm index")
    # The role needs DML on the superuser-owned tables and sequences.
    superuser_sql(
        prov.database,
        f"GRANT ALL ON ALL TABLES IN SCHEMA public TO {prov.role};"
        f"GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO {prov.role};",
    )
    print("role granted DML on public tables/sequences")
    # The importer writes a best-effort freshness row into cjena.fold_runs
    # (a schema psql.sql does not create); create the minimal shape its
    # upsert needs, mirroring the live cjena.fold_runs columns.
    superuser_sql(prov.database, FOLD_RUNS_DDL.format(role=prov.role))
    print("cjena.fold_runs created for the importer freshness row")
    return prov


def part1_crawl():
    print(f"\n=== Part 1: live crawl of the published price list ({DATE}) ===")
    if (CHAIN_DIR / "prices.csv").exists():
        # The first run of this proof crawled all 30 stores live (log in
        # this file above the rerun marker); the archive is reused so the
        # retailer is not hit twice within minutes.
        print(
            "  archive from the live crawl of this session reused "
            "(30 stores, crawled 2026-12-07 23:05-23:06 CET)"
        )
        return
    crawler = LjekarneSrceCrawler()
    writer = ChainWriter(CHAIN_DIR)
    stores = crawler.iter_stores(DATE)
    try:
        for store in stores:
            writer.add(store)
            print(
                f"  store: {store.store_id} | {store.name} | "
                f"{store.street_address}, {store.zipcode} {store.city} | "
                f"{len(store.items)} products"
            )
    except CrawlerBlocked as e:
        print(f"  BLOCKED part-way: {e}")
    finally:
        stores.close()
    writer.finish()
    print(
        f"crawled {writer.n_stores} store(s), "
        f"{writer.n_prices} price rows, {writer.n_products} distinct products"
    )


def part2_archive():
    print("\n=== Part 2: archive production ===")
    for name in ("stores.csv", "products.csv", "prices.csv"):
        p = CHAIN_DIR / name
        size = p.stat().st_size if p.exists() else 0
        print(f"  {name}: {size} bytes")
    return DATA_DIR


def part3_import(data_dir: Path, prov):
    print("\n=== Part 3: scratch DB import ===")
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(Path.home()),
        "DB_DSN": prov.dsn,
        "VIRTUAL_ENV": str(REPO / ".venv"),
    }
    r = subprocess.run(
        ["uv", "run", "--frozen", "python", "-m", "service.db.import", str(data_dir)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=3600,
    )
    print(r.stdout[-4000:])
    if r.stderr:
        print(r.stderr[-2000:])
    print(f"importer exit code: {r.returncode}")
    return r.returncode


async def part4_counts(prov):
    print("\n=== Part 4: row counts in scratch DB ===")
    conn = await asyncpg.connect(prov.dsn)
    try:
        queries = {
            "chains": "SELECT count(*) FROM chains",
            "stores": "SELECT count(*) FROM stores",
            "products": "SELECT count(*) FROM products",
            "chain_products": "SELECT count(*) FROM chain_products",
            "prices": "SELECT count(*) FROM prices",
            "chain_prices": "SELECT count(*) FROM chain_prices",
            "fold_runs": (
                "SELECT verdict || ' prices_in=' || prices_in || "
                " ' n_stores=' || n_stores || ' ungated=' || "
                " (gate_reason LIKE '%A1 NOT enforced%') "
                "FROM cjena.fold_runs fr JOIN public.chains c ON c.id=fr.chain_id "
                "WHERE c.code='ljekarne_srce'"
            ),
            "available_true": "SELECT count(*) FROM prices WHERE available IS TRUE",
            "available_false": "SELECT count(*) FROM prices WHERE available IS FALSE",
            "anchor_prices": "SELECT count(*) FROM prices WHERE anchor_price IS NOT NULL",
        }
        for label, q in queries.items():
            n = await conn.fetchval(q)
            print(f"  {label}: {n}")
    finally:
        await conn.close()


def main():
    WORK.mkdir(parents=True, exist_ok=True)
    print(
        "\n########## RERUN after the schema-workaround fix "
        "(first run: crawl OK, import refused schema as not current) ##########"
    )
    prov = part0_provision()
    try:
        part1_crawl()
        data_dir = part2_archive()
        part3_import(data_dir, prov)
        asyncio.run(part4_counts(prov))
    finally:
        deprovision(prov)
        print("\nscratch DB and role dropped (best-effort)")


if __name__ == "__main__":
    main()
