#!/usr/bin/env python3
"""Scratch-DB import proof for the Lesnina XXXL adapter (cjena-hr#542).

NEVER touches the live cjena DB. A per-run private scratch database and
role are provisioned via tests/_db_provision.py (the #193 pattern), the
importer is pointed at it with DB_DSN, and everything is dropped after.

Steps:
 1. Crawl Lesnina XXXL for 2026-12-07 with LesninaXxxlCrawler instantiated
    directly (NOT via the CRAWLERS registry — the registry lane owns
    crawl.py), writing the archive through ChainWriter exactly as
    crawl_chain does: <root>/YYYY-MM-DD/<chain>/{stores,products,prices}.csv.
    If the live fetch fails, fall back to the real store file downloaded
    from xxxlesnina.hr earlier the same day and parse it with the adapter.
 2. Provision the scratch DB (with_schema=True applies service/db/psql.sql
    as superuser), then as superuser: set immutable_unaccent's proconfig
    and create idx_chain_products_name_trgm (both required by
    service/db/schema_ready.py), grant the private role DML on the schema
    tables and sequences, and create the minimal cjena.fold_runs mirror
    that the importer's freshness gate (#129) writes to.
 3. Run `python -m service.db.import` with DB_DSN pointing at the scratch
    database.
 4. Verify row counts and key field values with psql.
 5. Deprovision the scratch database and role.
"""

import datetime
import os
import subprocess
import sys
from pathlib import Path

REPO = Path("/home/tomi/worktrees/cjena-crawler/adapter-lesnina")
sys.path.insert(0, str(REPO))
os.chdir(REPO)

from crawler.store.lesnina_xxxl import LesninaXxxlCrawler  # noqa: E402
from crawler.store.models import Store  # noqa: E402
from crawler.store.output import ChainWriter  # noqa: E402
from tests._db_provision import deprovision, provision_scratch  # noqa: E402

CRAWL_DATE = datetime.date(2026, 12, 7)
ARCHIVE_ROOT = Path("/tmp/lesnina-scratch/import-archive")
DATE_DIR = ARCHIVE_ROOT / CRAWL_DATE.strftime("%Y-%m-%d")
CHAIN_DIR = DATE_DIR / "lesnina_xxxl"
CACHED_REAL_FILE = Path("/tmp/lesnina_sample_new.csv")

# LSN_MAX_STORES caps how many stores the live crawl fetches (the full day
# is ~10 files x ~17 MB); unset means all stores of the day.
MAX_STORES = int(os.environ.get("LSN_MAX_STORES", "0")) or None


def log(msg: str) -> None:
    print(msg, flush=True)


def su(sql: str, database: str | None = None) -> str:
    """Run SQL as the postgres superuser; raise on failure."""
    cmd = ["sudo", "-n", "-u", "postgres", "psql"]
    if database:
        cmd += ["-d", database]
    cmd += ["-v", "ON_ERROR_STOP=1", "-tAc", sql]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"psql failed: {r.stderr.strip()}")
    return r.stdout.strip()


# ---------------------------------------------------------------------------
# Step 1: crawl with the adapter, write the archive like crawl_chain does
# ---------------------------------------------------------------------------
log(f"== Step 1: crawl lesnina_xxxl for {CRAWL_DATE} (live fetch) ==")
# Start from a clean archive directory so a re-run does not mix stores.
import shutil  # noqa: E402

if DATE_DIR.exists():
    shutil.rmtree(DATE_DIR)
crawler = LesninaXxxlCrawler()
writer = ChainWriter(CHAIN_DIR)
crawl_source = "live"
try:
    stores = crawler.iter_stores(CRAWL_DATE)
    try:
        while True:
            try:
                store = next(stores)
            except StopIteration:
                break
            except Exception as err:  # mirrors crawl_chain's per-store guard
                log(f"crawl error, keeping stores collected so far: {err}")
                break
            writer.add(store)
            log(f"  store {store.store_id} ({store.name}): {len(store.items)} products")
            if MAX_STORES and writer.n_stores >= MAX_STORES:
                log(f"  cap reached ({MAX_STORES} stores); stopping the crawl")
                break
    finally:
        stores.close()
except Exception as err:
    log(f"live crawl failed: {err!r}")

if writer.n_stores == 0:
    # Fallback: the real store file downloaded from xxxlesnina.hr earlier today.
    crawl_source = f"cached real file {CACHED_REAL_FILE}"
    log("live crawl yielded no stores; falling back to the cached real file")
    content = CACHED_REAL_FILE.read_text(encoding="utf-8")
    products = crawler.parse_csv(content, delimiter=";")
    writer.add(
        Store(
            chain="lesnina_xxxl",
            store_id="KC",
            name="Lesnina Globetka BB Cakovec",
            store_type="store",
            city="Cakovec",
            street_address="Globetka BB",
            zipcode="40000",
            items=products,
        )
    )

writer.finish()
log(
    f"archive written via {crawl_source}: "
    f"{writer.n_stores} store(s), {writer.n_products} product(s), "
    f"{writer.n_prices} price row(s)"
)
if writer.n_stores == 0:
    sys.exit("FATAL: no stores crawled; aborting the proof")

# ---------------------------------------------------------------------------
# Step 2: provision the scratch DB and make it importer-ready
# ---------------------------------------------------------------------------
log("\n== Step 2: provision scratch DB (private role, never the live DB) ==")
prov = provision_scratch(with_schema=True)
log(f"scratch database: {prov.database}")
log(f"scratch role:     {prov.role}")
# The DSN carries the per-run password; keep it out of the log (the
# _db_provision convention: passwords never written to a file).
log(
    f"DSN:              postgresql://{prov.role}:<password>@127.0.0.1:5432/{prov.database}"
)

