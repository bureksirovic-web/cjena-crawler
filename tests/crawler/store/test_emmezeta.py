"""Tests for the Emmezeta adapter against real published price-list files.

The fixtures are excerpts of the real 2026-12-07 files of two different
stores (DU = Vukovarska 26, JA = Velimira Škorpika 25), taken verbatim from
the published CSVs: the header, the first rows, and the first occurrence of
every field variation the full files carry (sale rows, both dated anchor
columns, missing barcode, unit price, quoted names, low prices, empty
units, non-1 quantities). See adapter-emmezeta-report.md for the trimming
note.
"""

import csv
import datetime
import logging
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest

from crawler.store.emmezeta import EmmezetaCrawler

FIXTURES = Path(__file__).parents[2] / "fixtures" / "emmezeta"
FIXTURE_FILES = sorted(FIXTURES.glob("*_ROBA_excerpt.csv"))
assert len(FIXTURE_FILES) == 2, (
    "the adapter must be tested against files of two different stores"
)


@pytest.fixture
def crawler():
    return EmmezetaCrawler()


def read_fixture(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def parse_fixture(crawler, path: Path) -> list:
    return crawler.parse_csv(read_fixture(path), delimiter=";")


# ---------------------------------------------------------------------------
# Both real files parse completely
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.stem)
def test_real_file_parses(crawler, path):
    """Both real store files parse; the low-price row is filtered out."""
    products = parse_fixture(crawler, path)
    # The fixtures hold 12 rows; AKTIVACIJA LOYALITY KARTICA at 0,01 € is
    # below MIN_PRICE and must be skipped.
    assert len(products) == 11
    assert all(p.product_id for p in products)
    assert all(p.price is not None and p.price > 0 for p in products)


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.stem)
def test_no_availability_published(crawler, path):
    """The files carry no availability column: never read as unavailable."""
    for product in parse_fixture(crawler, path):
        assert product.available is None


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.stem)
def test_anchor_price_filled_on_every_row(crawler, path):
    """Bazna cijena is filled on every row of both files."""
    for product in parse_fixture(crawler, path):
        assert product.anchor_price is not None


# ---------------------------------------------------------------------------
# Price parsing
# ---------------------------------------------------------------------------


def test_price_decimal_comma(crawler):
    products = parse_fixture(crawler, FIXTURE_FILES[0])
    by_id = {p.product_id: p for p in products}
    # "1,9900" -> 1.99, "434,99" -> 434.99
    assert by_id["716027"].price == Decimal("1.99")
    assert by_id["708849"].price == Decimal("434.99")


def test_unit_price(crawler):
    products = parse_fixture(crawler, FIXTURE_FILES[0])
    by_id = {p.product_id: p for p in products}
    # 1220706 publishes "86,27"; 1255316 publishes "15,00"
    assert by_id["1220706"].unit_price == Decimal("86.27")
    assert by_id["1255316"].unit_price == Decimal("15.00")
    # Rows without a unit price fall back to the price in fix_product_data
    assert by_id["716027"].unit_price == by_id["716027"].price


def test_price_required_missing_column(crawler):
    content = read_fixture(FIXTURE_FILES[0])
    rows = list(csv.reader(StringIO(content), delimiter=";"))
    i = rows[0].index("Maloprodajna cijena robe")
    trimmed = [";".join(row[:i] + row[i + 1 :]) for row in rows]
    with pytest.raises(ValueError, match="Maloprodajna cijena robe"):
        crawler.parse_csv("\n".join(trimmed), delimiter=";")


# ---------------------------------------------------------------------------
# Barcode
# ---------------------------------------------------------------------------


def test_barcode_primary_column(crawler):
    products = parse_fixture(crawler, FIXTURE_FILES[0])
    by_id = {p.product_id: p for p in products}
    assert by_id["716027"].barcode == "0209007160278"


def test_barcode_missing_falls_back_to_chain_id(crawler):
    products = parse_fixture(crawler, FIXTURE_FILES[0])
    by_id = {p.product_id: p for p in products}
    # Row 88878 has no Barkod and no EAN
    assert by_id["88878"].barcode == "emmezeta:88878"


def test_quoted_name_parses(crawler):
    products = parse_fixture(crawler, FIXTURE_FILES[0])
    by_id = {p.product_id: p for p in products}
    # The name of 131159 is RFC-quoted and contains escaped quotes
    assert "LENOVO" in by_id["131159"].product


# ---------------------------------------------------------------------------
# Sale / special price (issue #507 depends on this)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.stem)
def test_sale_rows_flagged_and_mirrored(crawler, path):
    """DA rows: price is the sale price, mirrored into special_price."""
    products = parse_fixture(crawler, path)
    sale = {p.product_id: p for p in products if p.special_price is not None}
    # Three DA rows in the fixtures: 708849, 728314 and 671202
    assert set(sale) == {"708849", "728314", "671202"}
    for product in sale.values():
        assert product.special_price == product.price


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.stem)
def test_non_sale_rows_have_no_special_price(crawler, path):
    products = parse_fixture(crawler, path)
    for product in products:
        if product.special_price is None:
            continue
        assert product.special_price == product.price


def test_sale_anchor_is_the_regular_price(crawler):
    """On DA rows Bazna cijena is the pre-sale price, higher than the price."""
    products = parse_fixture(crawler, FIXTURE_FILES[0])
    by_id = {p.product_id: p for p in products}
    assert by_id["708849"].anchor_price == Decimal("579.99")
    assert by_id["708849"].anchor_price > by_id["708849"].price
    assert by_id["671202"].anchor_price == Decimal("59.99")
    assert by_id["671202"].anchor_price > by_id["671202"].price
    # On NE rows bazna equals the price
    assert by_id["716027"].anchor_price == by_id["716027"].price


