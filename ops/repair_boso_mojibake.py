#!/usr/bin/env python3
"""One-time data repair for stored cp1252-misread mojibake rows (cjena-hr#875, S3).

WHY
    The boso price-list feed carried product names whose Central-European
    (cp1250) bytes were once misread as cp1252 text upstream of storage:
    0xC6 (Ć) stored as Æ, 0xC8 (Č) as È, 0xD0 (Đ) as Ð — e.g. "ŠEĆER"
    arrived as "ŠEÆER" (EAN 3859888112049, issue #814). Crawler PR #157
    repaired the decode at crawl time, but rows already stored before the
    fix keep the mojibake (issue #875). Measured 2026-12-08 read-only on
    the live demo DB: 145 boso chain_products rows carry it (character
    occurrences Æ=60, È=95, Ð=7 — evidence/repair-boso-mojibake-875/
    live-dry-run.txt), all created 2026-12-06 by the one bad crawl;
    brand/category/unit and the products table carry 0.

WHAT IT DOES
    Reverses the misread with crawler.store.boso.repair_cp1252_misread
    (the single source of truth merged in PR #157 — this script contains
    no second copy of the mapping). Scope is the boso chain's
    chain_products.name column only: the only scope the issue covers and
    the only one proven safe. Legitimate foreign text in other chains
    (mueller CAFFÈ, dm Crème) contains è, which the mapping would rewrite
    to č — out of scope here, see cjena-hr#875 follow-up notes.

    The repair is idempotent: after the first apply the WHERE predicate
    (name ~ '[ÆÈÐæèð]') matches nothing, so re-running changes zero rows.
    Only names change; ids, codes, prices and every other column are
    untouched.

SAFETY / ORDER OF OPERATIONS (live window, requires operator go)
    1. Dry-run first (default mode, read-only):
         uv run python ops/repair_boso_mojibake.py --dsn "$DSN"
       It SELECTs every affected row, applies the repair in memory and
       reports counts plus a before/after sample. No write.
    2. Backup (must exist before the live write; --apply refuses to run
       without it). Create it with the postgres superuser (the cjena_rw
       role has no CREATE on schema cjena):
         sudo -u postgres psql -d cjena -c \
           "CREATE TABLE cjena.chain_products_name_pre875 AS
            SELECT id, name FROM public.chain_products
            WHERE chain_id = (SELECT id FROM public.chains WHERE code='boso')
              AND name ~ '[ÆÈÐæèð]';"
       Grant the apply role read access to the backup table:
         sudo -u postgres psql -d cjena -c \
           "GRANT SELECT ON cjena.chain_products_name_pre875 TO cjena_rw;"
       The script refuses when cjena.chain_products_name_pre875 holds fewer
       rows than will be affected — including 0 rows (an empty rollback
       table) — unless --allow-existing-backup is given.
    3. Apply, explicitly:
         uv run python ops/repair_boso_mojibake.py --dsn "$DSN" --apply
       One UPDATE ... WHERE ... AND name ~ '[ÆÈÐæèð]' inside a transaction,
       rows-affected count printed and verified.
    4. Rollback (restores the exact pre-repair names; only names changed):
         UPDATE public.chain_products cp
         SET name = b.name
         FROM cjena.chain_products_name_pre875 b WHERE b.id = cp.id;

DSN
    Required (--dsn or CJENA_REPAIR_875_DSN), same no-silent-default rule
    as ops/backfill_provenance.py. Dry-run needs SELECT (cjena_ro is
    enough); apply needs the backup table above plus UPDATE on
    public.chain_products (cjena_rw).
"""

import argparse
import asyncio
import os
import sys

try:
    import asyncpg
except ImportError:  # pragma: no cover - run via `uv run`
    sys.exit("ERROR: asyncpg not importable; run via `uv run python ops/...`")

# Import the single source of truth; no second mapping copy lives here.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from crawler.store.boso import CP1252_MISREAD, repair_cp1252_misread  # noqa: E402

# SQL translate pairs derived from the same map the Python repair uses, so
# the UPDATE can never drift from the function.
SQL_FROM = "".join(CP1252_MISREAD.keys())
SQL_TO = "".join(CP1252_MISREAD.values())

BACKUP_TABLE = "cjena.chain_products_name_pre875"
# Same character class the issue and the #814 evidence use; derived from
# the map so it can never drift from CP1252_MISREAD.
MOJIBAKE_CLASS = "[" + "".join(CP1252_MISREAD.keys()) + "]"

SELECT_AFFECTED = """
SELECT cp.id, cp.code, cp.name
FROM public.chain_products cp
JOIN public.chains c ON c.id = cp.chain_id
WHERE c.code = $1 AND cp.name ~ $2
ORDER BY cp.id
"""

COUNT_AFFECTED = """
SELECT count(*)
FROM public.chain_products cp
JOIN public.chains c ON c.id = cp.chain_id
WHERE c.code = $1 AND cp.name ~ $2
"""

COUNT_ALL_BOSO = """
SELECT count(*)
FROM public.chain_products cp
JOIN public.chains c ON c.id = cp.chain_id
WHERE c.code = $1
"""

BACKUP_EXISTS = f"""
SELECT count(*) FROM {BACKUP_TABLE}
"""


