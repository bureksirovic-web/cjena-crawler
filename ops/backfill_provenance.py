#!/usr/bin/env python3
"""One-off provenance backfill for prices imported before crawler #110
(cjena-hr#675, S2).

WHY
    crawler #110 (commit b12bccb, cjena-hr#660 part 1) added four
    per-price provenance columns to ``public.prices`` (source_file,
    source_row, published_date, source_url) and the importer
    (service/db/import.py) populates them from normalized CSVs that
    carry those columns. Rows imported BEFORE #110 — including the
    demo-load archives 2026-12-06.zip and 2026-12-07.zip — have NULL
    provenance and were never backfilled.

FEASIBILITY (probed 2026-12-08; evidence/backfill-675/)
    The normalized prices CSVs inside the crawl archives do NOT carry
    the provenance columns (headers stop at anchor_price_date). This is
    therefore a PARTIAL backfill: two of the four fields are
    recoverable per row, the other two stay NULL:

      * ``source_file``  — the archive the row came from, formatted as
        ``"<zip-name>:<chain>/prices.csv"``
        (e.g. ``2026-12-06.zip:lidl/prices.csv``).
      * ``source_row``   — the 1-based data-row index within that
        prices.csv (header excluded; the first data row is 1).
      * ``published_date`` / ``source_url`` — stay NULL: the archives
        carry no retailer publication date or source URL, and
        inventing values would be fabrication.

    Price values and price_date are never touched (see GUARDS).

WHAT IT WRITES
    For every prices.csv row of every chain directory in the given
    archives, one upsert against ``public.prices`` keyed by the table's
    UNIQUE (chain_product_id, store_id, price_date):

      * row exists with source_file AND source_row both NULL (the
        pre-#110 case) — ON CONFLICT DO UPDATE fills ONLY the four
        provenance columns, each COALESCE-guarded so a value already
        present is never replaced. Price columns are not in the DO
        UPDATE SET list at all.
      * row exists with any provenance already set (imported after #110
        or already backfilled) — the DO UPDATE WHERE clause excludes it:
        a no-op. Re-running the script is therefore idempotent.
      * row does not exist — INSERT with the archive's values (a true
        re-import of that row); price_date comes from the archive name.

    Chain/store/product resolution mirrors service/db/import.py and is
    read-only against the target DB: the chain directory name is
    ``chains.code``, the CSV ``store_id`` is ``stores.code``, the CSV
    ``product_id`` is ``chain_products.code``. Rows whose chain, store
    or product is absent from the DB are skipped and counted (the
    original import skipped them too). Duplicate (chain_product_id,
    store_id) keys within one archive are deduplicated keeping the last
    occurrence (row_order DESC), mirroring the importer's
    last-row-wins convention, so the upsert can never hit PostgreSQL's
    "cannot affect row a second time" error.

GUARDS
    * DSN is REQUIRED (--dsn or CJENA_BACKFILL_DSN). There is no
      fallback to DB_DSN / service.config: a silent default could point
      at the live cjena DB.
    * Dry run is the DEFAULT: the whole archive is processed inside one
      transaction that is rolled back; exact counts are printed, nothing
      is written. ``--apply`` commits.
    * HARD RULE (cjena-hr#675): test lanes must never point this script
      at the live cjena DB — verify against a scratch DB first
      (tests/test_backfill_provenance.py provisions one per run).
    * A dry run only reads, so a read-only role (cjena_ro) suffices;
      ``--apply`` needs a read-write role (cjena_rw). On the rig the rw
      password is decrypted like ops/run-import.sh does::

          sudo systemd-creds decrypt /etc/cjena/importer-db-password.cred

USAGE
    Dry run (default — writes nothing, prints the plan with exact
    counts), safe-default scope = the two demo-load archives::

        CJENA_BACKFILL_DSN=... uv run python ops/backfill_provenance.py

    Apply::

        CJENA_BACKFILL_DSN=... uv run python ops/backfill_provenance.py --apply

    Widen the scope to other archives — positional arguments REPLACE the
    default demo-load pair (future runs can widen it)::

        CJENA_BACKFILL_DSN=... uv run python ops/backfill_provenance.py \
            /mnt/e/cjena/archive/2026-12-08.zip --apply

EXIT CODES
    0  plan complete (dry run) or rows written (apply); per-chain skips
       are warnings and do not fail the run.
    1  misconfiguration or unreadable input: missing DSN, missing /
       corrupt archive, or an archive name that is not YYYY-MM-DD.zip.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import itertools
import os
import re
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterator

import asyncpg

#: Safe-default scope (cjena-hr#675): the two demo-load archives only.
#: Positional CLI arguments replace this tuple for future runs.
DEFAULT_ARCHIVES: tuple[str, ...] = (
    "/mnt/e/cjena/archive/2026-12-06.zip",
    "/mnt/e/cjena/archive/2026-12-07.zip",
)

#: A zip entry that is a chain's prices.csv ("lidl/prices.csv").
_PRICE_ENTRY_RE = re.compile(r"^(?P<chain>[^/\\]+)/prices\.csv$")

_CREATE_TEMP_SQL = """
CREATE TEMP TABLE temp_prices_backfill (
    chain_product_id INTEGER,
    store_id INTEGER,
    price_date DATE,
    regular_price DECIMAL(10, 2),
    special_price DECIMAL(10, 2),
    unit_price DECIMAL(10, 2),
    best_price_30 DECIMAL(10, 2),
    anchor_price DECIMAL(10, 2),
    available BOOLEAN,
    special_sale_type VARCHAR(255),
    anchor_price_date DATE,
    source_file TEXT,
    source_row TEXT,
    published_date DATE,
    source_url TEXT,
    row_order BIGINT
)
"""

# ON CONFLICT DO UPDATE on the PROVENANCE columns ONLY — price values and
# price_date are never touched. The WHERE clause restricts the update to
# rows whose provenance is entirely missing (the pre-#110 case), which is
# also what makes re-runs idempotent. COALESCE per column is a second
# guard: a value already present is never replaced.
_UPSERT_SQL = """
INSERT INTO prices(
    chain_product_id,
    store_id,
    price_date,
    regular_price,
    special_price,
    unit_price,
    best_price_30,
    anchor_price,
    available,
    special_sale_type,
    anchor_price_date,
    source_file,
    source_row,
    published_date,
    source_url
)
SELECT
    chain_product_id,
    store_id,
    price_date,
    regular_price,
    special_price,
    unit_price,
    best_price_30,
    anchor_price,
    available,
    special_sale_type,
    anchor_price_date,
    source_file,
    source_row,
    published_date,
    source_url
