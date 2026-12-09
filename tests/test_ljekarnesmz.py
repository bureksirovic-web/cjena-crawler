"""Tests for the Ljekarne Sisačko-moslavačke županije adapter (issue #972).

Parser tests run against REAL published files under
evidence/smz-972/fixtures/ (downloaded 2026-12-08 from
https://ljekarnesmz.hr/bazne-cijene/, query download
?bazna_cijena_vazeci=<oznaka>&vrsta=roba), so the maps are pinned to what
the chain actually publishes: UTF-8 without BOM, CRLF, ";" delimiter,
dot decimal prices, the NN 101/2026 header plus the bazna_cijena anchor
and datum_bazne_cijene per-row date, the poseban_oblik_prodaje sale flag
(all NE so far) and the ean_barkod column that sometimes carries a valid
EAN-13 where "barkod" carries a truncated or internal code.

The index-page and network paths are mocked; no test touches the network.
"""

import csv
import datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest

from crawler.store.ljekarnesmz import LjekarnesmzCrawler

FIXTURES = Path(__file__).resolve().parents[1] / "evidence" / "smz-972" / "fixtures"
FIXTURE_FILES = [
    "ljekarna1-20261208.csv",
    "ljekarna7-20261208.csv",
]
INDEX_HTML = (FIXTURES / "index-20261208.html").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def crawler():
    return LjekarnesmzCrawler()


@pytest.fixture(scope="module")
def fixture_texts():
    """The raw text of both real files, as utf-8-sig (BOM stripped)."""
    return {
        name: (FIXTURES / name).read_text(encoding="utf-8-sig")
        for name in FIXTURE_FILES
    }


def raw_rows(text):
    return list(csv.DictReader(StringIO(text), delimiter=";"))


def test_chain_and_urls():
    assert LjekarnesmzCrawler.CHAIN == "ljekarne_smz"
    assert LjekarnesmzCrawler.INDEX_URL == "https://ljekarnesmz.hr/bazne-cijene/"


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_real_file_parses_every_row(crawler, fixture_texts, name):
    """No row of either real file is dropped: neither file publishes a
    price-0 row (the skip path stays dormant), counted independently
    from the raw CSV."""
    text = fixture_texts[name]
    products = crawler.parse_csv(text, delimiter=";")
    rows = raw_rows(text)
    n_zero = sum(1 for r in rows if Decimal(r["maloprodajna_cijena"]) == 0)
    assert len(products) == len(rows) - n_zero
    assert len(products) > 400  # the files really are price lists


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_price_matches_the_published_value(crawler, fixture_texts, name):
    """Prices parse with the dot decimal separator as published."""
    text = fixture_texts[name]
    rows = [r for r in raw_rows(text) if Decimal(r["maloprodajna_cijena"]) != 0]
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == len(rows)
    for row, product in zip(rows, products):
        assert product.price == Decimal(row["maloprodajna_cijena"])
        assert product.price > 0


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_product_id_and_name_from_file(crawler, fixture_texts, name):
    text = fixture_texts[name]
    rows = [r for r in raw_rows(text) if Decimal(r["maloprodajna_cijena"]) != 0]
    products = crawler.parse_csv(text, delimiter=";")
    assert [p.product_id for p in products] == [r["sifra"] for r in rows]
    # Text fields are whitespace-stripped by the parser (base contract).
    assert [p.product for p in products] == [r["naziv"].strip() for r in rows]


def test_anchor_price_and_its_date_from_file(crawler, fixture_texts):
    """The anchor price and its per-row reference date are read as
    published; the chain states the date in datum_bazne_cijene (ISO)."""
    text = fixture_texts["ljekarna1-20261208.csv"]
    rows = raw_rows(text)
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == len(rows)
    for row, product in zip(rows, products):
        assert product.anchor_price == Decimal(row["bazna_cijena"])
        assert product.anchor_price_date == row["datum_bazne_cijene"]
        # ISO dates pass parse_anchor_date unchanged
        assert product.anchor_price_date == row["datum_bazne_cijene"].strip()


