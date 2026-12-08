"""Regression tests for the Tisak store parser (cjena-hr#30).

Issue #30 claimed the kiosk feeds' city/address/postcode were dropped
before the stores output was written. Measured on 2026-12-08 (lane
kiosk-fields-30): the Tisak parser extracts the fields from the file
name and the ChainWriter writes them — what was missing was test
coverage proving it. These tests lock the preservation in: a change
that drops city, address or postcode fails here.

The fixture inputs are the real address strings the feed publishes,
quoted in the parser's own comments (actual store file names). The lane
owns only the parser and its test file, so the fixtures are inline
rather than files under tests/fixtures/.

No network: the index page and the CSV files are served by a fake
fetch_text, so the full iter_stores path runs offline.
"""

import csv
import datetime

import pytest
from bs4 import BeautifulSoup

from crawler.store.output import ChainWriter
from crawler.store.tisak import TisakCrawler

# The real file name of a Tisak store's goods list (tisak.py comment):
# the address part is street, postcode and city with "_" for spaces.
FILE_NAME = (
    "32497003047#KIOSK#MIROSLAVA_KRLEŽE_8_47104_KARLOVAC#930340#ROBA#26335#20261201_0406.csv"
)

# A minimal rulebook-1584 goods list: the required columns plus one row.
CSV_CONTENT = (
    "Naziv artikla;Šifra artikla;Marka;Jedinica mjere;MP cijena;Akcija;"
    "Barkod;Bazna cijena\n"
    "Novine;1001;;kom;10.00;NE;1234567890123;10.00\n"
)


@pytest.fixture(scope="module")
def crawler() -> TisakCrawler:
    return TisakCrawler()


# (address part of a file name, expected street, postcode, city) — the
# formats the feed publishes, per the parser's comments.
ADDRESSES = [
    ("MIROSLAVA_KRLEŽE_8_47104_KARLOVAC", "Miroslava Krleže 8", "47104", "KARLOVAC"),
    ("TRG_BANA_JELAČIĆA_15_10000_ZAGREB", "Trg Bana Jelačića 15", "10000", "ZAGREB"),
    # "_" becomes " "; a parenthesised alternate city name is stripped.
    ("PULA,_STOJA_14a_52100_PULA_(POLA)", "Pula, Stoja 14A", "52100", "PULA"),
]


@pytest.mark.parametrize("address,street,zipcode,city", ADDRESSES)
def test_make_store_preserves_city_address_zipcode(
    crawler, address, street, zipcode, city
):
    """cjena-hr#30: the fields extracted from the feed survive into the Store."""
    store = crawler.make_store("930340", address)

    assert store.chain == "tisak"
    assert store.store_id == "930340"
    assert store.city == city
    assert store.zipcode == zipcode
    assert store.street_address == street


def test_make_store_malformed_address_keeps_store_without_details(crawler, caplog):
    """Negative control: an unparseable address yields empty fields + a warning."""
    with caplog.at_level("WARNING"):
        store = crawler.make_store("930340", "ILLEGA")

    assert store.city == ""
    assert store.zipcode == ""
    assert store.street_address == ""
    # The store itself is kept, so its prices are not lost.
    assert store.store_id == "930340"
    assert store.store_type == "kiosk"
    assert "Unexpected Tisak address" in caplog.text


def test_get_files_extracts_address_from_index(crawler):
    """The index page's file names carry the address; get_files keeps it."""
    html = (
        '<ul class="tisak-price-list">'
        f'<li><a href="/cjenici/{FILE_NAME}">{FILE_NAME}</a></li>'
        "</ul>"
    )
    soup = BeautifulSoup(html, "html.parser")

    files = crawler.get_files(soup)

    assert len(files) == 1
    f = files[0]
    assert f.code == "930340"
    assert f.address == "MIROSLAVA_KRLEŽE_8_47104_KARLOVAC"
    assert f.day == "20261201"
    assert f.time == "0406"


def test_iter_stores_preserves_fields_end_to_end(crawler, monkeypatch):
    """cjena-hr#30: index page -> file name -> Store keeps city/zip/street.

    The whole iter_stores path runs offline: fetch_text is replaced by a
    fake that serves the index page and the goods list from fixtures.
    """
    date = datetime.date(2026, 12, 1)
    index_url = TisakCrawler.INDEX_URL
    csv_url = "https://www.tisak.hr/cjenici/" + FILE_NAME

    def fake_fetch_text(url, encodings=None, prefix=None, attempts=None):
        if url == index_url:
            return (
                '<ul class="tisak-price-list">'
                f'<li><a href="/cjenici/{FILE_NAME}">{FILE_NAME}</a></li>'
                "</ul>"
            )
        if url == csv_url:
            return CSV_CONTENT
        raise AssertionError(f"unexpected fetch: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch_text)

    stores = list(crawler.iter_stores(date))

    assert len(stores) == 1
    store = stores[0]
    assert store.city == "KARLOVAC"
    assert store.zipcode == "47104"
    assert store.street_address == "Miroslava Krleže 8"
    assert len(store.items) == 1


def test_stores_csv_output_preserves_fields(crawler, tmp_path):
    """cjena-hr#30: the fields survive into the stores.csv the crawl writes."""
    store = crawler.make_store("930340", "MIROSLAVA_KRLEŽE_8_47104_KARLOVAC")

    writer = ChainWriter(tmp_path / "tisak")
    writer.add(store)
    writer.finish()

    with open(tmp_path / "tisak" / "stores.csv", newline="", encoding="utf-8") as f:
        row = next(csv.DictReader(f))

    assert row["store_id"] == "930340"
    assert row["address"] == "Miroslava Krleže 8"
    # normalize_city maps "KARLOVAC" to its canonical form on write.
    assert row["city"] == "Karlovac"
    assert row["zipcode"] == "47104"