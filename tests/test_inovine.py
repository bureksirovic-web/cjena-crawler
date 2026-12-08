"""Regression tests for the iNovine store parser (cjena-hr#30).

Issue #30 claimed the kiosk feeds' city/address/postcode were dropped
before the stores output was written. Measured on 2026-12-08 (lane
kiosk-fields-30): the iNovine parser extracts the fields from the store
dropdown text and the ChainWriter writes them — what was missing was
test coverage proving it. These tests lock the preservation in: a change
that drops city, address or postcode fails here. They also cover the one
drop path this lane hardened: a dropdown whose visible number is padded
differently from its value code ("o-009" vs "Kiosk 9 - ...") used to
lose the store's details; it keeps them now.

The fixture inputs are the real dropdown texts the feed publishes,
quoted in the parser's comments. The lane owns only the parser and its
test file, so the fixtures are inline rather than files under
tests/fixtures/.

No network: the price-list page and the CSV files are served by a fake
fetch_text, so the full get_all_products path runs offline.
"""

import csv
import datetime

import pytest
from bs4 import BeautifulSoup

from crawler.store.inovine import INovineCrawler
from crawler.store.output import ChainWriter

# The real file name of an iNovine store's goods list (inovine.py comment);
# the link URL has a random name, the file name carries the store code.
FILE_NAME = (
    "85031837779#KIOSK#Vukovarska_120_(autobusna_stanica)_51000_Rijeka#009#ROBA#26330#20261126_0315.csv"
)

# The real dropdown text of store 009 (inovine.py comment).
STORE_TEXT = "Kiosk 009 - Vukovarska 120 (autobusna stanica) 51000 Rijeka"

# A minimal rulebook-1584 goods list: the required columns plus one row.
CSV_CONTENT = (
    "Naziv artikla;Šifra artikla;Marka;Jedinica mjere;MP cijena;Akcija;"
    "Barkod;Bazna cijena\n"
    "Novine;1001;;kom;10.00;NE;1234567890123;10.00\n"
)


@pytest.fixture(scope="module")
def crawler() -> INovineCrawler:
    return INovineCrawler()


def test_make_store_preserves_city_address_zipcode(crawler):
    """cjena-hr#30: the fields extracted from the dropdown survive into the Store."""
    store = crawler.make_store("009", STORE_TEXT)

    assert store.chain == "inovine"
    assert store.store_id == "009"
    assert store.store_type == "kiosk"
    assert store.name == "Kiosk 009"
    assert store.city == "Rijeka"
    assert store.zipcode == "51000"
    assert store.street_address == "Vukovarska 120 (autobusna stanica)"


def test_make_store_preserves_fields_when_text_repeats_the_code(crawler):
    """The real feed repeats the code inside the address part ("Kiosk 770 - 770 - ...")."""
    store = crawler.make_store(
        "770", "Kiosk 770 - 770 - Savski gaj bb, Zagreb 10000 Zagreb"
    )

    assert store.city == "Zagreb"
    assert store.zipcode == "10000"
    assert "Savski gaj bb" in store.street_address


def test_make_store_tolerates_zero_padding_difference(crawler):
    """cjena-hr#30 hardening: the value's zeros may differ from the text's.

    The dropdown value "o-009" yields code "009"; when the visible text
    writes the number without the padding, the store used to lose its
    address, postcode and city. It keeps them now (numeric comparison).
    """
    store = crawler.make_store(
        "009", "Kiosk 9 - Vukovarska 120 (autobusna stanica) 51000 Rijeka"
    )

    assert store.city == "Rijeka"
    assert store.zipcode == "51000"
    assert store.street_address == "Vukovarska 120 (autobusna stanica)"


def test_make_store_other_stores_text_keeps_store_without_details(crawler, caplog):
    """Negative control: another store's text must not lend its details."""
    with caplog.at_level("WARNING"):
        store = crawler.make_store("009", "Kiosk 011 - Some Street 21000 Split")

    assert store.city == ""
    assert store.zipcode == ""
    assert store.street_address == ""
    # The store itself is kept, so its prices are not lost.
    assert store.store_id == "009"
    assert "Unexpected iNovine store name" in caplog.text


def test_get_stores_reads_dropdown(crawler):
    """The dropdown carries value and text per store; both survive."""
    html = (
        '<select name="invictus_trgovina">'
        '<option value="">Izberi trgovino</option>'
        f'<option value="o-009">{STORE_TEXT}</option>'
        "</select>"
    )
    soup = BeautifulSoup(html, "html.parser")

    stores = crawler.get_stores(soup)

    assert set(stores) == {"009"}
    value, text = stores["009"]
    assert value == "o-009"
    assert text == STORE_TEXT


def test_get_all_products_preserves_fields_end_to_end(crawler, monkeypatch):
    """cjena-hr#30: dropdown -> file -> Store keeps city/zip/street.

    The whole get_all_products path runs offline: fetch_text is replaced
    by a fake that serves the price-list page and the goods list from
    fixtures.
    """
    date = datetime.date(2026, 11, 26)
    index_url = INovineCrawler.INDEX_URL
    csv_url = "https://www.inovine.hr/cijene/random-file-name"

    def fake_fetch_text(url, encodings=None, prefix=None, attempts=None):
        if url == index_url:
            return (
                '<select name="invictus_trgovina">'
                f'<option value="o-009">{STORE_TEXT}</option>'
                "</select>"
                '<a class="invictus-cjenik-datoteke-ime-link" '
                f'href="/cijene/random-file-name">{FILE_NAME}</a>'
            )
        if url == csv_url:
            return CSV_CONTENT
        raise AssertionError(f"unexpected fetch: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch_text)

    stores = crawler.get_all_products(date)

    assert len(stores) == 1
    store = stores[0]
    assert store.city == "Rijeka"
    assert store.zipcode == "51000"
    assert store.street_address == "Vukovarska 120 (autobusna stanica)"
    assert len(store.items) == 1


def test_stores_csv_output_preserves_fields(crawler, tmp_path):
    """cjena-hr#30: the fields survive into the stores.csv the crawl writes."""
    store = crawler.make_store("009", STORE_TEXT)

    writer = ChainWriter(tmp_path / "inovine")
    writer.add(store)
    writer.finish()

    with open(
        tmp_path / "inovine" / "stores.csv", newline="", encoding="utf-8"
    ) as f:
        row = next(csv.DictReader(f))

    assert row["store_id"] == "009"
    assert row["address"] == "Vukovarska 120 (autobusna stanica)"
    assert row["city"] == "Rijeka"
    assert row["zipcode"] == "51000"