def test_unit_price_kept_when_published(crawler):
    """The files publish cijena_za_jedinicu_mjere equal to the price on
    every measured row; the published unit price is kept."""
    row = {
        "naziv": "AC. BORICI SOL 3 % 100ml",
        "sifra": "C006799",
        "marka": "GOTOVI PRIPRAVCI",
        "neto_kolicina": "",
        "jedinica_mjere": "kom",
        "maloprodajna_cijena": "2.01",
        "poseban_oblik_prodaje": "NE",
        "cijena_za_jedinicu_mjere": "2.01",
        "barkod": "",
        "ean_barkod": "",
        "bazna_cijena": "2.01",
        "datum_bazne_cijene": "2026-05-02",
    }
    product = crawler.parse_csv_row(row)
    assert product.unit_price == Decimal("2.01")
    assert product.price == Decimal("2.01")
    assert product.unit == "kom"


def test_unit_price_falls_back_to_price(crawler):
    row = {
        "naziv": "TEST",
        "sifra": "T1",
        "marka": "T",
        "neto_kolicina": "",
        "jedinica_mjere": "",
        "maloprodajna_cijena": "12.05",
        "poseban_oblik_prodaje": "",
        "cijena_za_jedinicu_mjere": "",
        "barkod": "",
        "ean_barkod": "",
        "bazna_cijena": "",
        "datum_bazne_cijene": "",
    }
    assert crawler.parse_csv_row(row).unit_price == Decimal("12.05")


def test_ean_barkod_preferred_over_truncated_barkod(crawler):
    """Measured 2026-12-08: the "ENCIAN MEGAFIT" row of five files
    carries barkod "889425032" (a truncated code) next to ean_barkod
    "3859889425032", a valid EAN-13. The EAN form wins."""
    row = {
        "naziv": "ENCIAN MEGAFIT MAGNEZIJ EFFERV.",
        "sifra": "C014235",
        "marka": "ZADE ECIJEN",
        "neto_kolicina": "",
        "jedinica_mjere": "kom",
        "maloprodajna_cijena": "7.99",
        "poseban_oblik_prodaje": "NE",
        "cijena_za_jedinicu_mjere": "7.99",
        "barkod": "889425032",
        "ean_barkod": "3859889425032",
        "bazna_cijena": "7.99",
        "datum_bazne_cijene": "2026-05-02",
    }
    assert crawler.parse_csv_row(row).barcode == "3859889425032"


def test_ean_barkod_equals_barkod_kept(crawler):
    row = {
        "naziv": "ACIPAN TBL 28x20mg",
        "sifra": "C002650",
        "marka": "SANDOZ UKUPNO",
        "neto_kolicina": "",
        "jedinica_mjere": "kom",
        "maloprodajna_cijena": "2.75",
        "poseban_oblik_prodaje": "NE",
        "cijena_za_jedinicu_mjere": "2.75",
        "barkod": "3838957025305",
        "ean_barkod": "3838957025305",
        "bazna_cijena": "2.75",
        "datum_bazne_cijene": "2025-05-02",
    }
    assert crawler.parse_csv_row(row).barcode == "3838957025305"


def test_empty_barcode_falls_back_to_chain_id(crawler):
    """About 58% of the rows of the files have no barcode; the fallback
    barcode is ljekarne_smz:<sifra>."""
    row = {
        "naziv": "TEST",
        "sifra": "C019587",
        "marka": "EWOPHARMA OTC",
        "neto_kolicina": "",
        "jedinica_mjere": "kom",
        "maloprodajna_cijena": "12.05",
        "poseban_oblik_prodaje": "NE",
        "cijena_za_jedinicu_mjere": "12.05",
        "barkod": "",
        "ean_barkod": "",
        "bazna_cijena": "12.05",
        "datum_bazne_cijene": "2026-09-03",
    }
    assert crawler.parse_csv_row(row).barcode == "ljekarne_smz:C019587"


def test_sale_flag_ne_stays_none(crawler):
    """The chain publishes poseban_oblik_prodaje NE on every measured
    row; a NE flag leaves special_price unset (no fake sale)."""
    row = {
        "naziv": "TEST",
        "sifra": "T2",
        "marka": "T",
        "neto_kolicina": "",
        "jedinica_mjere": "kom",
        "maloprodajna_cijena": "5.00",
        "poseban_oblik_prodaje": "NE",
        "cijena_za_jedinicu_mjere": "5.00",
        "barkod": "",
        "ean_barkod": "",
        "bazna_cijena": "5.00",
        "datum_bazne_cijene": "2026-05-02",
    }
    product = crawler.parse_csv_row(row)
    assert product.special_price is None