FROM (
    SELECT DISTINCT ON (chain_product_id, store_id) *
    FROM temp_prices_backfill
    ORDER BY chain_product_id, store_id, row_order DESC
) deduped
ON CONFLICT (chain_product_id, store_id, price_date) DO UPDATE SET
    source_file = COALESCE(prices.source_file, EXCLUDED.source_file),
    source_row = COALESCE(prices.source_row, EXCLUDED.source_row),
    published_date = COALESCE(prices.published_date, EXCLUDED.published_date),
    source_url = COALESCE(prices.source_url, EXCLUDED.source_url)
WHERE prices.source_file IS NULL AND prices.source_row IS NULL
"""


@dataclass
class BackfillSummary:
    """What one archive run did (or would do, in dry-run mode)."""

    archive: str
    price_date: date
    applied: bool
    chains: list[str] = field(default_factory=list)
    chains_skipped: list[str] = field(default_factory=list)  # not in DB / no prices.csv
    rows_read: int = 0
    rows_written: int = 0  # inserted or updated (ON CONFLICT rowcount)
    rows_skipped_unknown_store: int = 0
    rows_skipped_unknown_product: int = 0
    rows_skipped_bad_price: int = 0
    rows_skipped_duplicate: int = 0

    def format(self) -> str:
        mode = "APPLIED" if self.applied else "DRY RUN (rolled back)"
        lines = [
            f"{self.archive} ({self.price_date}) — {mode}",
            f"  chains processed: {len(self.chains)}"
            + (
                f", skipped: {', '.join(self.chains_skipped)}"
                if self.chains_skipped
                else ""
            ),
            f"  rows read: {self.rows_read}",
            f"  rows written (inserted or updated): {self.rows_written}",
            f"  rows skipped: unknown store={self.rows_skipped_unknown_store}, "
            f"unknown product={self.rows_skipped_unknown_product}, "
            f"bad price={self.rows_skipped_bad_price}",
        ]
        if self.rows_skipped_duplicate:
            lines.append(
                f"  duplicate (product, store) keys deduplicated: "
                f"{self.rows_skipped_duplicate}"
            )
        return "\n".join(lines)


def source_file_label(zip_path: Path, entry: str) -> str:
    """The ``source_file`` value written for a row: "<zip-name>:<entry>"."""
    return f"{zip_path.name}:{entry}"


def price_date_from_archive(zip_path: Path) -> date:
    """The archive's price date, from its YYYY-MM-DD.zip name.

    Mirrors service.db.import.import_archive. Raises ValueError for a
    name that is not a date (caller reports and fails the run).
    """
    return datetime.strptime(zip_path.stem, "%Y-%m-%d").date()


def _clean_price(value: str | None) -> Decimal | None:
    """Mirror of service.db.import.process_prices.clean_price."""
    if value is None:
        return None
    value = value.strip()
    if value == "":
        return None
    try:
        dval = Decimal(value)
    except InvalidOperation:
        return None
    if dval == 0:
        return None
    return dval


def _clean_date(value: str | None) -> date | None:
    """Mirror of service.db.import.process_prices.clean_date."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _iter_price_rows(
    zf: zipfile.ZipFile,
    entry: str,
    price_date: date,
    source_file: str,
    store_map: dict[str, int],
    chain_product_map: dict[str, int],
    row_order: itertools.count[int],
    counters: dict[str, int],
) -> Iterator[tuple[Any, ...]]:
    """Yield temp-table rows for one prices.csv, counting skips.

    ``counters`` is mutated in place (keys: unknown_store, unknown_product,
    bad_price, read). Mirrors service.db.import.process_prices' cleaning:
    ``regular_price`` is required (rows with an empty/invalid price could
    never have been imported and are skipped), the optional numeric
    columns use clean_price (empty and 0 become NULL), ``available`` maps
    "1"/"0" to True/False, and the pre-#110 archives simply have no
    provenance columns, so source_file/source_row come from the archive
    itself and published_date/source_url stay None.
    """
    with zf.open(entry) as raw:
        reader = csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8"))
        for row_index, row in enumerate(reader, start=1):
            counters["read"] += 1
            store_code = (row.get("store_id") or "").strip()
            product_code = (row.get("product_id") or "").strip()
            store_id = store_map.get(store_code)
            if store_id is None:
                counters["unknown_store"] += 1
                continue
            chain_product_id = chain_product_map.get(product_code)
            if chain_product_id is None:
                counters["unknown_product"] += 1
                continue
            regular_price = _clean_price(row.get("price"))
            if regular_price is None:
                counters["bad_price"] += 1
                continue
            yield (
                chain_product_id,
                store_id,
                price_date,
                regular_price,
                _clean_price(row.get("special_price")),
                _clean_price(row.get("unit_price")),
                _clean_price(row.get("best_price_30")),
                _clean_price(row.get("anchor_price")),
                {"1": True, "0": False}.get((row.get("available") or "").strip()),
                (row.get("special_sale_type") or "").strip() or None,
                _clean_date(row.get("anchor_price_date")),
                source_file,
                # source_row: the 1-based data-row index within THIS
                # prices.csv (header excluded).
                str(row_index),
                None,  # published_date: not carried by the archives
                None,  # source_url: not carried by the archives
                next(row_order),  # global ordering for dedup, unrelated
            )


