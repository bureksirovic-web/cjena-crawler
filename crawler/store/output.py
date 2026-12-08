import csv
import re
import shutil
from contextlib import suppress
from csv import DictWriter
from logging import getLogger
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

from common.barcodes import normalize_barcode, synthesize_chain_code

from .cities import normalize_city
from .models import Product, Store

logger = getLogger(__name__)

# stores.csv is a public format: new columns go at the end, existing ones are
# never removed or reordered (same rule as PRICE_COLUMNS below).
STORE_COLUMNS = [
    "store_id",
    "type",
    "address",
    "city",
    "zipcode",
    # Added later (issue #93): coordinates as published by the chain's store
    # source. Empty when the chain publishes none; older archives lack the
    # columns entirely, and readers treat an absent column as no coordinate.
    "lat",
    "lon",
]

PRODUCT_COLUMNS = [
    "product_id",
    "barcode",
    "name",
    "brand",
    "category",
    "unit",
    "quantity",
]

PRICE_COLUMNS = [
    "store_id",
    "product_id",
    "price",
    "unit_price",
    "best_price_30",
    "anchor_price",
    "special_price",
    "available",
    "special_sale_type",
    "anchor_price_date",
    # Added later (issue #581): per-price provenance. Empty when the adapter
    # publishes none; older archives lack the columns entirely, and readers
    # treat an absent column as no provenance.
    "source_file",
    "source_row",
    "published_date",
    "source_url",
]


def store_row(store: Store) -> dict:
    """The row of a store in stores.csv, before cleaning."""
    return {
        "store_id": store.store_id,
        "type": store.store_type,
        "address": store.street_address,
        "city": normalize_city(store.city),
        "zipcode": store.zipcode,
        # None becomes "" in clean_row: a chain that publishes no coordinate
        # leaves the cell empty, it is never filled with a guess (#93).
        "lat": store.lat,
        "lon": store.lon,
    }


def product_row(chain: str, product: Product) -> dict:
    """The row of a product in products.csv, before cleaning."""
    barcode = normalize_barcode(product.barcode)
    if not barcode:
        # cjena-hr#719: same validated synthesis as BaseCrawler's
        # fix_product_data — empty product_id raises, a CHAIN outside the
        # web parseId charset warns once per process and keeps the code.
        barcode = synthesize_chain_code(chain, product.product_id)
    return {
        "barcode": barcode,
        "product_id": product.product_id,
        "name": product.product,
        "brand": product.brand,
        "category": product.category,
        "unit": product.unit,
        "quantity": product.quantity,
    }


def price_row(store: Store, product: Product) -> dict:
    """The row of a product's price in a store in prices.csv, before cleaning."""
    return {
        "store_id": store.store_id,
        "product_id": product.product_id,
        "price": product.price,
        "unit_price": product.unit_price,
        "best_price_30": product.best_price_30,
        "anchor_price": product.anchor_price,
        "special_price": product.special_price,
        "available": None if product.available is None else int(product.available),
        "special_sale_type": product.special_sale_type,
        "anchor_price_date": product.anchor_price_date,
        # None becomes "" in clean_row: an adapter that publishes no
        # provenance leaves the cells empty, they are never filled (#581).
        "source_file": product.source_file,
        "source_row": product.source_row,
        "published_date": (
            product.published_date.isoformat() if product.published_date else None
        ),
        "source_url": product.source_url,
    }


def normalize_whitespace(value: str) -> str:
    """
    Normalize whitespace in a string by replacing multiple whitespace
    characters (spaces, tabs, newlines, etc.) with a single space.

    Args:
        value: String to normalize

    Returns:
        String with normalized whitespace
    """
    return re.sub(r"\s+", " ", value)


def clean_row(row: dict) -> dict[str, str]:
    """A row as written to the CSV: strings, whitespace normalized."""
    return {
        k: normalize_whitespace(str(v).strip()) if v is not None else ""
        for k, v in row.items()
    }


def save_csv(path: Path, data: list[dict], columns: list[str]):
    """
    Save data to a CSV file.

    Args:
        path: Path to the CSV file.
        data: List of dictionaries containing the data to save.
        columns: List of column names for the CSV file.
    """
    if not data:
        logger.warning(f"No data to save at {path}, skipping")
        return

    if set(columns) != set(data[0].keys()):
        raise ValueError(
            f"Column mismatch: expected {columns}, got {list(data[0].keys())}"
        )
        return

    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = DictWriter(f, fieldnames=columns)
        writer.writeheader()
        for row in data:
            writer.writerow(clean_row(row))


