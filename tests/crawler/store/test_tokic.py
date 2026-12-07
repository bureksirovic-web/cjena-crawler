"""Tests for the Tokić adapter (issue bureksirovic-web/cjena-hr#533).

Parser tests run against trimmed leading excerpts (5000 lines each) of two
REAL published files under tests/fixtures/tokic/ (downloaded 2026-12-07 from
https://www.tokic.hr/cjenici/): the webshop file of 2026-12-07 and the
Poslovnica 2 file of 2026-12-05. The full files are ~8.9 MB each; see
adapter-tokic-report.md for the trimming note. The maps are pinned to what
the chain actually publishes: UTF-8 without BOM, ";" delimiter, comma
decimal prices, the NN 132/2026 shape (one price column plus a DA/NE sale
flag, no separate sale price, anchor price "Bazna cijena" without a
reference date, "EAN barkod" as the barcode column, no availability column).

The index-page and network paths are mocked; no test touches the network.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.tokic import TokicCrawler

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "tokic"
FIXTURE_FILES = [
    "20261207-webshop-excerpt.csv",
    "20261205-poslovnica-2-excerpt.csv",
]

# A real row of both fixtures (first data row): price 11,80 differs from the
# anchor 11,00, and the EAN is published.
REAL_ROW = {
    "Naziv robe": "MOBIL SUPER 2000 X1 10W40 1/1",
    "Šifra robe": "0067",
    "Marka robe": "MOBIL",
    "Neto količina": "1",
    "Jedinica mjere": "L",
    "Maloprodajna cijena": "11,80",
    "Poseban oblik prodaje": "NE",
    "Cijena za jedinicu mjere": "11,80",
    "Barkod": "",
    "EAN barkod": "5407008071066",
    "Bazna cijena": "11,00",
}


@pytest.fixture(scope="module")
def crawler():
    return TokicCrawler()


@pytest.fixture(scope="module")
def fixture_texts():
    """The raw text of both real excerpts."""
    return {
        name: (FIXTURES / name).read_text(encoding="utf-8") for name in FIXTURE_FILES
    }


def test_chain_and_index_url():
    assert TokicCrawler.CHAIN == "tokic"
    assert TokicCrawler.INDEX_URL == "https://www.tokic.hr/cjenici/"


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_real_file_parses_every_row(crawler, fixture_texts, name):
    """No row of either real file is dropped by the parser."""
    text = fixture_texts[name]
    products = crawler.parse_csv(text, delimiter=";")
    n_lines = len(text.splitlines()) - 1  # minus the header
    assert len(products) == n_lines


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_price_and_unit_price_match_the_published_values(crawler, fixture_texts, name):
    """Comma decimal prices parse; unit price is published per row."""
    import csv
    from io import StringIO

    rows = list(csv.DictReader(StringIO(fixture_texts[name]), delimiter=";"))
    products = crawler.parse_csv(fixture_texts[name], delimiter=";")
    assert len(products) == len(rows)
    for row, product in zip(rows, products):
        assert product.price == Decimal(row["Maloprodajna cijena"].replace(",", "."))
        assert product.unit_price == Decimal(
            row["Cijena za jedinicu mjere"].replace(",", ".")
        )
        assert product.price > 0


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_anchor_price_is_published_without_a_date(crawler, fixture_texts, name):
    """ "Bazna cijena" is the anchor; its header states no reference date."""
    products = crawler.parse_csv(fixture_texts[name], delimiter=";")
    assert all(p.anchor_price is not None for p in products)
    assert all(p.anchor_price_date is None for p in products)
    assert TokicCrawler.ANCHOR_PRICE_DATE is None


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_availability_is_not_published(crawler, fixture_texts, name):
    """The chain publishes no availability column; None must not be read as
    "unavailable" (#509)."""
    products = crawler.parse_csv(fixture_texts[name], delimiter=";")
    assert all(p.available is None for p in products)


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_no_sale_rows_in_the_real_files(crawler, fixture_texts, name):
    """Every published row of both files carries the sale flag NE."""
    products = crawler.parse_csv(fixture_texts[name], delimiter=";")
    assert all(p.special_price is None for p in products)


def test_bulk_row_unit_price_differs_from_price(crawler):
    """Line 45 of the 2026-12-05 file: 0,05 L of Loctite at 69,00 EUR, i.e.
    1380,00 EUR per litre — the unit price is published, not derived."""
    row = {
        "Naziv robe": "LOCTITE OSIGURAČ VIJAKA 50ML",
        "Šifra robe": "100003",
        "Marka robe": "LOCTITE",
        "Neto količina": "0,05",
        "Jedinica mjere": "L",
        "Maloprodajna cijena": "69,00",
        "Poseban oblik prodaje": "NE",
        "Cijena za jedinicu mjere": "1380,00",
        "Barkod": "",
        "EAN barkod": "9002010000064",
        "Bazna cijena": "69,00",
    }
    product = crawler.parse_csv_row(row)
    assert product.price == Decimal("69.00")
    assert product.unit_price == Decimal("1380.00")
    assert product.quantity == "0,05"


def test_barcode_from_ean_column(crawler):
    """The "Barkod" column is published empty; "EAN barkod" carries it."""
    product = crawler.parse_csv_row(REAL_ROW)
    assert product.barcode == "5407008071066"


def test_empty_ean_falls_back_to_chain_id(crawler):
    """7480 rows of the 2026-12-05 file have no EAN; the fallback barcode is
    tokic:<sifra> (base contract)."""
    row = dict(REAL_ROW)
    row["Šifra robe"] = "100023"
    row["EAN barkod"] = ""
    assert crawler.parse_csv_row(row).barcode == "tokic:100023"


def test_sale_flag_da_sets_special_price(crawler):
    """One price column plus a DA/NE flag: on DA rows the published price is
    the sale price (the Centar tehnike / EKUPI shape since NN 132/2026)."""
    row = dict(REAL_ROW)
    row["Poseban oblik prodaje"] = "DA"
    product = crawler.parse_csv_row(row)
    assert product.special_price == Decimal("11.80")
    assert product.price == Decimal("11.80")


def test_sale_flag_ne_leaves_no_special_price(crawler):
    product = crawler.parse_csv_row(REAL_ROW)
    assert product.special_price is None


def test_missing_required_column_raises(crawler):
    """A file without the anchor column is a breaking change: abandon it."""
    text = "Naziv robe;Šifra robe;Marka robe\nA;1;M\n"
    with pytest.raises(ValueError, match="bazna cijena"):
        crawler.parse_csv(text, delimiter=";")


def test_missing_optional_sale_flag_still_parses(crawler):
    """The sale flag is optional: a warning beats abandoning the file."""
    text = (
        "Naziv robe;Šifra robe;Marka robe;Jedinica mjere;"
        "Maloprodajna cijena;Cijena za jedinicu mjere;Bazna cijena;EAN barkod\n"
        "A;1;M;kom;1,00;1,00;1,00;1234567890123\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    assert products[0].price == Decimal("1.00")
    assert products[0].special_price is None


def test_parse_store_label_physical():
    crawler = TokicCrawler()
    name, address, city, store_type = crawler.parse_store_label(
        "Poslovnica 2 - Slavonska av. 3, Zagreb"
    )
    assert name == "Tokić Poslovnica 2"
    assert address == "Slavonska av. 3"
    assert city == "Zagreb"
    assert store_type == "poslovnica"


def test_parse_store_label_webshops():
    crawler = TokicCrawler()
    assert crawler.parse_store_label("Webshop") == (
        "Tokić webshop",
        "",
        "",
        "webshop",
    )
    assert crawler.parse_store_label("Tokić alati - webshop") == (
        "Tokić alati webshop",
        "",
        "",
        "webshop",
    )


def test_parse_store_label_unknown_keeps_prices():
    crawler = TokicCrawler()
    name, address, city, store_type = crawler.parse_store_label("Nepoznana radnja")
    assert name == "Tokić Nepoznana radnja"
    assert address == ""
    assert city == ""


def test_parse_file_name_store():
    crawler = TokicCrawler()
    info = crawler.parse_file_name(
        "74867487620_SPECIJALIZIRANA_PRODAVAONICA_NEPREHRAMBENIH_PROIZVODA_"
        "SLAVONSKAAV3_10000ZAGREB_P002_ROBA_005_20261205_0630.csv"
    )
    assert info == {
        "store_id": "P002",
        "time": "0630",
        "zip": "10000",
        "city": "Zagreb",
    }


def test_parse_file_name_webshop():
    crawler = TokicCrawler()
    info = crawler.parse_file_name(
        "74867487620_PRODAJA_PUTEM_INTERNETA_ULICA144BRIGADEHRVATSKEVOJSKE1A_"
        "10360SESVETE_WEB_ROBA_006_20261207_0630.csv"
    )
    assert info == {
        "store_id": "WEB",
        "time": "0630",
        "zip": "10360",
        "city": "Sesvete",
    }


def test_parse_file_name_alati_webshop_no_zip():
    crawler = TokicCrawler()
    info = crawler.parse_file_name(
        "74867487620_PRODAJA_PUTEM_INTERNETA_ULICA144BRIGADEHRVATSKEVOJSKE1A_"
        "ZAGREB_W01_ROBA_002_20261202_0630.csv"
    )
    assert info == {"store_id": "W01", "time": "0630", "city": "Zagreb"}


def test_parse_file_name_unexpected():
    crawler = TokicCrawler()
    assert crawler.parse_file_name("nedatumska.csv") is None


INDEX_HTML = """
<html><body>
<div class="accordion-item" data-name="Webshop">
  <a href="/tok-data/uploads/cjenici/2026-12-07/74867487620_PRODAJA_PUTEM_INTERNETA_X_10360SESVETE_WEB_ROBA_006_20261207_0630.csv">a</a>
  <a href="/tok-data/uploads/cjenici/2026-12-06/74867487620_PRODAJA_PUTEM_INTERNETA_X_10360SESVETE_WEB_ROBA_005_20261206_0630.csv">b</a>
</div>
<div class="accordion-item" data-name="Poslovnica 2 - Slavonska av. 3, Zagreb">
  <a href="/tok-data/uploads/cjenici/2026-12-07/74867487620_SPECIJALIZIRANA_Y_10000ZAGREB_P002_ROBA_005_20261207_0630.csv">c</a>
  <a href="/tok-data/uploads/cjenici/2026-12-07/74867487620_SPECIJALIZIRANA_Y_10000ZAGREB_P002_ROBA_005_20261207_1200.csv">d</a>
</div>
<div class="accordion-item" data-name="Poslovnica 7 - Ljudevita Posavskog 17, Zagreb">
  <a href="/tok-data/uploads/cjenici/2026-12-06/74867487620_SPECIJALIZIRANA_Z_10000ZAGREB_P007_ROBA_004_20261206_0630.csv">e</a>
</div>
</body></html>
"""


def test_get_index_filters_by_date_and_parses_stores(monkeypatch):
    crawler = TokicCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url: INDEX_HTML)

    results = crawler.get_index(datetime.date(2026, 12, 7))
    assert len(results) == 2  # the webshop and Poslovnica 2; Poslovnica 7 is 12-06

    by_id = {store.store_id: (url, store) for url, store in results}
    assert set(by_id) == {"WEB", "P002"}

    url, store = by_id["WEB"]
    assert url.endswith(
        "74867487620_PRODAJA_PUTEM_INTERNETA_X_10360SESVETE_WEB_ROBA_006_20261207_0630.csv"
    )
    assert store.chain == "tokic"
    assert store.name == "Tokić webshop"
    assert store.store_type == "webshop"
    assert store.city == "Sesvete"
    assert store.zipcode == "10360"

    url, store = by_id["P002"]
    # Two files for the date: the later export (1200) wins.
    assert url.endswith(
        "74867487620_SPECIJALIZIRANA_Y_10000ZAGREB_P002_ROBA_005_20261207_1200.csv"
    )
    assert store.name == "Tokić Poslovnica 2"
    assert store.store_type == "poslovnica"
    assert store.street_address == "Slavonska av. 3"
    assert store.city == "Zagreb"
    assert store.zipcode == "10000"


def test_get_index_no_files_for_date(monkeypatch):
    crawler = TokicCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url: INDEX_HTML)
    with pytest.raises(ValueError, match="No price list found"):
        crawler.get_index(datetime.date(2026, 1, 1))
