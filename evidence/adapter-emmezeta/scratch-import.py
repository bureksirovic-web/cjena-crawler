#!/usr/bin/env python3
"""Scratch-DB import proof for the emmezeta adapter (issue #514).

Replicates ``crawler.crawl.crawl_chain``'s output logic WITHOUT registering
emmezeta in CRAWLERS (the registry lane owns crawl.py):

1. provision a private scratch database + role (tests/_db_provision.py)
2. crawl emmezeta with EmmezetaCrawler + ChainWriter into
   ``<workdir>/<date>/emmezeta/``
3. run ``python -m service.db.import <workdir>/<date>`` with DB_DSN set to
   the scratch DSN ONLY — never the live cjena DB
4. verify row counts in the scratch DB
5. deprovision the scratch database and role

The scratch role/database passwords exist only in this process's memory; the
evidence file carries commands and row counts, never a password. The live
cjena database is never touched.

Usage (from the repo root):
    uv run --frozen python evidence/adapter-emmezeta/scratch-import.py
"""

from __future__ import annotations

import asyncio
import datetime
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

# tests/ has no __init__.py; load _db_provision by file path. It must be
# registered in sys.modules before exec_module: dataclasses._is_type looks
# the class's module up there (AttributeError otherwise on 3.13).
_spec = importlib.util.spec_from_file_location(
    "_db_provision", REPO_ROOT / "tests" / "_db_provision.py"
)
assert _spec is not None and _spec.loader is not None
_db_provision = importlib.util.module_from_spec(_spec)
sys.modules["_db_provision"] = _db_provision
_spec.loader.exec_module(_db_provision)

from crawler.store.emmezeta import EmmezetaCrawler  # noqa: E402
from crawler.store.output import ChainWriter  # noqa: E402


def redact(dsn: str) -> str:
    """Hide the password so the DSN is safe to put in the evidence file."""
    if "://" not in dsn:
        return dsn
    scheme, rest = dsn.split("://", 1)
    if "@" not in rest:
        return dsn
    creds, host = rest.split("@", 1)
    user = creds.split(":", 1)[0]
    return f"{scheme}://{user}:<redacted>@{host}"


def run(cmd: list[str], env: dict[str, str] | None = None) -> int:
    printable = " ".join(cmd)
    if env and "DB_DSN" in env:
        printable += f"   (DB_DSN={redact(env['DB_DSN'])})"
    print(f"\n$ {printable}", flush=True)
    return subprocess.run(cmd, env=env, cwd=REPO_ROOT).returncode


async def count_rows(dsn: str) -> dict[str, int]:
    import asyncpg

    counts: dict[str, int] = {}
    conn = await asyncpg.connect(dsn)
    try:
        for table in ("chains", "stores", "products", "chain_products", "prices"):
            try:
                n = await conn.fetchval(f"SELECT COUNT(*) FROM {table}")
                counts[table] = int(n)
            except asyncpg.UndefinedTableError:
                counts[table] = 0
    finally:
        await conn.close()
    return counts


def grant_scratch_role(prov) -> None:
    """Complete the schema bootstrap for the private scratch role.

    ``provision_scratch(with_schema=True)`` applies psql.sql as the postgres
    superuser (step 1), but two objects still fail because of the documented
    upstream defect (issue #6/#7, see ops/apply_schema.sh in cjena-hr):

      * ``CREATE OR REPLACE FUNCTION immutable_unaccent`` resets the function's
        ``proconfig``, so its ``search_path`` is not pinned;
      * the trigram index ``idx_chain_products_name_trgm`` cannot be built while
        ``unaccent(...)`` is unresolved inside the inlined index expression.

    So we re-apply the workaround and build the index, exactly as
    ops/apply_schema.sh steps 2 and 3 do, as the superuser. Then we grant the
    private role rights to write the resulting objects. Granting on a throwaway
    database to its own private role is safe and never ALTERs the shared
    cjena_rw / cjena_ro / cjena_reg roles.
    """
    db = prov.database
    role = prov.role

    # Step 2: pin the function search_path (the workaround).
    _db_provision._pg(
        "ALTER FUNCTION public.immutable_unaccent(text) "
        "SET search_path = public, pg_catalog;",
        database=db,
    )
    # Step 3: build the trigram index now that proconfig is set.
    _db_provision._pg(
        "CREATE INDEX IF NOT EXISTS idx_chain_products_name_trgm "
        "ON chain_products USING gin "
        "(lower(immutable_unaccent(name || ' ' || COALESCE(brand, ''))) "
        "gin_trgm_ops);",
        database=db,
    )

    # Give the private role rights to write the schema objects it owns.
    _db_provision._pg(f"GRANT USAGE, CREATE ON SCHEMA public TO {role}", database=db)
    _db_provision._pg(
        f"GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES "
        f"IN SCHEMA public TO {role}",
        database=db,
    )
    _db_provision._pg(
        f"GRANT USAGE, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {role}",
        database=db,
    )