# Durability is irrelevant for a scratch DB, and the importer inserts EANs
# one row at a time; without this the per-row fsync dominates the runtime
# (measured ~500-3,000 rows/min under load). Turn it off for the database.
su(f"ALTER DATABASE {prov.database} SET synchronous_commit = off")
log("synchronous_commit=off set for the scratch database")

# schema_ready.py requires the trigram index and the function proconfig,
# which psql.sql alone does not produce on a fresh database. Apply them.
su(
    "ALTER FUNCTION immutable_unaccent(text) SET search_path = public, pg_catalog",
    prov.database,
)
su(
    "CREATE INDEX IF NOT EXISTS idx_chain_products_name_trgm ON chain_products "
    "USING gin (lower(immutable_unaccent(name || ' ' || COALESCE(brand, ''))) "
    "gin_trgm_ops)",
    prov.database,
)
log("schema_ready requirements applied (proconfig + trigram index)")

# The private role needs DML on the tables postgres owns, and the minimal
# cjena.fold_runs mirror the importer's freshness gate (#129) writes to.
su(f"GRANT USAGE ON SCHEMA public TO {prov.role}", prov.database)
su(
    f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {prov.role}",
    prov.database,
)
su(
    f"GRANT USAGE, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {prov.role}",
    prov.database,
)
su("CREATE SCHEMA IF NOT EXISTS cjena", prov.database)
su(
    "CREATE TABLE IF NOT EXISTS cjena.fold_runs ("
    "chain_id INTEGER NOT NULL REFERENCES chains(id), "
    "price_date DATE NOT NULL, "
    "folded_at TIMESTAMPTZ NOT NULL, "
    "verdict TEXT NOT NULL, "
    "gate_reason TEXT, "
    "prices_in INTEGER, "
    "n_stores INTEGER, "
    "PRIMARY KEY (chain_id, price_date))",
    prov.database,
)
su(f"GRANT USAGE ON SCHEMA cjena TO {prov.role}", prov.database)
su(
    f"GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA cjena TO {prov.role}",
    prov.database,
)
log("grants + cjena.fold_runs mirror in place")

# ---------------------------------------------------------------------------
# Step 3: run the importer against the scratch DB
# ---------------------------------------------------------------------------
log("\n== Step 3: run the importer (DB_DSN -> scratch DB) ==")
env = dict(os.environ)
env["DB_DSN"] = prov.dsn
r = subprocess.run(
    ["uv", "run", "--frozen", "python", "-m", "service.db.import", str(DATE_DIR)],
    env=env,
    capture_output=True,
    text=True,
    timeout=3600,
    cwd=REPO,
)
log(f"importer exit code: {r.returncode}")
log("--- importer stdout+stderr (tail) ---")
tail = (r.stdout + r.stderr).splitlines()[-30:]
for line in tail:
    log(line)
if r.returncode != 0:
    log("FATAL: importer failed; keeping the scratch DB for inspection")
    log(f"scratch DB: {prov.database}  role: {prov.role}")
    sys.exit(1)

# ---------------------------------------------------------------------------
# Step 4: verify row counts
# ---------------------------------------------------------------------------
log("\n== Step 4: row counts in the scratch DB ==")
db = prov.database
checks = [
    ("chains", "SELECT count(*) FROM chains"),
    ("stores", "SELECT count(*) FROM stores"),
    ("products", "SELECT count(*) FROM products"),
    ("chain_products", "SELECT count(*) FROM chain_products"),
    ("prices", "SELECT count(*) FROM prices"),
    ("chain_prices (stats)", "SELECT count(*) FROM chain_prices"),
    ("chain_stats", "SELECT count(*) FROM chain_stats"),
    (
        "prices with special_price set",
        "SELECT count(*) FROM prices WHERE special_price IS NOT NULL",
    ),
    (
        "prices with anchor_price NULL",
        "SELECT count(*) FROM prices WHERE anchor_price IS NULL",
    ),
    (
        "prices with available NULL",
        "SELECT count(*) FROM prices WHERE available IS NULL",
    ),
    (
        "prices with available true/false",
        "SELECT count(*) FILTER (WHERE available) || '/' || "
        "count(*) FILTER (WHERE NOT available) FROM prices",
    ),
    (
        "fold_runs rows",
        "SELECT verdict || ' prices_in=' || prices_in || ' n_stores=' || n_stores "
        "FROM cjena.fold_runs",
    ),
]
failed = False
for label, sql in checks:
    try:
        log(f"{label}: {su(sql, db)}")
    except RuntimeError as err:
        log(f"{label}: QUERY FAILED ({err})")
        failed = True

# Sanity: the chain code and the store rows
log(f"chain code: {su('SELECT code FROM chains', db)}")
log(
    "store rows:\n"
    + su("SELECT code, type, address, city, zipcode FROM stores ORDER BY code", db)
)

# ---------------------------------------------------------------------------
# Step 5: cleanup
# ---------------------------------------------------------------------------
log("\n== Step 5: deprovision scratch DB and role ==")
deprovision(prov)
log("scratch DB and role dropped")
log("\nPROOF COMPLETE" if not failed else "\nPROOF COMPLETE WITH QUERY FAILURES")
sys.exit(1 if failed else 0)