def test_sale_flag_da_sets_special_price(crawler):
    """Armed but dormant today: a DA row stores the price as both
    regular and special (NO_DISCOUNT state, #37)."""
    row = {
        "naziv": "TEST AKCIJA",
        "sifra": "T3",
        "marka": "T",
        "neto_kolicina": "",
        "jedinica_mjere": "kom",
        "maloprodajna_cijena": "5.00",
        "poseban_oblik_prodaje": "DA",
        "cijena_za_jedinicu_mjere": "5.00",
        "barkod": "",
        "ean_barkod": "",
        "bazna_cijena": "7.00",
        "datum_bazne_cijene": "2026-05-02",
    }
    product = crawler.parse_csv_row(row)
    assert product.price == Decimal("5.00")
    assert product.special_price == Decimal("5.00")
    assert product.anchor_price == Decimal("7.00")


def test_zero_price_row_is_skipped(crawler):
    """The skip path is exercised against a synthetic row: a price-0 row
    is not for sale and never reaches the output."""
    assert crawler.keep_row({"maloprodajna_cijena": "0.00"}) is False
    assert crawler.keep_row({"maloprodajna_cijena": "1.20"}) is True


def test_index_page_parsed_without_network(monkeypatch):
    """get_index reads the real 2026-12-08 index page: 7 pharmacies with
    a current file are returned with their store metadata; the closed
    Ljekarna4 (no current link) is skipped."""
    crawler = LjekarnesmzCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kwargs: INDEX_HTML)
    entries = crawler.get_index(datetime.date(2026, 12, 8))

    assert len(entries) == 7
    assert [store.store_id for _url, store in entries] == [
        "Ljekarna1",
        "Ljekarna2",
        "Ljekarna3",
        "Ljekarna5",
        "Ljekarna6",
        "Ljekarna7",
        "Ljekarna8",
    ]
    for url, store in entries:
        assert url.startswith("https://ljekarnesmz.hr/?bazna_cijena_vazeci=")
        assert store.chain == "ljekarne_smz"
        assert store.store_type == "pharmacy"
        assert store.zipcode
        assert store.city
        assert store.street_address

    by_id = {store.store_id: store for _url, store in entries}
    assert by_id["Ljekarna1"].name == "Ljekarna 1"
    assert by_id["Ljekarna1"].street_address == "S. i A. Radića 48"
    assert by_id["Ljekarna1"].city == "Sisak"
    assert by_id["Ljekarna1"].zipcode == "44000"
    assert by_id["Ljekarna5"].name == "Ljekarna 5 · Lekenik"
    assert by_id["Ljekarna5"].city == "Lekenik"
    assert by_id["Ljekarna5"].zipcode == "44272"
    assert by_id["Ljekarna8"].city == "Hrvatska Dubica"


def test_index_without_network_rejects_other_dates(monkeypatch):
    """A date no file carries raises ValueError listing the available
    days (the normal-gap path in iter_stores logs and returns)."""
    crawler = LjekarnesmzCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kwargs: INDEX_HTML)
    with pytest.raises(ValueError, match="No price list found"):
        crawler.get_index(datetime.date(2026, 12, 7))


def test_iter_stores_parses_files_without_network(monkeypatch):
    """End-to-end on the real fixtures: the index is mocked to the real
    page, the two downloaded files are served from disk, and the stores
    come out with their products."""
    crawler = LjekarnesmzCrawler()
    texts = {
        "Ljekarna1": (FIXTURES / "ljekarna1-20261208.csv").read_text(
            encoding="utf-8-sig"
        ),
        "Ljekarna7": (FIXTURES / "ljekarna7-20261208.csv").read_text(
            encoding="utf-8-sig"
        ),
    }

    def fake_fetch(url, **kwargs):
        if url == LjekarnesmzCrawler.INDEX_URL:
            return INDEX_HTML
        for oznaka, text in texts.items():
            if f"bazna_cijena_vazeci={oznaka}" in url:
                return text
        raise AssertionError(f"unexpected URL {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 8)))

    # Only the two pharmacies whose files are on disk yield stores.
    assert [s.store_id for s in stores] == ["Ljekarna1", "Ljekarna7"]
    assert len(stores[0].items) == 1883
    assert len(stores[1].items) == 440
    first = stores[0].items[0]
    assert first.product_id == "C012979"
    assert first.price == Decimal("0.20")
