"""Tests for the Vaše zdravlje (Oktal) adapter (issue #968).

Parser tests run against the REAL published file saved under
evidence/vasezdravlje-968/aktualni.csv (fetched 2026-12-09 from
https://webljekarna.vasezdravlje.com/sidrene-cijene), so the maps are
pinned to what the chain actually publishes: UTF-8 with BOM, ";"
delimiter, comma decimal prices, the NN 132/2026 shape (anchor price
with a per-row reference date, a 0/1 sale flag with the sale name, an
availability column) and both barcode columns empty.

The index-page and network paths are mocked; no test touches the network.
"""

import csv
import datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest

from crawler.store.vasezdravlje import VasezdravljeCrawler

FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "evidence"
    / "vasezdravlje-968"
    / "aktualni.csv"
)

INDEX_HTML = """
<html><body>
<h2>Webshop – roba – https://webljekarna.vasezdravlje.com/</h2>
<p><a class="button btn-type-1"
   href="/Documents/cjenici/vasezdravlje-hr/aktualni.csv?v=1796768767"
   rel="nofollow">Preuzmi aktualni cjenik</a></p>
<p><a href="/Documents/cjenici/vasezdravlje-hr/usluge/aktualni.csv?v=1796768767"
   rel="nofollow">Preuzmi aktualni cjenik</a></p>
<p><a href="/Documents/cjenici/vasezdravlje-hr/10698224903_webshop_
   vasezdravlje-hr_ROBA_0002_20261208_2326.csv">stari export</a></p>
</body></html>
"""

USLUGE_ONLY_HTML = """
<html><body>
<p><a href="/Documents/cjenici/vasezdravlje-hr/usluge/aktualni.csv">samo usluge</a></p>
</body></html>
"""


@pytest.fixture(scope="module")
def crawler():
    return VasezdravljeCrawler()


@pytest.fixture(scope="module")
def fixture_text():
    """The raw text of the real file, as utf-8-sig (BOM stripped)."""
    return FIXTURE.read_text(encoding="utf-8-sig")


def raw_rows(text):
    return list(csv.DictReader(StringIO(text), delimiter=";"))


def test_chain_and_index_url():
    assert VasezdravljeCrawler.CHAIN == "vasezdravlje"
    assert VasezdravljeCrawler.INDEX_URL == (
        "https://webljekarna.vasezdravlje.com/sidrene-cijene"
    )


def test_real_file_parses_every_row(crawler, fixture_text):
    """No row of the real file is dropped: every row carries a price."""
    products = crawler.parse_csv(fixture_text, delimiter=";")
    rows = raw_rows(fixture_text)
    n_zero = sum(
        1 for r in rows if Decimal(r["maloprodajna_cijena"].replace(",", ".")) == 0
    )
    assert n_zero == 0  # the chain publishes no price-0 rows today
    assert len(products) == len(rows)
    assert len(rows) > 1000  # the fixture is the real national list


def test_price_matches_the_published_value(crawler, fixture_text):
    """Comma decimal prices parse to the published euro amounts."""
    products = crawler.parse_csv(fixture_text, delimiter=";")
    rows = raw_rows(fixture_text)
    assert len(products) == len(rows)
    for product, row in zip(products, rows):
        expected = Decimal(row["maloprodajna_cijena"].replace(",", "."))
        assert product.price == expected
        assert product.unit_price == Decimal(
            row["cijena_po_jedinici_mjere"].replace(",", ".")
        )


def test_anchor_price_and_per_row_date(crawler, fixture_text):
    """The anchor price and its reference date are published per row."""
    products = crawler.parse_csv(fixture_text, delimiter=";")
    rows = raw_rows(fixture_text)
    dates = {r["datum_sidrene_cijene"] for r in rows}
    assert "" not in dates and len(dates) > 1  # real per-row dates
    for product, row in zip(products, rows):
        assert product.anchor_price == Decimal(row["sidrena_cijena"].replace(",", "."))
        assert product.anchor_price_date == row["datum_sidrene_cijene"]


