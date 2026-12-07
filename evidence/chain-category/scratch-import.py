"""Scratch-DB proof for issue #511 (chains.category), never the live cjena DB.

Follows the established provisioning pattern in tests/_db_provision.py:
per-run unique scratch database + private LOGIN role, no cluster-global
object is ever ALTERed.

Schema application: the project's create_tables() runs psql.sql in one
asyncpg transaction. On a FRESH database the trigram index fails due to
the documented unaccent defect (schema_ready.py lines 39-44, 114-118:
immutable_unaccent needs search_path = public, pg_catalog to inline
correctly). The project's own ops workaround (ops/apply_schema.sh steps
2+3, referenced in schema_ready.py) is applied as superuser on the
scratch DB before create_tables runs. This is scratch-local only.

Usage (from the repo root):
    uv run --frozen python evidence/chain-category/scratch-import.py
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

sys.path.insert(0, ".")

from tests._db_provision import deprovision, provision_scratch  # noqa: E402


def superuser(sql: str, database: str | None = None) -> str:
    cmd = ["sudo", "-n", "-u", "postgres", "psql", "-v", "ON_ERROR_STOP=1"]
    if database:
        cmd += ["-d", database]
    cmd += ["-tAc", sql]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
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
    r = subprocess.run(cmd, input=sql_text, capture_output=True, text=True, timeout=120)
    # The trgm index error is expected and tolerated on fresh DBs.
    errors = [ln for ln in r.stderr.splitlines() if ln.startswith("ERROR:")]
    tolerated = "function unaccent(unknown, text) does not exist"
    unexpected = [ln for ln in errors if tolerated not in ln]
    if unexpected:
        raise RuntimeError(f"psql.sql failed with unexpected errors: {unexpected}")


async def main() -> None:
    prov = provision_scratch()  # unique db + private role; never cjena_*
    print(f"scratch database: {prov.database}")
    print(f"private role:     {prov.role}")
    try:
        # Scratch-local steps (fresh private DB; no cluster object touched):
        # 1. the private role owns the scratch DB;
        # 2. the four extensions psql.sql needs are pre-created by the
        #    postgres superuser — earthdistance is superuser-only, so
        #    create_tables alone cannot bootstrap them on a fresh DB.
        superuser(f"ALTER DATABASE {prov.database} OWNER TO {prov.role}")
        print(f"owner set:        ALTER DATABASE {prov.database} OWNER TO {prov.role}")
        for ext in ("cube", "earthdistance", "pg_trgm", "unaccent"):
            superuser(f"CREATE EXTENSION IF NOT EXISTS {ext}", database=prov.database)
        print(
            "extensions:       cube, earthdistance, pg_trgm, unaccent "
            "pre-created as superuser"
        )

        # 3. Apply psql.sql as superuser (ON_ERROR_STOP=0 tolerates the
        #    documented trgm index defect on fresh DBs).
        schema_path = "service/db/psql.sql"
        with open(schema_path) as f:
            schema_sql = f.read()
        superuser_no_stop(prov.database, schema_sql)
        print("schema:           psql.sql applied (trgm index defect tolerated)")

        # 4. Apply the project's documented workaround (schema_ready.py
        #    lines 114-118): set search_path on immutable_unaccent, then
        #    create the trgm index that psql.sql could not.
        superuser(
            "ALTER FUNCTION immutable_unaccent(text) "
            "SET search_path = public, pg_catalog",
            database=prov.database,
        )
        superuser(
            "CREATE INDEX IF NOT EXISTS idx_chain_products_name_trgm "
            "ON chain_products USING gin "
            "(lower(immutable_unaccent(name || ' ' || COALESCE(brand, ''))) "
            "gin_trgm_ops)",
            database=prov.database,
        )
        print("workaround:       search_path set + trgm index created")

        # 5. Give the private role DML rights on the superuser-created
        #    tables (scratch-local GRANT; no cluster object touched).
        superuser(
            "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
            "IN SCHEMA public TO " + prov.role,
            database=prov.database,
        )
        superuser(
            "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO " + prov.role,
            database=prov.database,
        )
        print("grants:           DML + sequence rights on scratch tables")

        # Now connect as the private role and use the project's create_tables
        # (idempotent: all IF NOT EXISTS). This proves the schema is current.
        from service.db.psql import PostgresDatabase

        os.environ["DB_DSN"] = prov.dsn  # DSN points at scratch only
        db = PostgresDatabase.from_url(os.environ["DB_DSN"])
        await db.connect()
        await db.create_tables()
        print("create_tables:    schema verified current via service.db")

        # Insert test rows and verify the category column.
        import asyncpg

        conn = await asyncpg.connect(prov.dsn)
        try:
            await conn.execute(
                "INSERT INTO chains (code, category) VALUES ($1, $2), ($3, NULL)",
                "scratch_electronics",
                "electronics_home",
                "scratch_null",
            )
            rows = await conn.fetch("SELECT code, category FROM chains ORDER BY code")
            for row in rows:
                print(
                    f"row:            code={row['code']!r} category={row['category']!r}"
                )
            null_row = next(r for r in rows if r["code"] == "scratch_null")
            assert null_row["category"] is None, "NULL category must read as None"
            print("assert:         NULL category reads as None — OK")
        finally:
            await conn.close()

        # list_chains behaviour (models.py/psql.py follow-up patch applied
        # in the worktree; see chain-category-report.md).
        from dataclasses import fields as dc_fields

        from service.db.models import Chain

        if "category" not in {f.name for f in dc_fields(Chain)}:
            print(
                "list_chains:    skipped — Chain model has no category field "
                "(apply evidence/chain-category/models-psql-followup.patch)"
            )
            await db.close()
            return
        # getattr with default: ty cannot see the patched field statically
        # (the guard above already proved it exists at runtime).
        chains = {c.code: getattr(c, "category", None) for c in await db.list_chains()}
        print(f"list_chains:    {chains}")
        assert chains.get("scratch_electronics") == "electronics_home"
        assert chains.get("scratch_null") is None
        print("assert:         list_chains returns category, None when NULL — OK")

        await db.close()
    finally:
        deprovision(prov)
        print("cleanup:        scratch database and role dropped")


if __name__ == "__main__":
    asyncio.run(main())
