#!/usr/bin/env python3
"""Purge chain-internal test/sample articles from an existing catalog DB
(cjena-hr#845, S2, data).

WHY
    The ingest-side filters added for #845 (bipa keep_row test-article drop;
    trgocentar/djelo_vodice all-zero-barcode drop; importer sample-EAN
    blocklist) stop the offenders from entering the catalog on FUTURE crawls.
    The importer never deletes stale rows (service/db/import.py is upsert-
    only), so the rows ALREADY in the database — the measured 278 bipa TEST
    rows, the all-zero-EAN product pages (BOCA ŽABA 0,20, KNJIGA RAZNA) and
    the cellophane sample EAN 8999999999971 — keep occupying search top slots
    and resolving as real products until they are purged once. This script
    is that one-time cleanup; it is idempotent (a second run finds nothing).

WHAT IT DELETES (the same conservative predicates as the ingest filters)
    1. bipa internal test articles: chain bipa, name matching the anchored
       test-article families (VVA/VJVA TEST, TEST ARTIKL, TEST <digit>,
       SKUP TEST) AND no available price row (mirrors the keep_row double
       condition — a real product bipa marks available survives).
    2. all-zero-barcode sample slots: chains trgocentar/djelo_vodice only
       (the chains #845 measured; lesnina_xxxl publishes all-zeros for REAL
       products and is deliberately NOT in this list), product EAN all zeros.
    3. known sample-slot EANs: every chain_product whose product EAN is in
       common.barcodes.KNOWN_SAMPLE_EANS (currently 8999999999971, the
       cellophane sample "PAPIR CELOFAN-UZORAK").
    After the chain_products rows are gone, products rows that are now
    orphaned AND carry a sample EAN (known-sample or all-zero) are deleted
    too, so /v2/products/<ean>/ no longer resolves them. Orphaned rows with
    any other EAN are kept (only sample-slot EANs are purged at the products
    level).

SAFETY
    * Dry run is the DEFAULT: it only reads and prints the plan.
    * --apply writes, in ONE transaction (all-or-nothing), in FK order:
      prices, chain_prices, cjena.price_spans, chain_products, then the
      orphaned sample products rows (cjena.chain_weekly first). All FKs to
      these tables are NO ACTION, so the order is mandatory.
    * cjena.price_spans / cjena.chain_weekly are deleted only when the table
      exists (to_regclass check) — a public-schema-only database skips them.
    * DSN is REQUIRED (CJENA_PURGE_DSN or --dsn); the script refuses to run
      without it, same guard as scripts/backfill_freshness.py. --apply needs
      a read-write role (cjena_rw); a dry run works with cjena_ro.

USAGE
    Dry run (default — writes nothing, prints the plan)::

        CJENA_PURGE_DSN=... uv run python scripts/purge_sample_articles.py

    Apply (single transaction)::

        CJENA_PURGE_DSN=... uv run python scripts/purge_sample_articles.py --apply

EXIT CODES
    0  plan complete (dry run) or rows deleted (apply); an empty plan is 0.
    1  misconfiguration: missing DSN, or a dry run/apply privilege problem.
"""

import argparse
import asyncio
import importlib
import logging
import os
import sys
from pathlib import Path

import asyncpg

# Make the repo root importable when the script is run directly.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Repo module loaded after the sys.path bootstrap (same pattern as
# scripts/backfill_freshness.py, which loads service.db.import the same way).
_barcodes = importlib.import_module("common.barcodes")
KNOWN_SAMPLE_EANS = _barcodes.KNOWN_SAMPLE_EANS

logger = logging.getLogger("purge_sample_articles")

# Chains whose all-zero barcodes #845 measured as sample slots. Deliberately
# narrow: lesnina_xxxl publishes 0000000000000 for REAL products (its fixture
# pins "all-zeros kept as published"), so it is NOT here. bure/plodine
# all-zero rows were observed but are not named in #845 and are left alone
# pending chain evidence.
ALL_ZERO_SLOT_CHAINS = ("trgocentar", "djelo_vodice")

# Postgres ARE spelling of the bipa test-article name families. Word boundary
# is \y in Postgres (Python's \b); the equivalence is pinned by
# tests/test_purge_sample_articles_845.py against fixture rows.
BIPA_TEST_NAME_RE = r"^(VVA|VJVA) TEST\y|^TEST ARTIKL\y|^TEST [0-9]|^SKUP TEST\y"

# Select the offender chain_products rows, labelled by category. One query
# serves the dry run and the apply. ($1/$2/$3 are SQL positional parameters,
# not Python format fields.)
OFFENDERS_SQL = """
SELECT cp.id,
       c.code AS chain_code,
       cp.code AS article_code,
       cp.name,
       p.ean,
       CASE
           WHEN c.code = 'bipa'
                AND cp.name ~* $1
                AND NOT EXISTS (
                    SELECT 1 FROM public.prices pr
                    WHERE pr.chain_product_id = cp.id AND pr.available
                )
               THEN 'bipa_test_article'
           WHEN c.code = ANY($2) AND p.ean ~ '^0+$'
               THEN 'all_zero_slot'
           WHEN p.ean = ANY($3)
               THEN 'known_sample_ean'
           ELSE NULL
       END AS category
FROM public.chain_products cp
JOIN public.chains c ON c.id = cp.chain_id
LEFT JOIN public.products p ON p.id = cp.product_id
WHERE c.code = 'bipa'
      AND cp.name ~* $1
      AND NOT EXISTS (
          SELECT 1 FROM public.prices pr
          WHERE pr.chain_product_id = cp.id AND pr.available
      )
   OR c.code = ANY($2) AND p.ean ~ '^0+$'
   OR p.ean = ANY($3)
"""

