#!/usr/bin/env python3
import argparse
import asyncio
import logging
import sys
import zipfile
from csv import DictReader
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from typing import Any, Dict, List

from common.barcodes import normalize_barcode
from service.config import settings
from service.db.models import Chain, ChainProduct, Price, Store
from service.db.stats import compute_stats

logger = logging.getLogger("importer")

db = settings.get_db()

# products.ean is VARCHAR(50)
MAX_BARCODE_LENGTH = 50


async def read_csv(file_path: Path) -> List[Dict[str, str]]:
    """
    Read a CSV file and return a list of dictionaries.

    Args:
        file_path: Path to the CSV file.

    Returns:
        List of dictionaries where each dictionary represents a row in the CSV.
    """
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            reader = DictReader(f)
            return [row for row in reader]
    except Exception as e:
        logger.error(f"Error reading {file_path}: {e}")
        return []


async def process_stores(stores_path: Path, chain_id: int) -> dict[str, int]:
    """
    Process stores CSV and import to database.

    Args:
        stores_path: Path to the stores CSV file.
        chain_id: ID of the chain to which these stores belong.

    Returns:
        A dictionary mapping store codes to their database IDs.
    """
    logger.debug(f"Importing stores from {stores_path}")

    stores_data = await read_csv(stores_path)
    store_map = {}

    for store_row in stores_data:
        # issue #82: coordinates are optional per row. The 2026-12-06 crawl
        # archive carries no lat/lon columns at all (absent -> None); the
        # enrichment CSV carries them for 2,619 of 2,635 rows.
        lat_raw = (store_row.get("lat") or "").strip()
        lon_raw = (store_row.get("lon") or "").strip()
        store = Store(
            chain_id=chain_id,
            code=store_row["store_id"],
            type=store_row.get("type"),
            address=store_row.get("address"),
            city=store_row.get("city"),
            zipcode=store_row.get("zipcode"),
            lat=float(lat_raw) if lat_raw else None,
            lon=float(lon_raw) if lon_raw else None,
        )

        store_id = await db.add_store(store)
        store_map[store.code] = store_id

    logger.debug(f"Processed {len(stores_data)} stores")
    return store_map


def _norm(value: Any) -> str | None:
    """Normalize a metadata value the way the importer stores it (issue #43)."""
    return (value or "").strip() or None


def _metadata_differs(stored: dict[str, Any], incoming: dict[str, Any]) -> bool:
    """True when incoming metadata differs from the stored row (issue #43).

    Compares exactly the fields ``add_many_chain_products`` writes. Stored
    values are already normalized on the way in; incoming raw values get the
    same normalization, so plain ``!=`` is correct. ``name`` is stored raw
    (the importer does not strip it), so it compares raw-vs-raw.
    """
    return (
        stored["name"] != incoming["name"]
        or _norm(stored["brand"]) != _norm(incoming["brand"])
        or _norm(stored["category"]) != _norm(incoming["category"])
        or _norm(stored["unit"]) != _norm(incoming["unit"])
        or _norm(stored["quantity"]) != _norm(incoming["quantity"])
    )


