#!/usr/bin/env python3
"""
Scratch-DB import proof for the JYSK adapter (issue bureksirovic-web/cjena-hr#521).

Provisions a private scratch database (tests/_db_provision.py pattern), runs
the JYSK crawler directly (NOT registered in CRAWLERS; the registry lane owns
crawler/crawl.py), limits the run to a handful of stores, writes the archive
with ChainWriter exactly as crawl_chain does, runs service/db/import.py against
the scratch DB via DB_DSN, and verifies row counts. NEVER touches the live
cjena DB.

Usage: uv run python evidence/adapter-jysk/scratch-import.py
"""

import asyncio
import datetime
import itertools
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from _db_provision import ScratchProvision, deprovision, provision_scratch  # noqa: E402

from crawler.store.jysk import JyskCrawler  # noqa: E402
from crawler.store.output import ChainWriter  # noqa: E402

# Limitation: a handful of stores, not all 74. Each store file is ~1.2 MB and
# the crawler paces requests at 2 s, so the full run would take minutes; this
# proof checks the import path, not the full download.
MAX_STORES = 3

ARCHIVE_DATE = datetime.date(2026, 12, 7)


def _fixup_scratch_schema(provision: ScratchProvision) -> None:
    """Bring the scratch schema to the state the importer expects.

    provision_scratch(with_schema=True) applies service/db/psql.sql as the
    postgres superuser. That leaves two known gaps (the same ones
    ops/apply_schema.sh exists for) and leaves the tables owned by postgres:

    1. immutable_unaccent needs a pinned search_path, or the trigram index
       expression cannot resolve unaccent() when inlined.
    2. idx_chain_products_name_trgm could not be created by psql.sql itself
       (the unaccent defect), so it is created here after (1).
    3. The importer's role deliberately lacks DDL rights (issue #58); it only
       needs DML, so the scratch role is granted the same.
    4. ``cjena.fold_runs`` (issue #129 freshness gate) exists only in the
       live DB, applied out-of-band; a minimal copy is created here so the
       importer's best-effort freshness write is exercised too.
    """
    sql = f"""
        ALTER FUNCTION public.immutable_unaccent(text)
            SET search_path = public, pg_catalog;
        CREATE INDEX IF NOT EXISTS idx_chain_products_name_trgm
          ON chain_products
          USING gin (lower(immutable_unaccent(name || ' ' || COALESCE(brand, ''))) gin_trgm_ops);
        CREATE SCHEMA IF NOT EXISTS cjena;
        CREATE TABLE IF NOT EXISTS cjena.fold_runs (
            chain_id INTEGER NOT NULL REFERENCES chains(id),
            price_date DATE NOT NULL,
            folded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            verdict TEXT NOT NULL,
            gate_reason TEXT,
            prices_in INTEGER,
            n_stores INTEGER,
            UNIQUE (chain_id, price_date)
        );
        GRANT USAGE ON SCHEMA cjena TO {provision.role};
        GRANT SELECT, INSERT, UPDATE ON cjena.fold_runs TO {provision.role};
        GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {provision.role};
        GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {provision.role};
        GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO {provision.role};
    """
    r = subprocess.run(
        [
            "sudo",
            "-n",
            "-u",
            "postgres",
            "psql",
            "-d",
            provision.database,
            "-v",
            "ON_ERROR_STOP=1",
            "-q",
            "-c",
            sql,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if r.returncode != 0:
        raise RuntimeError(f"schema fix-up failed: {r.stderr.strip()}")
    print("schema fix-up applied (search_path pin, trigram index, DML grants)")


def _verify_rows(provision: ScratchProvision) -> None:
    """Print row counts from the scratch DB after the import."""
    queries = {
        "chains (code='jysk')": "SELECT count(*) FROM chains WHERE code = 'jysk'",
        "stores": "SELECT count(*) FROM stores s JOIN chains c ON s.chain_id = c.id WHERE c.code = 'jysk'",
        "chain_products": "SELECT count(*) FROM chain_products cp JOIN chains c ON cp.chain_id = c.id WHERE c.code = 'jysk'",
        "prices": "SELECT count(*) FROM prices p JOIN chain_products cp ON p.chain_product_id = cp.id JOIN chains c ON cp.chain_id = c.id WHERE c.code = 'jysk'",
        "chain_prices (stats)": "SELECT count(*) FROM chain_prices cp JOIN chain_products cpp ON cp.chain_product_id = cpp.id JOIN chains c ON cpp.chain_id = c.id WHERE c.code = 'jysk'",
        "cjena.fold_runs": "SELECT verdict, prices_in, n_stores FROM cjena.fold_runs fr JOIN chains c ON fr.chain_id = c.id WHERE c.code = 'jysk'",
        "sale rows (special_price)": "SELECT count(*) FROM prices p JOIN chain_products cp ON p.chain_product_id = cp.id JOIN chains c ON cp.chain_id = c.id WHERE c.code = 'jysk' AND p.special_price IS NOT NULL",
        "available rows": "SELECT count(*) FROM prices p JOIN chain_products cp ON p.chain_product_id = cp.id JOIN chains c ON cp.chain_id = c.id WHERE c.code = 'jysk' AND p.available IS NOT NULL",
        "anchor rows": "SELECT count(*) FROM prices p JOIN chain_products cp ON p.chain_product_id = cp.id JOIN chains c ON cp.chain_id = c.id WHERE c.code = 'jysk' AND p.anchor_price IS NOT NULL",
    }
    print("--- row counts in the scratch DB ---")
    for label, sql in queries.items():
        r = subprocess.run(
            [
                "sudo",
                "-n",
                "-u",
                "postgres",
                "psql",
                "-d",
                provision.database,
                "-tAc",
                sql,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        print(f"{label}: {r.stdout.strip() or '(error: ' + r.stderr.strip() + ')'}")


def main() -> int:
    ok = False
    provision = provision_scratch(with_schema=True)
    print(f"provisioned scratch DB: {provision.database}")
    print(f"role: {provision.role}")

    try:
        _fixup_scratch_schema(provision)

        # Crawl directly with the crawler, limited to MAX_STORES stores.
        # The chain is NOT registered in CRAWLERS (the registry lane owns
        # crawler/crawl.py); the crawler is instantiated directly, and the
        # archive is written with ChainWriter exactly as crawl_chain does.
        crawler = JyskCrawler()
        archive_root = ROOT / "evidence" / "adapter-jysk" / "scratch-archive"
        writer = ChainWriter(archive_root / ARCHIVE_DATE.isoformat() / "jysk")
        stores = crawler.iter_stores(ARCHIVE_DATE)
        try:
            for store in itertools.islice(stores, MAX_STORES):
                writer.add(store)
        finally:
            stores.close()
        writer.finish()
        print(
            f"archive written: {writer.n_stores} stores, "
            f"{writer.n_prices} prices, {writer.n_products} products"
        )

        # Run the importer against the scratch DB only: DB_DSN points at the
        # provisioned database, never the live cjena DB.
        import os
        from importlib import import_module

        os.environ["DB_DSN"] = provision.dsn
        # "import" is a reserved word; load the module by name.
        importer = import_module("service.db.import")

        # importer.main() parses sys.argv; give it the archive root.
        sys.argv = ["import.py", str(archive_root / ARCHIVE_DATE.isoformat())]
        rc = asyncio.run(importer.main())
        print(f"importer exit code: {rc}")

        _verify_rows(provision)
        ok = rc == 0
        return 0 if ok else 1
    finally:
        deprovision(provision)
        print("deprovisioned scratch DB")
        # The archive CSVs are regenerable; the evidence file carries the
        # counts, so the repo stays light. Kept on failure for inspection.
        if ok:
            import shutil

            shutil.rmtree(
                ROOT / "evidence" / "adapter-jysk" / "scratch-archive",
                ignore_errors=True,
            )


if __name__ == "__main__":
    raise SystemExit(main())