# products rows that are orphaned AND carry a sample EAN (known-sample or
# all-zero). Run AFTER the chain_products deletes: NOT EXISTS is what makes
# shared all-zero EANs (e.g. one still referenced by a non-slot chain) safe.
ORPHAN_SAMPLE_PRODUCTS_SQL = """
SELECT p.id, p.ean, p.name
FROM public.products p
WHERE (p.ean = ANY($1) OR p.ean ~ '^0+$')
  AND NOT EXISTS (
      SELECT 1 FROM public.chain_products cp WHERE cp.product_id = p.id
  )
"""


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Purge chain test/sample articles (cjena-hr#845). "
        "Dry run by default; --apply writes in one transaction."
    )
    parser.add_argument(
        "--dsn",
        default=os.environ.get("CJENA_PURGE_DSN"),
        help="PostgreSQL DSN (default: $CJENA_PURGE_DSN). Required.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually delete (default: dry run, reads only).",
    )
    return parser.parse_args(argv)


async def _table_exists(conn: asyncpg.Connection, name: str) -> bool:
    found = await conn.fetchval("SELECT to_regclass($1)", name)
    return found is not None


async def _run(args: argparse.Namespace) -> int:
    if not args.dsn:
        logger.error(
            "No DSN: set CJENA_PURGE_DSN or pass --dsn "
            "(see scripts/backfill_freshness.py for the credential pattern)."
        )
        return 1

    try:
        conn = await asyncpg.connect(args.dsn)
    except Exception as e:
        logger.error(f"Cannot connect: {e}")
        return 1

    try:
        offenders = await conn.fetch(
            OFFENDERS_SQL,
            BIPA_TEST_NAME_RE,
            list(ALL_ZERO_SLOT_CHAINS),
            sorted(KNOWN_SAMPLE_EANS),
        )

        by_category: dict[str, int] = {}
        for row in offenders:
            by_category[row["category"] or "other"] = (
                by_category.get(row["category"] or "other", 0) + 1
            )
        print(f"Offender chain_products rows: {len(offenders)}")
        for category, n in sorted(by_category.items()):
            print(f"  {category}: {n}")
        for row in offenders[:20]:
            print(
                f"  [{row['category']}] {row['chain_code']}:{row['article_code']} "
                f"{row['name']!r} ean={row['ean']!r}"
            )
        if len(offenders) > 20:
            print(f"  ... and {len(offenders) - 20} more")

        if not offenders:
            print("Nothing to purge (idempotent re-run).")
            return 0

        if not args.apply:
            print("Dry run: no rows written. Re-run with --apply to delete.")
            return 0

        ids = [row["id"] for row in offenders]
        async with conn.transaction():
            n_prices = await conn.execute(
                "DELETE FROM public.prices WHERE chain_product_id = ANY($1::int[])",
                ids,
            )
            n_chain_prices = await conn.execute(
                "DELETE FROM public.chain_prices "
                "WHERE chain_product_id = ANY($1::int[])",
                ids,
            )
            n_spans = "skipped (table absent)"
            if await _table_exists(conn, "cjena.price_spans"):
                n_spans = await conn.execute(
                    "DELETE FROM cjena.price_spans "
                    "WHERE chain_product_id = ANY($1::int[])",
                    ids,
                )
            n_cp = await conn.execute(
                "DELETE FROM public.chain_products WHERE id = ANY($1::int[])",
                ids,
            )
            orphans = await conn.fetch(
                ORPHAN_SAMPLE_PRODUCTS_SQL, sorted(KNOWN_SAMPLE_EANS)
            )
            n_weekly = "skipped (table absent)"
            if orphans and await _table_exists(conn, "cjena.chain_weekly"):
                n_weekly = await conn.execute(
                    "DELETE FROM cjena.chain_weekly WHERE product_id = ANY($1::int[])",
                    [row["id"] for row in orphans],
                )
            n_products = 0
            if orphans:
                r = await conn.execute(
                    "DELETE FROM public.products WHERE id = ANY($1::int[])",
                    [row["id"] for row in orphans],
                )
                n_products = r

        print(
            f"Deleted: {n_prices} prices, {n_chain_prices} chain_prices, "
            f"{n_spans} price_spans, {n_cp} chain_products, "
            f"{n_weekly} chain_weekly, {n_products} orphaned sample products "
            f"({len(orphans)} products rows)"
        )
        return 0
    finally:
        await conn.close()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = _parse_args()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