async def process_products(
    products_path: Path,
    chain_id: int,
    chain_code: str,
    barcodes: dict[str, int],
) -> Dict[str, int]:
    """
    Process products CSV and import to database.

    As a side effect, this function will also add any newly
    created EAN codes to the provided `barcodes` dictionary.

    Args:
        products_path: Path to the products CSV file.
        chain_id: ID of the chain to which these products belong.
        chain_code: Code of the retail chain.
        barcodes: Dictionary mapping EAN codes to global product IDs.

    Returns:
        A dictionary mapping product codes to their database IDs for the chain.
    """
    logger.debug(f"Processing products from {products_path}")

    products_data = await read_csv(products_path)
    chain_product_map = await db.get_chain_product_map(chain_id)

    # Ideally the CSV would already have valid barcodes, but some older
    # archives contain invalid ones so we need to clean them up.
    def clean_barcode(data: dict[str, Any]) -> dict:
        barcode = data.get("barcode", "").strip()

        if ":" in barcode:
            return data

        if len(barcode) >= 8 and barcode.isdigit():
            # Canonicalize real EANs (strip leading zeros) so zero-padded and
            # bare variants of the same GTIN map to one global product.
            data["barcode"] = normalize_barcode(barcode)
            return data

        product_id = data.get("product_id", "")
        if not product_id:
            logger.warning(f"Product has no barcode: {data}")
            return data

        # Construct a chain-specific barcode
        data["barcode"] = f"{chain_code}:{product_id}"
        return data

    existing = await db.get_chain_products(chain_id)

    # Issue #100 P2: dedupe WITHIN the file FIRST (last row per code wins),
    # BEFORE the unchanged-row filter below. The filter compares each row
    # against the STORED row; with the old order (filter first, dedupe last)
    # a stale earlier duplicate (B) passed the filter because it differs from
    # the stored row, and the dedupe then kept it — so B was written OVER the
    # stored row even though the file's own later row (A) was identical to it
    # and should have confirmed "unchanged". Deduping first makes the filter
    # see only the winning row. This also keeps ON CONFLICT DO UPDATE safe:
    # two rows of the same statement must not affect the same conflict key
    # ("cannot affect row a second time"), which the old bare DO NOTHING
    # silently tolerated (issue #65 territory).
    by_code: dict[str, dict[str, Any]] = {}
    for p in products_data:
        cp = clean_barcode(p)
        if len(cp["barcode"]) > MAX_BARCODE_LENGTH:
            continue
        by_code[cp["product_id"]] = cp  # last row per code wins

    # Issue #43: hand the database NEW-OR-CHANGED rows, not only new ones.
    # The old filter (``product_id not in chain_product_map``) dropped every
    # row whose code already existed, so a corrected name/brand/unit/quantity
    # in a re-imported archive was silently discarded before the database ever
    # saw it. add_many_chain_products now does a guarded DO UPDATE, so changed
    # rows land and unchanged rows are no-ops.
    to_write: list[dict[str, Any]] = []
    for cp in by_code.values():
        code = cp["product_id"]  # the CSV "product_id" column is the chain code
        cur = existing.get(code)
        if cur is None:
            to_write.append(cp)
            continue

        incoming_product_id = barcodes.get(cp["barcode"])
        if incoming_product_id is None or incoming_product_id != cur["product_id"]:
            # The barcode changed (or is new): this code now points at a
            # different global product, so the row must be updated.
            to_write.append(cp)
            continue

        if _metadata_differs(cur, cp):
            to_write.append(cp)

    if not to_write:
        return chain_product_map

    logger.debug(
        f"Found {len(to_write)} new-or-changed products out of {len(products_data)} total"
    )

    n_new_barcodes = 0
    for product in to_write:
        barcode = product["barcode"]
        if barcode in barcodes:
            continue

        global_product_id = await db.add_ean(barcode)
        barcodes[barcode] = global_product_id
        n_new_barcodes += 1

    if n_new_barcodes:
        logger.debug(f"Added {n_new_barcodes} new barcodes to global products")

    products_to_create = []
    for product in to_write:
        barcode = product["barcode"]
        code = product["product_id"]
        global_product_id = barcodes[barcode]

        products_to_create.append(
            ChainProduct(
                chain_id=chain_id,
                product_id=global_product_id,
                code=code,
                name=product["name"],
                brand=(product["brand"] or "").strip() or None,
                category=(product["category"] or "").strip() or None,
                unit=(product["unit"] or "").strip() or None,
                quantity=(product["quantity"] or "").strip() or None,
            )
        )

    n_inserts = await db.add_many_chain_products(products_to_create)
    if n_inserts != len(to_write):
        # to_write holds only new-or-changed rows (no-ops were filtered out),
        # so any shortfall is a real anomaly: rows that should have been
        # written but were not.
        logger.warning(
            f"Expected to write {len(to_write)} chain products (new or changed), "
            f"but {n_inserts} rows were inserted or updated."
        )
    logger.debug(f"Imported {len(to_write)} new-or-changed chain products")

    chain_product_map = await db.get_chain_product_map(chain_id)
    return chain_product_map