def test_availability_flag(crawler, fixture_text):
    """dostupno/nedostupno parse to True/False, never guessed."""
    products = crawler.parse_csv(fixture_text, delimiter=";")
    rows = raw_rows(fixture_text)
    counts = {"dostupno": 0, "nedostupno": 0}
    for product, row in zip(products, rows):
        assert row["dostupnost"] in counts
        assert product.available is (row["dostupnost"] == "dostupno")
        counts[row["dostupnost"]] += 1
    assert all(n > 0 for n in counts.values())


def test_sale_flag_and_name(crawler, fixture_text):
    """0/1 sale flag: sale rows keep the published price as special_price
    and carry the published sale name."""
    products = crawler.parse_csv(fixture_text, delimiter=";")
    rows = raw_rows(fixture_text)
    n_sale = sum(1 for r in rows if r["posebni_oblik_prodaje"] == "1")
    assert n_sale > 0  # the fixture really has sale rows
    for product, row in zip(products, rows):
        if row["posebni_oblik_prodaje"] == "1":
            assert product.special_price == product.price
            assert product.special_sale_type == row["naziv_posebnog_oblika_prodaje"]
        else:
            assert product.special_price is None
            # An empty sale name normalizes to None; a published name
            # without the flag would still carry through.
            assert (product.special_sale_type is None) == (
                not row["naziv_posebnog_oblika_prodaje"]
            )


def test_barcode_synthesized_from_sifra(crawler, fixture_text):
    """Both barcode columns are empty on every row today, so every
    product gets the synthetic <chain>:<sifra> code."""
    products = crawler.parse_csv(fixture_text, delimiter=";")
    rows = raw_rows(fixture_text)
    assert all(not r["barkod"].strip() and not r["ean_barkod"].strip() for r in rows)
    for product, row in zip(products, rows):
        assert product.barcode == f"vasezdravlje:{row['sifra']}"


def test_product_fields(crawler, fixture_text):
    """Name, product id, brand and unit carry through as published."""
    products = crawler.parse_csv(fixture_text, delimiter=";")
    rows = raw_rows(fixture_text)
    for product, row in zip(products, rows):
        # The parser strips surrounding whitespace, including the
        # non-breaking spaces some published names carry.
        assert product.product == row["naziv"].strip()
        assert product.product_id == row["sifra"]
        assert product.brand == row["marka"]
        assert product.unit == row["jedinica_mjere"]


def test_keep_row_skips_zero_price(crawler):
    assert crawler.keep_row({"maloprodajna_cijena": "0"}) is False
    assert crawler.keep_row({"maloprodajna_cijena": "0,00"}) is False
    assert crawler.keep_row({"maloprodajna_cijena": "12,99"}) is True


def test_get_index_picks_the_goods_list(crawler, monkeypatch):
    """The stable roba aktualni.csv wins; the usluge list and the dated
    exports are ignored."""
    monkeypatch.setattr(crawler, "fetch_text", lambda url: INDEX_HTML)
    url = crawler.get_index()
    assert url == (
        "https://webljekarna.vasezdravlje.com"
        "/Documents/cjenici/vasezdravlje-hr/aktualni.csv?v=1796768767"
    )


def test_get_index_without_goods_list(crawler, monkeypatch):
    """A page linking only the services list is a gap, not a break."""
    monkeypatch.setattr(crawler, "fetch_text", lambda url: USLUGE_ONLY_HTML)
    with pytest.raises(ValueError):
        crawler.get_index()


def test_iter_stores_yields_one_webshop_store(crawler, monkeypatch, fixture_text):
    """The crawl yields exactly one store: the national webshop list."""
    fetched: list[str] = []

    def fake_fetch(url, **kwargs):
        fetched.append(url)
        return INDEX_HTML if url.endswith("sidrene-cijene") else fixture_text

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 9)))
    assert fetched == [
        "https://webljekarna.vasezdravlje.com/sidrene-cijene",
        "https://webljekarna.vasezdravlje.com"
        "/Documents/cjenici/vasezdravlje-hr/aktualni.csv?v=1796768767",
    ]
    assert len(stores) == 1
    store = stores[0]
    assert store.chain == "vasezdravlje"
    assert store.store_id == "webshop"
    assert store.store_type == "webshop"
    assert store.city == "" and store.street_address == ""
    assert store.lat is None and store.lon is None  # never invented
    rows = raw_rows(fixture_text)
    assert len(store.items) == len(rows)
