"""Scratch-DB import proof for the Links adapter (issue #517), never the live cjena DB.

Follows the established provisioning pattern in tests/_db_provision.py and the
chain-category lane's evidence/chain-category/scratch-import.py: per-run unique
scratch database + private LOGIN role, no cluster-global object is ever ALTERed.

Flow:
 1. provision_scratch(): unique scratch DB + private role (never cjena_*).
 2. Apply the schema to the scratch DB as superuser, tolerating the documented
    fresh-database trigram-index defect (unaccent inlining), then apply the
    documented workaround (immutable_unaccent search_path + the trgm index).
 3. Grant the private role DML rights on the scratch tables.
 4. Run the REAL crawler (LinksCrawler) against the live published manifest for
    the date, write the chain archive (stores.csv/products.csv/prices.csv) with
    ChainWriter, then import it with the REAL importer (service/db/import.py)
    as a subprocess whose DB_DSN points ONLY at the scratch database.
 5. Verify the imported row counts in the scratch database.

Usage (from the repo root):
    uv run --frozen python evidence/adapter-links/scratch-import.py [DATE]

DATE defaults to the newest date present in the manifest.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, ".")

from tests._db_provision import deprovision, provision_scratch  # noqa: E402

MANIFEST_URL = "https://cjenici.store-explorer.com/links/manifest.json"
ARCHIVE_ROOT = Path("/tmp/links-scratch-import")


def superuser(sql: str, database: str | None = None) -> str:
    cmd = ["sudo", "-n", "-u", "postgres", "psql", "-v", "ON_ERROR_STOP=1"]
    if database:
        cmd += ["-d", database]
    cmd += ["-tAc", sql]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"psql failed: {r.stderr.strip()}")
    return r.stdout


def superuser_no_stop(database: str, sql_text: str) -> None:
    """Run SQL with ON_ERROR_STOP=0 (tolerates the trgm index defect)."""
    cmd = [
        "sudo",
        "-n",
        "-u",
        "postgres",
        "psql",
        "-v",
        "ON_ERROR_STOP=0",
        "-d",
        database,
    ]
    r = subprocess.run(cmd, input=sql_text, capture_output=True, text=True, timeout=180)
    errors = [ln for ln in r.stderr.splitlines() if ln.startswith("ERROR:")]
    tolerated = "function unaccent(unknown, text) does not exist"
    unexpected = [ln for ln in errors if tolerated not in ln]
    if unexpected:
        raise RuntimeError(f"psql.sql failed with unexpected errors: {unexpected}")


def newest_manifest_date() -> str:
    """The newest date the published manifest holds (no crawl)."""
    with urllib.request.urlopen(MANIFEST_URL, timeout=30) as resp:
        manifest = json.load(resp)
    dates = sorted({e["date"] for e in manifest.get("pricelists", [])})
    return dates[-1]


def build_archive(crawl_date: str) -> dict:
    """Run the real LinksCrawler for the date and write the chain archive."""
    from crawler.store.links import LinksCrawler
    from crawler.store.output import ChainWriter, copy_archive_info, create_archive

    date = datetime.date.fromisoformat(crawl_date)
    chain_dir = ARCHIVE_ROOT / crawl_date / "links"
    chain_dir.mkdir(parents=True, exist_ok=True)

    crawler = LinksCrawler()
    writer = ChainWriter(chain_dir)
    stores = crawler.iter_stores(date)
    try:
        while True:
            try:
                store = next(stores)
            except StopIteration:
                break
            writer.add(store)
    finally:
        stores.close()
    writer.finish()

    n_stores, n_products, n_prices = writer.n_stores, writer.n_products, writer.n_prices
    print(
        f"crawled:        {n_stores} stores, {n_products} distinct products, "
        f"{n_prices} price rows -> {chain_dir}"
    )

    # archive-info.txt + zip, so the import is proven over the real archive.
    copy_archive_info(ARCHIVE_ROOT / crawl_date)
    zip_path = ARCHIVE_ROOT / f"{crawl_date}.zip"
    create_archive(ARCHIVE_ROOT / crawl_date, zip_path)
    print(f"archive:        {zip_path}")

    return {"n_stores": n_stores, "n_products": n_products, "n_prices": n_prices}


def run_importer(dsn: str, archive_dir: Path) -> int:
    """Run the real importer as a subprocess; DB_DSN points at scratch only."""
    env = dict(os.environ)
    env["DB_DSN"] = dsn
    env["CJENA_SKIP_SCHEMA"] = "0"
    cmd = [
        "uv",
        "run",
        "--frozen",
        "python",
        "-m",
        "service.db.import",
        str(archive_dir),
        "--skip-stats",
    ]
    print(f"importer:       {' '.join(cmd)}")
    print(f"importer DB_DSN points at: {dsn.rsplit('@', 1)[-1]}")
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
    tail = (r.stdout + r.stderr).strip().splitlines()[-15:]
    for line in tail:
        print(f"  {line}")
    return r.returncode


async def verify_counts(dsn: str, expected: dict) -> None:
    """Read the imported row counts straight from the scratch database."""
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        n_chains = await conn.fetchval(
            "SELECT count(*) FROM chains WHERE code = 'links'"
        )
        n_stores = await conn.fetchval("SELECT count(*) FROM stores")
        n_products = await conn.fetchval("SELECT count(*) FROM products")
        n_prices = await conn.fetchval("SELECT count(*) FROM prices")
        # The two fields E2 #507 (fake-sale) and E4 #509 (stock near me)
        # depend on: anchor price, sale flag, availability.
        n_anchor = await conn.fetchval(
            "SELECT count(*) FROM prices WHERE anchor_price IS NOT NULL"
        )
        n_sale = await conn.fetchval(
            "SELECT count(*) FROM prices WHERE special_sale_type IS NOT NULL"
        )
        n_avail = await conn.fetchval(
            "SELECT count(*) FROM prices WHERE available IS NOT NULL"
        )
    finally:
        await conn.close()

    print("--- scratch DB row counts ---")
    print(f"chains(code='links'):  {n_chains}")
    print(f"stores:                {n_stores}   (crawler wrote {expected['n_stores']})")
    print(
        f"products:              {n_products}  (crawler distinct products {expected['n_products']})"
    )
    print(f"prices:                {n_prices}   (crawler wrote {expected['n_prices']})")
    print(f"prices anchor_price:   {n_anchor}")
    print(f"prices sale flag:      {n_sale}")
    print(f"prices available:      {n_avail}  (Links publishes none; must be 0)")

    assert n_chains == 1, "chain 'links' not imported"
    assert n_stores == expected["n_stores"], "store count mismatch"
    assert n_prices == expected["n_prices"], "price count mismatch"
    assert n_anchor == expected["n_prices"], "anchor price missing on some rows"
    assert n_avail == 0, "Links publishes no availability; must not be faked"
    print("verify:           row counts match the crawler output — OK")


async def main() -> None:
    crawl_date = sys.argv[1] if len(sys.argv) > 1 else newest_manifest_date()
    print(f"crawl date:     {crawl_date}")

    prov = provision_scratch()  # unique db + private role; never cjena_*
    print(f"scratch database: {prov.database}")
    print(f"private role:     {prov.role}")
    try:
        # Scratch-local bootstrap (fresh private DB; no cluster object touched).
        superuser(f"ALTER DATABASE {prov.database} OWNER TO {prov.role}")
        print(f"owner set:        ALTER DATABASE {prov.database} OWNER TO {prov.role}")
        for ext in ("cube", "earthdistance", "pg_trgm", "unaccent"):
            superuser(f"CREATE EXTENSION IF NOT EXISTS {ext}", database=prov.database)
        print("extensions:       cube, earthdistance, pg_trgm, unaccent pre-created")

        schema_sql = Path("service/db/psql.sql").read_text()
        superuser_no_stop(prov.database, schema_sql)
        print("schema:           psql.sql applied (trgm index defect tolerated)")

        superuser(
            "ALTER FUNCTION immutable_unaccent(text) SET search_path = public, pg_catalog",
            database=prov.database,
        )
        superuser(
            "CREATE INDEX IF NOT EXISTS idx_chain_products_name_trgm "
            "ON chain_products USING gin "
            "(lower(immutable_unaccent(name || ' ' || COALESCE(brand, ''))) gin_trgm_ops)",
            database=prov.database,
        )
        print("workaround:       search_path set + trgm index created")

        superuser(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )
        superuser(
            f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {prov.role}",
            database=prov.database,
        )
        print("grants:           DML + sequence rights on scratch tables")

        # Crawl for real (live published files), then import for real.
        expected = build_archive(crawl_date)
        rc = run_importer(prov.dsn, ARCHIVE_ROOT / crawl_date)
        assert rc == 0, f"importer exited {rc}"
        print("importer:       exited 0")

        await verify_counts(prov.dsn, expected)
    finally:
        deprovision(prov)
        print("cleanup:        scratch database and role dropped")


if __name__ == "__main__":
    asyncio.run(main())