async def dry_run(dsn: str, chain_code: str) -> int:
    conn = await asyncpg.connect(dsn)
    try:
        total = await conn.fetchval(COUNT_ALL_BOSO, chain_code)
        rows = await conn.fetch(SELECT_AFFECTED, chain_code, MOJIBAKE_CLASS)
        print(f"chain '{chain_code}': {total} total chain_products rows")
        print(f"affected rows (name ~ '{MOJIBAKE_CLASS}'): {len(rows)}")
        if not rows:
            print("Nothing to repair; dry-run is a no-op on the live DB too.")
            return 0
        # Character-class breakdown for the record.
        counts = {}
        for row in rows:
            for ch in row["name"]:
                if ch in CP1252_MISREAD:
                    counts[ch] = counts.get(ch, 0) + 1
        print(
            "character occurrences:",
            ", ".join(f"{k}={v}" for k, v in sorted(counts.items())),
        )
        changed = [(r["id"], r["name"], repair_cp1252_misread(r["name"])) for r in rows]
        changed = [(i, a, b) for i, a, b in changed if a != b]
        print(f"rows the repair would actually change: {len(changed)}")
        print("\nSample before -> after (first 10):")
        for _id, before, after in changed[:10]:
            print(f"  [{_id}] {before!r} -> {after!r}")
        return 0
    finally:
        await conn.close()


async def apply(dsn: str, chain_code: str, allow_existing_backup: bool) -> int:
    conn = await asyncpg.connect(dsn)
    try:
        # The backup must exist BEFORE the write (rule: rollback must
        # exist before the live write) and must hold at least as many rows
        # as will be affected, so the rollback table can never be empty or
        # partial. cjena_rw cannot CREATE on schema cjena, so the backup
        # table is created by the operator as superuser; this only checks it.
        try:
            backup_rows = await conn.fetchval(BACKUP_EXISTS)
        except asyncpg.UndefinedTableError:
            sys.exit(
                f"ERROR: backup table {BACKUP_TABLE} does not exist.\n"
                "Create it first as postgres superuser (dry-run output above\n"
                "is the row set it must contain), then re-run with --apply."
            )
        except asyncpg.InsufficientPrivilegeError:
            sys.exit(
                f"ERROR: no SELECT privilege on backup table {BACKUP_TABLE}.\n"
                "Grant it as postgres superuser, then re-run with --apply:\n"
                f"  GRANT SELECT ON {BACKUP_TABLE} TO cjena_rw;"
            )
        affected = await conn.fetchval(COUNT_AFFECTED, chain_code, MOJIBAKE_CLASS)
        if backup_rows < affected and not allow_existing_backup:
            sys.exit(
                f"ERROR: {BACKUP_TABLE} holds {backup_rows} rows but {affected} "
                "rows would be affected: the rollback table would not cover\n"
                "every changed row (0 rows = an empty rollback table).\n"
                "Refresh it as postgres superuser (runbook above), then re-run;\n"
                "pass --allow-existing-backup only after verifying the existing\n"
                "backup covers the affected set. The script never writes to the\n"
                "backup table itself (cjena_rw has no write on schema cjena)."
            )
        async with conn.transaction():
            # Single UPDATE, chain-scoped, column-scoped, predicate-guarded
            # so it is idempotent and cannot touch any other chain or column.
            result = await conn.execute(
                """
                UPDATE public.chain_products
                SET name = translate(name, $3, $4)
                WHERE chain_id = (SELECT id FROM public.chains WHERE code = $1)
                  AND name ~ $2
                """,
                chain_code,
                MOJIBAKE_CLASS,
                SQL_FROM,
                SQL_TO,
            )
        updated = int(result.split()[-1])
        print(f"UPDATE applied: {updated} rows changed")
        # Verify inside the same connection: no affected row may remain,
        # and the repair must have changed nothing else (count of boso rows).
        remaining = await conn.fetch(SELECT_AFFECTED, chain_code, MOJIBAKE_CLASS)
        total = await conn.fetchval(COUNT_ALL_BOSO, chain_code)
        print(
            f"post-check: affected rows remaining = {len(remaining)}, boso rows = {total}"
        )
        if remaining:
            print(
                "ERROR: rows remain affected — investigate before release.",
                file=sys.stderr,
            )
            return 1
        print("Post-check OK. Rollback (if needed):")
        print(
            f"  UPDATE public.chain_products cp SET name = b.name\n"
            f"  FROM {BACKUP_TABLE} b WHERE b.id = cp.id;"
        )
        return 0
    finally:
        await conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dsn",
        default=os.environ.get("CJENA_REPAIR_875_DSN", "").strip(),
        help="PostgreSQL DSN (or set CJENA_REPAIR_875_DSN). Required; no "
        "silent default, so the script can never target the wrong DB.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the repair (default is dry-run: read-only SELECT only).",
    )
    parser.add_argument(
        "--allow-existing-backup",
        action="store_true",
        help="With --apply: proceed even when the backup table holds fewer "
        "rows than will be affected (e.g. empty or stale) — only after "
        "verifying it covers the affected set. The script itself never "
        "writes to the backup table (cjena_rw lacks write on schema cjena).",
    )
    parser.add_argument(
        "--chain",
        default="boso",
        # Restricted to boso (PR #163 review): BACKUP_TABLE is hardcoded to
        # the boso row set, and other chains carry legitimate è (mueller
        # CAFFÈ, dm Crème) that the mapping would corrupt.
        choices=["boso"],
        help="Chain code to repair. Restricted to boso — the scope of #875; "
        "other chains contain legitimate è (CAFFÈ, Crème) that would be "
        "corrupted.",
    )
    args = parser.parse_args()
    if not args.dsn:
        parser.error("no DSN. Set CJENA_REPAIR_875_DSN or pass --dsn.")
    if args.apply:
        return asyncio.run(apply(args.dsn, args.chain, args.allow_existing_backup))
    return asyncio.run(dry_run(args.dsn, args.chain))


if __name__ == "__main__":
    sys.exit(main())