def main() -> int:
    date = datetime.date.today()
    workdir = Path("/tmp/emmezeta-scratch-import") / f"{date:%Y-%m-%d}"
    chain_dir = workdir / "emmezeta"

    print("=" * 72)
    print("emmezeta scratch-DB import proof (issue #514)")
    print(f"crawl date: {date:%Y-%m-%d}")
    print("=" * 72)

    # 1. Provision the scratch database + private role, and build the schema
    #    as the postgres superuser (the private role cannot create extensions).
    prov = _db_provision.provision_scratch(with_schema=True)
    print(f"\nProvisioned scratch DB: {prov.database}")
    print(f"Scratch role:           {prov.role}")
    print(f"DSN (redacted):         {redact(prov.dsn)}")
    grant_scratch_role(prov)
    print("Granted the private role write rights on the schema objects.")

    crawl_rc = 1
    import_rc = 1
    counts: dict[str, int] = {}
    try:
        # 2. Replicate crawl_chain: instantiate the crawler directly (no
        #    CRAWLERS registration), stream stores into a ChainWriter.
        #    Skipped when the chain dir already holds a completed crawl (the
        #    ~400 MB download is not repeated across proof re-runs).
        have_crawl = all(
            (chain_dir / f).exists()
            for f in ("stores.csv", "products.csv", "prices.csv")
        )
        if have_crawl:
            print("\n--- crawl: reusing existing chain dir, not re-downloading ---")
            crawl_rc = 0
        else:
            print("\n--- crawl (replicating crawler.crawl.crawl_chain) ---")
            crawler = EmmezetaCrawler()
            writer = ChainWriter(chain_dir)
            stores = crawler.iter_stores(date)
            try:
                while True:
                    try:
                        store = next(stores)
                    except StopIteration:
                        break
                    except Exception as err:  # keep stores delivered before failure
                        print(f"store stream ended early: {err}")
                        break
                    writer.add(store)
                    print(f"  + store {store.store_id}: {len(store.items)} products")
            finally:
                stores.close()

            if not writer.n_stores:
                print("ERROR: no stores crawled")
                return 1
            writer.finish()
            print(
                f"\nCrawl done: {writer.n_stores} stores, "
                f"{writer.n_products} products, {writer.n_prices} price rows"
            )
            crawl_rc = 0

        # 3. Import into the scratch DB ONLY.
        print("\n--- import (DB_DSN -> scratch DB only) ---")
        env = dict(os.environ)
        env["DB_DSN"] = prov.dsn
        import_rc = run(
            [
                sys.executable,
                "-m",
                "service.db.import",
                str(workdir),
                "--skip-stats",
            ],
            env=env,
        )
        print(f"importer exit code: {import_rc}")

        # 4. Verify row counts in the scratch DB.
        print("\n--- row counts in scratch DB ---")
        counts = asyncio.run(count_rows(prov.dsn))
        for table, n in counts.items():
            print(f"  {table:15s} {n}")
    finally:
        # 5. Best-effort cleanup.
        _db_provision.deprovision(prov)
        print("\nDeprovisioned scratch database and role.")

    ok = crawl_rc == 0 and import_rc == 0 and counts.get("prices", 0) > 0
    print("\n" + "=" * 72)
    print(f"RESULT: {'PASS' if ok else 'FAIL'}")
    print("=" * 72)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
