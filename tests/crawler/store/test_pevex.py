"""Parser tests for the Pevex price-list adapter (issue #515).

Both fixtures are real leading excerpts (header + 300 rows) of the published
files: the 2026-12-07 file in the current format and the 2026-11-30 file in
the pre-2026-12-02 format (no neto_kolicina, no ean_barkod). See
adapter-pevex-report.md for the trimming note.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.pevex import PevexCrawler

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "pevex"

NEW_FIXTURE = FIXTURES / "pevex_20261207_leading.csv"
OLD_FIXTURE = FIXTURES / "pevex_20261130_leading.csv"


def load_fixture(path: Path) -> str:
    # The published files are UTF-8 with BOM, semicolon-separated.
    return path.read_text(encoding="utf-8-sig")


@pytest.fixture(scope="module")
def crawler() -> PevexCrawler:
    return PevexCrawler()


@pytest.mark.parametrize("fixture", [NEW_FIXTURE, OLD_FIXTURE], ids=["new", "old"])
def test_parse_fixture(crawler: PevexCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")

    assert len(products) == 300
    for product in products:
        assert product.product_id
        assert product.product
        assert product.unit
        # Every published row has a price, a barcode, an anchor price with
        # its date, and an availability flag (measured on the full files).
        assert product.price is not None and product.price > 0
        assert product.unit_price is not None
        assert product.barcode
        assert product.anchor_price is not None and product.anchor_price > 0
        # Every row of both excerpts publishes its anchor date (measured).
        assert product.anchor_price_date == "2026-09-10"
        assert product.available is True or product.available is False


@pytest.mark.parametrize("fixture", [NEW_FIXTURE, OLD_FIXTURE], ids=["new", "old"])
def test_availability_flags(crawler: PevexCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")
    # The full files publish both values; the excerpts must contain both too.
    assert any(p.available is True for p in products)
    assert any(p.available is False for p in products)
    assert all(p.available is not None for p in products)


@pytest.mark.parametrize("fixture", [NEW_FIXTURE, OLD_FIXTURE], ids=["new", "old"])
def test_sale_rows(crawler: PevexCrawler, fixture: Path):
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")

    sale = [p for p in products if p.special_sale_type]
    assert sale, "the excerpt contains sale rows"
    for product in sale:
        # One price column plus a 0/1 flag: the published price is the sale
        # price, so special_price equals price on sale rows.
        assert product.special_price == product.price
        assert product.special_sale_type == "Sniženje proizvoda"

    regular = [p for p in products if not p.special_sale_type]
    assert regular
    for product in regular:
        assert product.special_price is None


@pytest.mark.parametrize("fixture", [NEW_FIXTURE, OLD_FIXTURE], ids=["new", "old"])
def test_known_rows(crawler: PevexCrawler, fixture: Path):
    """Exact values of two rows present in both real files."""
    products = crawler.parse_csv(load_fixture(fixture), delimiter=";")
    by_id = {p.product_id: p for p in products}

    # A regular, available row.
    regular = by_id["000911"]
    assert regular.product == "Montaža klima uređaja"
    assert regular.price == Decimal("279.00")
    assert regular.unit_price == Decimal("279.00")
    assert regular.anchor_price == Decimal("279.00")
    assert regular.barcode == "2000000009117"
    assert regular.available is True
    assert regular.special_price is None
    assert regular.special_sale_type is None

    # A sale row: the published price is the discounted one, and the anchor
    # price is the higher reference price.
    sale = by_id["001043"]
    assert sale.brand == "BOSCH"
    assert sale.unit == "kom"
    assert sale.price == Decimal("74.67")
    assert sale.unit_price == Decimal("74.67")
    assert sale.anchor_price == Decimal("145.86")
    assert sale.anchor_price_date == "2026-09-10"
    assert sale.barcode == "3165140557436"
    assert sale.available is False
    assert sale.special_price == Decimal("74.67")
    assert sale.special_sale_type == "Sniženje proizvoda"


def test_quantity_only_in_new_format(crawler: PevexCrawler):
    # neto_kolicina was added 2026-12-02; the old file must parse without it.
    new = crawler.parse_csv(load_fixture(NEW_FIXTURE), delimiter=";")
    old = crawler.parse_csv(load_fixture(OLD_FIXTURE), delimiter=";")
    assert len(new) == len(old) == 300


def test_missing_required_column_abandons_file(crawler: PevexCrawler):
    # A file without the anchor price column is a breaking format change.
    text = load_fixture(NEW_FIXTURE)
    header, *rows = text.splitlines()
    columns = header.split(";")
    kept = [c for c in columns if c != "sidrena_cijena"]
    broken = ";".join(kept) + "\n" + "\n".join(rows)

    with pytest.raises(ValueError, match="sidrena_cijena"):
        crawler.parse_csv(broken, delimiter=";")


def test_date_from_filename():
    crawler = PevexCrawler()
    assert crawler.date_from_filename(
        "73660371074_webshop_www-pevex-hr_store-3_ROBA_0001_20261207_1000.csv"
    ) == datetime.date(2026, 12, 7)
    assert crawler.date_from_filename(
        "webshop_www-pevex-hr_store-3_0001_20261130T073002.csv"
    ) == datetime.date(2026, 11, 30)
    assert crawler.date_from_filename("aktualni.csv") is None


def test_index_picks_dated_file(crawler: PevexCrawler, monkeypatch):
    # get_index reads the published index page; serve a copy of its links.
    html = """
    <html><body>
      <a href="/Documents/cjenici/store-3/aktualni.csv?v=1796634038">aktualni</a>
      <a href="/Documents/cjenici/store-3/webshop_www-pevex-hr_store-3_0001_20261130T073002.csv">old</a>
      <a href="/Documents/cjenici/store-3/73660371074_webshop_www-pevex-hr_store-3_ROBA_0001_20261207_1000.csv">new</a>
    </body></html>
    """
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: html)

    urls = crawler.get_index(datetime.date(2026, 12, 7))
    assert urls == [
        "https://www.pevex.hr/Documents/cjenici/store-3/"
        "73660371074_webshop_www-pevex-hr_store-3_ROBA_0001_20261207_1000.csv"
    ]

    urls = crawler.get_index(datetime.date(2026, 11, 30))
    assert urls == [
        "https://www.pevex.hr/Documents/cjenici/store-3/"
        "webshop_www-pevex-hr_store-3_0001_20261130T073002.csv"
    ]

    with pytest.raises(ValueError, match="No price list found"):
        crawler.get_index(datetime.date(2026, 1, 1))