# ---------------------------------------------------------------------------
# Anchor price date (NN reference dates from the dated sidrena columns)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.stem)
def test_anchor_date_2025_column(crawler, path):
    products = parse_fixture(crawler, path)
    by_id = {p.product_id: p for p in products}
    # 671202 fills "Sidrena cijena na 02.05.2025"
    assert by_id["671202"].anchor_price_date == "2025-05-02"


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.stem)
def test_anchor_date_2026_column(crawler, path):
    products = parse_fixture(crawler, path)
    by_id = {p.product_id: p for p in products}
    # The NE rows fill "Sidrena cijena na 10.09.2026"
    assert by_id["716027"].anchor_price_date == "2026-09-10"


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.stem)
def test_anchor_date_none_when_neither_column_filled(crawler, path):
    products = parse_fixture(crawler, path)
    by_id = {p.product_id: p for p in products}
    # 728314 fills neither dated column
    assert by_id["728314"].anchor_price is not None
    assert by_id["728314"].anchor_price_date is None


# ---------------------------------------------------------------------------
# Row filtering
# ---------------------------------------------------------------------------


def test_low_price_rows_skipped(crawler):
    products = parse_fixture(crawler, FIXTURE_FILES[0])
    ids = {p.product_id for p in products}
    # AKTIVACIJA LOYALITY KARTICA at 0,01 € is below MIN_PRICE
    assert "601100" not in ids
    assert crawler._skipped_low_price == 1


def test_empty_unit_kept(crawler):
    products = parse_fixture(crawler, FIXTURE_FILES[0])
    by_id = {p.product_id: p for p in products}
    # 9037069 has no unit; the row is kept with an empty unit
    assert by_id["9037069"].unit == ""


def test_quantity_kept_verbatim(crawler):
    products = parse_fixture(crawler, FIXTURE_FILES[0])
    by_id = {p.product_id: p for p in products}
    assert by_id["1255316"].quantity == "4,0000"


# ---------------------------------------------------------------------------
# File name pattern and store mapping
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "filename,store_id",
    [
        # Current format since 2026-11-20 (double underscore after Emmezeta)
        (
            "Emmezeta__30777726033_Specijalizirana-prodavaonica-neprehrambenih-"
            "proizvoda_Vukovarska-26_DU_ROBA_23_20261207_0013.csv",
            "DU",
        ),
        # Percent-encoded store code (ŽI)
        (
            "Emmezeta__30777726033_Specijalizirana-prodavaonica-neprehrambenih-"
            "proizvoda_Sini%C5%A1e-Glava%C5%A1evi%C4%87a-1_%C5%BDI_ROBA_23_"
            "20261207_0012.csv",
            "%C5%BDI",
        ),
        # Legacy single-underscore format of 2026-11-18/19
        (
            "Emmezeta_30777726033_Specijalizirana-prodavaonica-neprehrambenih-"
            "proizvoda_Vukovarska-26_DU_ROBA_22_20261119_0907.csv",
            "DU",
        ),
    ],
)
def test_file_pattern_matches_real_names(filename, store_id):
    m = EmmezetaCrawler.FILE_PATTERN.search(filename)
    assert m, filename
    assert m.group(1) == store_id


@pytest.mark.parametrize(
    "filename",
    [
        # Services files are skipped (ktc precedent)
        "Emmezeta__30777726033_X_Vukovarska-26_DU_USLUGE_22_20261207_0012.csv",
        # The national USLUGE artifact file
        "Emmezeta__30777726033_USLUGE_1_20261124_0907.csv",
        # Not a price list at all
        "csv_list.html",
    ],
)
def test_file_pattern_rejects_other_names(filename):
    assert not EmmezetaCrawler.FILE_PATTERN.search(filename)


def test_store_mapping_unknown_store_kept(crawler, caplog):
    """enrichment/stores.csv has no emmezeta rows yet: empty details + warning."""
    with caplog.at_level(logging.WARNING):
        store = crawler.get_mapped_store("DU", "Emmezeta DU")
    assert store.chain == "emmezeta"
    assert store.store_id == "DU"
    assert store.city == ""
    assert any("emmezeta" in r.message.lower() for r in caplog.records)


def test_store_urls_filters_date_and_version(crawler, monkeypatch):
    """get_store_urls keeps the latest file per store and the requested date.

    Version is (export time, sequence): a later export time wins even with a
    lower sequence number, as in Mueller.
    """
    date = datetime.date(2026, 12, 7)
    links = [
        # Later export time wins over the earlier one
        "https://s3.emmezeta.hr/csv/Emmezeta__30777726033_X_Vukovarska-26_DU_ROBA_23_20261207_0012.csv",
        "https://s3.emmezeta.hr/csv/Emmezeta__30777726033_X_Vukovarska-26_DU_ROBA_22_20261207_0013.csv",
        # A different day
        "https://s3.emmezeta.hr/csv/Emmezeta__30777726033_X_Vukovarska-26_DU_ROBA_21_20261206_0012.csv",
        # Services, skipped
        "https://s3.emmezeta.hr/csv/Emmezeta__30777726033_X_Vukovarska-26_DU_USLUGE_22_20261207_0012.csv",
    ]
    monkeypatch.setattr(crawler, "get_index_links", lambda: links)
    urls = crawler.get_store_urls(date)
    assert list(urls) == ["DU"]
    assert urls["DU"].endswith("DU_ROBA_22_20261207_0013.csv")