class ChainWriter:
    """
    Save one retail chain's data, taking its stores one at a time.

    Writes to the chain directory:

    * stores.csv - containing store information with STORE_COLUMNS
    * products.csv - containing product information with PRODUCT_COLUMNS
    * prices.csv - containing price information with PRICE_COLUMNS

    `add` writes each store's price rows to a part file in `<path>/.parts`, so
    the caller can drop the store's products. `finish` writes the CSV files
    and removes the part files. Only the store rows and one row per distinct
    product stay in memory, and in `finish` the price rows of one store.

    The CSV files are sorted by store ID, then product ID. Rows with equal
    store IDs keep the order in which they were added: two stores with the
    same store ID. For each product ID, products.csv has the product as the
    first store added lists it.

    prices.csv carries at most one row per (store_id, product_id): a key
    listed twice keeps its FIRST row, the order the rows were added in
    (issue #65). This matches the importer's `ON CONFLICT DO NOTHING`, which
    also keeps the first row per key, so the file row count equals the DB row
    count and the import-fidelity gate rule compares equal numbers. Dropped
    duplicates are counted, split into byte-identical and value-differing
    rows, and logged at the end of `finish`.
    """

    PARTS_DIR = ".parts"

    def __init__(self, path: Path):
        """
        Args:
            path: Directory for the CSV files. Created by the first `add`.
        """
        self.path = path
        self.parts_path = path / self.PARTS_DIR
        self.n_stores = 0
        # Price rows written to prices.csv, after dedupe (set by `finish`).
        self.n_prices = 0
        # Duplicate (store_id, product_id) rows dropped by `finish` (issue #65).
        self.n_dups_identical = 0
        self.n_dups_differing = 0

        self._created_path = False
        self._stores: list[dict] = []
        # product_id -> products.csv row of the first product seen
        self._products: dict[str, dict] = {}
        # store_id -> part files of the stores with that ID, in the order added
        self._parts: dict[str, list[Path]] = {}

        # Part files of a run that was killed
        shutil.rmtree(self.parts_path, ignore_errors=True)

    @property
    def n_products(self) -> int:
        """Number of distinct products in the stores added."""
        return len(self._products)

    def add(self, store: Store) -> None:
        """
        Add a complete store with its products.

        If this raises, call `abort`: the writer is not usable after it.
        """
        if not self.n_stores:
            self._created_path = not self.path.exists()
            self.parts_path.mkdir(parents=True, exist_ok=True)

        self._stores.append(store_row(store))

        # Numbered, not named by store ID: store IDs repeat, and IDs that differ
        # only in case are the same file name on macOS and Windows.
        part = self.parts_path / f"{self.n_stores + 1:06d}.csv"
        with open(part, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            for product in store.items:
                if product.product_id not in self._products:
                    self._products[product.product_id] = product_row(
                        store.chain, product
                    )

                # The raw product ID first, as the sort key in `finish`
                row = clean_row(price_row(store, product))
                writer.writerow(
                    [product.product_id] + [row[col] for col in PRICE_COLUMNS]
                )

        self._parts.setdefault(store.store_id, []).append(part)
        self.n_stores += 1
        self.n_prices += len(store.items)

    def finish(self) -> None:
        """
        Write the CSV files and remove the part files.

        A file without rows is not written, as with `save_csv`.
        """
        try:
            self._stores.sort(key=lambda row: row["store_id"])
            save_csv(self.path / "stores.csv", self._stores, STORE_COLUMNS)

            products = sorted(
                self._products.values(), key=lambda row: row["product_id"]
            )
            save_csv(self.path / "products.csv", products, PRODUCT_COLUMNS)

            self._write_prices(self.path / "prices.csv")
        finally:
            shutil.rmtree(self.parts_path, ignore_errors=True)

    def _write_prices(self, path: Path) -> None:
        if not self.n_prices:
            logger.warning(f"No data to save at {path}, skipping")
            return

        n_written = 0
        n_identical = 0
        n_differing = 0
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(PRICE_COLUMNS)
            for store_id in sorted(self._parts):
                rows: list[list[str]] = []
                for part in self._parts[store_id]:
                    with open(part, newline="", encoding="utf-8") as pf:
                        rows.extend(csv.reader(pf))
                rows.sort(key=lambda row: row[0])  # stable
                # First-wins dedupe on (store_id, product_id), issue #65: the
                # stable sort keeps rows of equal product IDs in add order, so
                # the kept row is the first one added, exactly what the
                # importer's ON CONFLICT DO NOTHING keeps.
                kept: dict[str, list[str]] = {}
                for row in rows:
                    first = kept.get(row[0])
                    if first is None:
                        kept[row[0]] = row
                        continue
                    if first == row:
                        n_identical += 1
                    else:
                        n_differing += 1
                # Insertion order of `kept` is the sorted order of first
                # occurrences, so the output order is unchanged.
                for row in kept.values():
                    writer.writerow(row[1:])
                    n_written += 1

        self.n_prices = n_written
        self.n_dups_identical = n_identical
        self.n_dups_differing = n_differing
        if n_identical or n_differing:
            logger.info(
                f"{path}: dropped {n_identical + n_differing:,} duplicate "
                f"(store_id, product_id) rows, keeping the first per key "
                f"(#65): {n_identical:,} identical, {n_differing:,} "
                f"value-differing"
            )

    def abort(self) -> None:
        """Remove the part files, and the chain directory if `add` created it."""
        shutil.rmtree(self.parts_path, ignore_errors=True)
        if self._created_path:
            # Empty unless something else wrote to it; then keep it
            with suppress(OSError):
                self.path.rmdir()


def copy_archive_info(path: Path):
    shutil.copyfile(
        Path(__file__).parent / "archive-info.txt", path / "archive-info.txt"
    )


def create_archive(path: Path, output: Path):
    """
    Create a ZIP archive of price files for a given date.

    Args:
        path: Path to the directory to archive.
        output: Path to the output ZIP file.
    """
    with ZipFile(output, "w", compression=ZIP_DEFLATED, compresslevel=9) as zf:
        for file in path.rglob("*"):
            zf.write(file, arcname=file.relative_to(path))