async def backfill_archive(dsn: str, zip_path: Path, *, apply: bool) -> BackfillSummary:
    """Backfill provenance for one archive. Raises on unreadable input.

    Opens its own asyncpg connection; processes the whole archive inside
    ONE transaction and commits it only when ``apply`` is true (dry run
    rolls back, so a dry run writes nothing even though it reports exact
    counts).
    """
    zip_path = Path(zip_path)
    if not zip_path.is_file():
        raise FileNotFoundError(f"archive not found: {zip_path}")
    price_date = price_date_from_archive(zip_path)

    summary = BackfillSummary(
        archive=str(zip_path), price_date=price_date, applied=apply
    )
    counters = {"read": 0, "unknown_store": 0, "unknown_product": 0, "bad_price": 0}
    order = itertools.count(1)

    with zipfile.ZipFile(zip_path) as zf:
        entries = [e for e in zf.namelist() if _PRICE_ENTRY_RE.match(e)]
        if not entries:
            summary.chains_skipped.append("(no prices.csv entries)")
            return summary

        conn = await asyncpg.connect(dsn)
        try:
            trx = conn.transaction()
            await trx.start()
            await conn.execute(_CREATE_TEMP_SQL)
            for entry in entries:
                # entries is pre-filtered to prices.csv paths, so the match
                # cannot be None; the explicit guard keeps ty happy.
                match = _PRICE_ENTRY_RE.match(entry)
                if match is None:  # pragma: no cover — pre-filtered above
                    continue
                chain = match.group("chain")
                chain_id = await conn.fetchval(
                    "SELECT id FROM chains WHERE code = $1", chain
                )
                if chain_id is None:
                    summary.chains_skipped.append(chain)
                    continue
                store_rows = await conn.fetch(
                    "SELECT code, id FROM stores WHERE chain_id = $1", chain_id
                )
                store_map = {r["code"]: r["id"] for r in store_rows}
                cp_rows = await conn.fetch(
                    "SELECT code, id FROM chain_products WHERE chain_id = $1",
                    chain_id,
                )
                chain_product_map = {r["code"]: r["id"] for r in cp_rows}
                summary.chains.append(chain)
                await conn.copy_records_to_table(
                    "temp_prices_backfill",
                    records=_iter_price_rows(
                        zf,
                        entry,
                        price_date,
                        source_file_label(zip_path, entry),
                        store_map,
                        chain_product_map,
                        order,
                        counters,
                    ),
                )
            # Duplicate (chain_product_id, store_id) keys are removed
            # server-side by the DISTINCT ON in _UPSERT_SQL; count them
            # here for the report.
            total, distinct = await conn.fetchrow(
                """
                SELECT count(*),
                       count(DISTINCT (chain_product_id, store_id))
                FROM temp_prices_backfill
                """
            )
            summary.rows_skipped_duplicate = total - distinct
            result = await conn.execute(_UPSERT_SQL)
            summary.rows_written = int(result.split()[-1])
            if apply:
                await trx.commit()
            else:
                await trx.rollback()
        finally:
            await conn.close()

    summary.rows_read = counters["read"]
    summary.rows_skipped_unknown_store = counters["unknown_store"]
    summary.rows_skipped_unknown_product = counters["unknown_product"]
    summary.rows_skipped_bad_price = counters["bad_price"]
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Backfill the pre-crawler-#110 NULL provenance on public.prices "
            "from crawl archives (cjena-hr#675). Dry run by default; --apply "
            "commits. NEVER point a test lane at the live cjena DB."
        ),
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument(
        "archives",
        nargs="*",
        type=Path,
        default=None,
        help=(
            "Archives to backfill (YYYY-MM-DD.zip). Default (safe scope): "
            + ", ".join(DEFAULT_ARCHIVES)
        ),
    )
    parser.add_argument(
        "--dsn",
        default=None,
        help=(
            "PostgreSQL DSN (or set CJENA_BACKFILL_DSN). REQUIRED — no "
            "fallback to DB_DSN, so the script can never silently target "
            "the live cjena DB."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Commit the backfill (default: dry run, transaction rolled back).",
    )
    args = parser.parse_args(argv)

    archives = args.archives if args.archives else [Path(p) for p in DEFAULT_ARCHIVES]
    dsn = (args.dsn or os.environ.get("CJENA_BACKFILL_DSN", "")).strip()
    if not dsn:
        print(
            "ERROR: no DSN. Set CJENA_BACKFILL_DSN or pass --dsn (a scratch "
            "DB for test lanes — never the live cjena DB without --apply "
            "and an explicit choice).",
            file=sys.stderr,
        )
        return 1

    rc = 0
    for zip_path in archives:
        try:
            summary = asyncio.run(backfill_archive(dsn, zip_path, apply=args.apply))
        except FileNotFoundError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            rc = 1
            continue
        except ValueError as e:
            print(
                f"ERROR: {zip_path}: not a YYYY-MM-DD.zip archive name ({e})",
                file=sys.stderr,
            )
            rc = 1
            continue
        except zipfile.BadZipFile as e:
            print(f"ERROR: {zip_path}: corrupt zip ({e})", file=sys.stderr)
            rc = 1
            continue
        print(summary.format())
        for chain in summary.chains_skipped:
            print(f"  WARNING: skipped chain '{chain}' (not in DB or no prices.csv)")
    return rc


if __name__ == "__main__":
    sys.exit(main())
