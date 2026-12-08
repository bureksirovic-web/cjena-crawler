"""
Provenance tests for issue #581: the crawler must carry per-price provenance
(source file, source row, publication date, source URL) through normalization
instead of discarding it.

Pure unit tests: no network, no database. The konzum test stubs the download
with a fixture under tests/fixtures/provenance/.
"""

import csv
import datetime
from decimal import Decimal
from pathlib import Path

from crawler.store.konzum import KonzumCrawler
from crawler.store.models import Product, Store
from crawler.store.output import PRICE_COLUMNS, ChainWriter, clean_row, price_row

FIXTURE_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "provenance"

PROVENANCE_COLUMNS = [
    "source_file",
    "source_row",
    "published_date",
    "source_url",
]


def _product(**kwargs) -> Product:
    return Product(
        product="Mlijeko",
        product_id="10001",
        brand="Dukat",
        quantity="1",
        unit="l",
        price=Decimal("2.50"),
        unit_price=Decimal("2.50"),
        barcode="3850102030405",
        category="Mlijeko",
        **kwargs,
    )


def _store(product: Product) -> Store:
    return Store(
        chain="konzum",
        store_id="1629",
        name="Konzum Beli Manastir",
        store_type="supermarket",
        city="Beli Manastir",
        street_address="Republike 31",
        items=[product],
    )


def test_provenance_columns_appended_to_price_columns():
    """New columns go at the end of PRICE_COLUMNS (the file's own rule)."""
    assert PRICE_COLUMNS[-4:] == PROVENANCE_COLUMNS
    # Existing columns unchanged and in order
    assert PRICE_COLUMNS[:10] == [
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
    ]


def test_product_with_provenance_roundtrips_through_normalization(tmp_path):
    source_file = "20261127-SUPERMARKET,REPUBLIKE 31 31300 BELI MANASTIR,0904,1629,21.05.2025, 05-22.CSV"
    source_url = "https://d1234.cloudfront.net/20261127-SUPERMARKET%2Crepublika.CSV"
    product = _product(
        source_file=source_file,
        source_row=5,
        published_date=datetime.date(2026, 11, 27),
        source_url=source_url,
    )

    # Direct row level
    row = clean_row(price_row(_store(product), product))
    assert row["source_file"] == source_file
    assert row["source_row"] == "5"
    assert row["published_date"] == "2026-11-27"
    assert row["source_url"] == source_url

    # Full writer round-trip: values survive into prices.csv
    chain_dir = tmp_path / "konzum"
    writer = ChainWriter(chain_dir)
    writer.add(_store(product))
    writer.finish()

    with open(chain_dir / "prices.csv", newline="", encoding="utf-8") as f:
        written = next(csv.DictReader(f))
    assert written["source_file"] == source_file
    assert written["source_row"] == "5"
    assert written["published_date"] == "2026-11-27"
    assert written["source_url"] == source_url


def test_product_without_provenance_still_normalizes(tmp_path):
    """A product with no provenance (all None) writes empty cells, no KeyError."""
    product = _product()  # source_file/source_row/published_date/source_url all None
    assert product.source_file is None
    assert product.source_row is None
    assert product.published_date is None
    assert product.source_url is None

    row = clean_row(price_row(_store(product), product))
    for col in PROVENANCE_COLUMNS:
        assert row[col] == ""

    chain_dir = tmp_path / "konzum"
    writer = ChainWriter(chain_dir)
    writer.add(_store(product))
    writer.finish()

    with open(chain_dir / "prices.csv", newline="", encoding="utf-8") as f:
        written = next(csv.DictReader(f))
    for col in PROVENANCE_COLUMNS:
        assert written[col] == ""


def test_konzum_stamps_provenance_from_fixture(monkeypatch):
    """konzum populates source_file/source_url/published_date from the URL."""
    content = (FIXTURE_DIR / "konzum_sample.csv").read_text(encoding="utf-8")
    crawler = KonzumCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, attempts=None: content)

    url = (
        "https://d1234.cloudfront.net/20261127-SUPERMARKET%2CREPUBLIKE%2031"
        "%2031300%20BELI%20MANASTIR%2C0904%2C1629%2C21.05.2025%2C%2005-22.CSV"
    )
    products = crawler.get_store_prices(url)

    assert products, "fixture parsed no products"
    for product in products:
        assert product.source_file is not None
        assert product.source_file.startswith("20261127-")
        assert product.source_url == url
        assert product.published_date == datetime.date(2026, 11, 27)
        # The chain publishes no per-row identifier: never invented (#581)
        assert product.source_row is None


def test_konzum_url_without_date_prefix_yields_no_published_date(monkeypatch):
    """A file name without the date prefix leaves published_date None."""
    content = (FIXTURE_DIR / "konzum_sample.csv").read_text(encoding="utf-8")
    crawler = KonzumCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, attempts=None: content)

    url = "https://d1234.cloudfront.net/SUPERMARKET,single-store.CSV"
    products = crawler.get_store_prices(url)

    assert products
    for product in products:
        assert product.published_date is None
        assert product.source_file == "SUPERMARKET,single-store.CSV"
        assert product.source_url == url