async def process_prices(
    price_date: date,
    prices_path: Path,
    chain_id: int,
    store_map: dict[str, int],
    chain_product_map: dict[str, int],
) -> int:
    """
    Process prices CSV and import to database.

    Args:
        price_date: The date for which the prices are valid.
        prices_path: Path to the prices CSV file.
        chain_id: ID of the chain to which these prices belong.
        store_map: Dictionary mapping store codes to their database IDs.
        chain_product_map: Dictionary mapping product codes to their database IDs.

    Returns:
        The number of prices successfully inserted into the database.
    """
    logger.debug(f"Reading prices from {prices_path}")

    prices_data = await read_csv(prices_path)

    # Create price objects
    prices_to_create = []

    logger.debug(f"Found {len(prices_data)} price entries, preparing to import")

    def clean_price(value: str) -> Decimal | None:
        if value is None:
            return None
        value = value.strip()
        if value == "":
            return None
        dval = Decimal(value)
        if dval == 0:
            return None
        return dval

    def clean_date(value: str | None) -> date | None:
        value = (value or "").strip()
        return date.fromisoformat(value) if value else None

    for price_row in prices_data:
        store_id = store_map[price_row["store_id"]]
        product_id = chain_product_map.get(price_row["product_id"])
        if product_id is None:
            # Price for a product that wasn't added, perhaps because the
            # barcode is invalid
            logger.warning(
                f"Skipping price for unknown product {price_row['product_id']}"
            )
            continue

        prices_to_create.append(
            Price(
                chain_product_id=product_id,
                store_id=store_id,
                price_date=price_date,
                regular_price=Decimal(price_row["price"]),
                special_price=clean_price(price_row.get("special_price") or ""),
                unit_price=clean_price(price_row["unit_price"]),
                best_price_30=clean_price(price_row["best_price_30"]),
                anchor_price=clean_price(price_row["anchor_price"]),
                # Added to the archive later, so older archives don't have them
                available={"1": True, "0": False}.get(
                    (price_row.get("available") or "").strip()
                ),
                special_sale_type=(price_row.get("special_sale_type") or "").strip()
                or None,
                anchor_price_date=clean_date(price_row.get("anchor_price_date")),
            )
        )

    logger.debug(f"Importing {len(prices_to_create)} prices")
    n_inserted = await db.add_many_prices(prices_to_create)
    return n_inserted


async def process_chain(
    price_date: date,
    chain_dir: Path,
    barcodes: dict[str, int],
) -> None:
    """
    Process a single retail chain and import its data.

    The expected directory structure and CSV columns are documented in
    `crawler/store/archive_info.txt`.

    Note: updates the `barcodes` dictionary with any new EAN codes found
    (see the `process_products` function).

    Args:
        price_date: The date for which the prices are valid.
        chain_dir: Path to the directory containing the chain's CSV files.
        barcodes: Dictionary mapping EAN codes to global product IDs.

    """
    code = chain_dir.name

    stores_path = chain_dir / "stores.csv"
    if not stores_path.exists():
        logger.warning(f"No stores.csv found for chain {code}")
        return

    products_path = chain_dir / "products.csv"
    if not products_path.exists():
        logger.warning(f"No products.csv found for chain {code}")
        return

    prices_path = chain_dir / "prices.csv"
    if not prices_path.exists():
        logger.warning(f"No prices.csv found for chain {code}")
        return

    logger.debug(f"Processing chain: {code}")

    chain = Chain(code=code)
    chain_id = await db.add_chain(chain)

    store_map = await process_stores(stores_path, chain_id)
    chain_product_map = await process_products(products_path, chain_id, code, barcodes)

    n_new_prices = await process_prices(
        price_date,
        prices_path,
        chain_id,
        store_map,
        chain_product_map,
    )

    logger.info(f"Imported {n_new_prices} new prices for {code}")


async def import_archive(path: Path, compute_stats_flag: bool = True) -> list[str]:
    """
    Import data from all chain directories in the given zip archive.

    Returns:
        Codes of the chains that failed to import.
    """
    try:
        price_date = datetime.strptime(path.stem, "%Y-%m-%d")
    except ValueError:
        logger.error(f"`{path.stem}` is not a valid date in YYYY-MM-DD format")
        return []

    with TemporaryDirectory() as temp_dir:
        logger.debug(f"Extracting archive {path} to {temp_dir}")
        with zipfile.ZipFile(path, "r") as zip_ref:
            zip_ref.extractall(temp_dir)
        return await _import(Path(temp_dir), price_date, compute_stats_flag)


async def import_directory(path: Path, compute_stats_flag: bool = True) -> list[str]:
    """
    Import data from all chain directories in the given directory.

    Returns:
        Codes of the chains that failed to import.
    """
    if not path.is_dir():
        logger.error(f"`{path}` does not exist or is not a directory")
        return []

    try:
        price_date = datetime.strptime(path.name, "%Y-%m-%d")
    except ValueError:
        logger.error(
            f"Directory `{path.name}` is not a valid date in YYYY-MM-DD format"
        )
        return []

    return await _import(path, price_date, compute_stats_flag)


async def _import(
    path: Path, price_date: datetime, compute_stats_flag: bool = True
) -> list[str]:
    """
    Import all chain directories in `path`, then compute the stats.

    A chain that fails is logged and skipped, so that it does not stop the
    other chains and the stats.

    Returns:
        Codes of the chains that failed to import.
    """
    chain_dirs = [d.resolve() for d in path.iterdir() if d.is_dir()]
    if not chain_dirs:
        logger.warning(f"No chain directories found in {path}")
        return []

    logger.debug(f"Importing {len(chain_dirs)} chains from {path}")

    t0 = time()

    barcodes = await db.get_product_barcodes()
    failed = []
    for chain_dir in chain_dirs:
        try:
            await process_chain(price_date, chain_dir, barcodes)
        except Exception:
            logger.exception(f"Failed to import chain {chain_dir.name}")
            failed.append(chain_dir.name)

    dt = int(time() - t0)
    logger.info(f"Imported {len(chain_dirs) - len(failed)} chains in {dt} seconds")
    if failed:
        logger.error(f"Failed to import {len(failed)} chain(s): {', '.join(failed)}")

    if compute_stats_flag:
        await compute_stats(price_date)
    else:
        logger.debug(f"Skipping statistics computation for {price_date:%Y-%m-%d}")

    return failed


async def main() -> int:
    """
    Import price data from directories or zip archives.

    This script expects the directories to be named in the format YYYY-MM-DD,
    containing subdirectories for each retail chain. Each chain directory
    should contain CSV files named `stores.csv`, `products.csv`, and `prices.csv`.
    The CSV files should follow the structure documented in
    `crawler/store/archive_info.txt`.

    Zip archives should be named YYYY-MM-DD.zip and contain the same resources
    as directories described above.

    Database connection settings are loaded from the service configuration, see
    `service/config.py` for details.

    A chain that fails to import is logged and skipped; the other chains and
    the stats are still imported, and the exit status is 1.
    """
    parser = argparse.ArgumentParser(
        description=main.__doc__,
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument(
        "paths",
        type=Path,
        help="One or more directories or zip archives containing price data",
        nargs="+",
    )
    parser.add_argument(
        "-s",
        "--skip-stats",
        action="store_true",
        help="Skip computing chain stats",
    )
    parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        help="Enable debug logging",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s:%(name)s:%(levelname)s:%(message)s",
    )

    compute_stats_flag = not args.skip_stats

    await db.connect()

    failed = []
    try:
        await db.create_tables()

        for path in args.paths:
            if path.is_dir():
                failed += await import_directory(path, compute_stats_flag)
            elif path.suffix.lower() == ".zip":
                failed += await import_archive(path, compute_stats_flag)
            else:
                logger.error(f"Path `{path}` is neither a directory nor a zip archive.")
    finally:
        await db.close()

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
