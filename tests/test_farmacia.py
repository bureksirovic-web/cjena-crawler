"""Fixture tests for the Farmacia price-list adapter (cjena-hr#965).

Farmacia publishes one CSV price list per branch and one for its webshop on
https://farmacia.hr/cjenik. The branch and specialty shape is
semicolon-delimited; the webshop shape is comma-delimited with a different
column set. These tests lock the parsing of both shapes, the store metadata
(name, address, store type) the index page carries, the row filters
(service rows; zero-price rows, skipped only when the source marks them
unavailable) the adapter applies, the sale flags, the accepted price-column
spellings, and the archive selection/fallback with its publication-date
recording (Luna findings, PR #216): a file read for a date carries that
date, a latest.csv fallback carries the server's Last-Modified date, and
None when the server states none. They also lock the Luna-fix behavior of
PR #216: every latest.csv fallback is counted, including a store whose
archive holds no files at all; a latest.csv URL that is neither the webshop
root nor a numeric branch directory is rejected instead of being labeled
the webshop; and a sale-flagged zero-price row keeps no fabricated
special_price.

The lane owns only the adapter and its test file, so the fixtures are inline
rather than files under tests/fixtures/ (the same constraint the iNovine and
Tisak lanes worked under). The fixture rows are real rows the chain publishes,
quoted from the files saved under evidence/farmacia-965/ on 2026-12-09; the
DA sale-flag rows are synthetic (the saved webshop file carries only NE rows),
and synthetic product IDs follow the repo convention.

No network: the index page and the CSV files are served by a fake client.get,
so the full iter_stores path runs offline.
"""

import datetime
import logging
from decimal import Decimal

import httpx
import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.farmacia import FarmaciaCrawler
from crawler.store.models import Product

# A real branch CSV header and rows (branch001-latest.csv). The third row is a
# service ("usluga") and must be skipped; the first two are products. The
# second row has no unit or unit price, so the unit price falls back to the
# price. None of the rows carry a barkod, so the barcode is synthesized from
# the chain product ID.
BRANCH_CSV = (
    "sifra;naziv;vrsta;maloprodajna_cijena;jedinica_mjere;"
    "cijena_za_jedinicu_mjere;sidrena_cijena;sidrena_cijena_datum;"
    "barkod;dostupnost\n"
    "C052676;A CERUMEN SPREJ ZA UHO 40ml;proizvod;12.05;1L;301.25;"
    "12.05;2026-09-10;;dostupno\n"
    "C055103;ABASAGLAR KWIKPEN 100iu/ml5X3ML**LILLY;proizvod;45.96;;;"
    "45.96;2026-09-10;;nedostupno\n"
    "C080901;IZDAVANJE POTVRDE BROD.LJEKARNA;usluga;50.00;;;50.00;"
    "2026-09-10;;nedostupno\n"
)

# A real webshop CSV header and rows (webshop-latest.csv). The first row is a
# product with a quoted name containing a comma; the second row carries price
# 0.00 and is "nedostupno", but publishes sidrena_cijena 6.87, so it is kept
# like every other zero-price row (Luna FIX finding, PR #216).
WEBSHOP_CSV = (
    "naziv,sifra,brend,mjerna_jedinica,cijena_po_mjernoj_jedinici,"
    "maloprodajna_cijena,poseban_oblik_prodaje,"
    "naziv_posebnog_oblika_prodaje,sidrena_cijena,barkod,dostupnost\n"
    '"Melilax Pediatric, mikroklizma za djecu",C067942,MARIFARM,,,14.82,'
    "NE,,14.82,,dostupno\n"
    '"Proculin® Tears",C037905,"ALKALOID OSTALO",,,0.00,NE,,6.87,,'
    "nedostupno\n"
)

# A synthetic index page with one branch block and one webshop block, matching
# the structure the chain publishes (a block title, an address subtitle, a
# "latest.csv" link and a dated archive).
INDEX_HTML = (
    '<div class="block pricelist-section" id="pricelist-001">'
    '<div class="block-title">'
    "<strong>Farmacia 23 Bjelovar Mihanoviceva 8 001</strong>"
    "<span>&middot; Mihanoviceva 8 43000 Bjelovar</span>"
    "</div>"
    '<a class="action primary" '
    'href="https://farmacia.hr/cjenik/001/latest.csv">Preuzmi CSV</a>'
    "<details><a "
    'href="https://farmacia.hr/cjenik/001/x_001_1_2026-11-25_080013.csv">'
    "25. stu 2026.</a></details>"
    "</div>"
    '<div class="block pricelist-section" id="pricelist-webshop">'
    '<div class="block-title">'
    "<strong>FARMACIA-SPEC 938</strong>"
    "<span>&middot; WEB-SHOP</span>"
    "</div>"
    '<a class="action primary" '
    'href="https://farmacia.hr/cjenik/latest.csv">Preuzmi CSV</a>'
    "<details><a "
    'href="https://farmacia.hr/cjenik/farmacia-spec_web-shop_938_22_'
    '2026-12-08_050004.csv">08. pro 2026.</a></details>'
    "</div>"
)

# A block whose archive holds no files at all: the store still reads its
# latest.csv, and the fallback is counted and reported like any other
# (Luna finding 1, PR #216).
INDEX_HTML_NO_ARCHIVE = (
    '<div class="block pricelist-section" id="pricelist-003">'
    '<div class="block-title">'
    "<strong>Farmacia 3 Zagreb Ilica 20 003</strong>"
    "<span>&middot; Ilica 20 10000 Zagreb</span>"
    "</div>"
    '<a class="action primary" '
    'href="https://farmacia.hr/cjenik/003/latest.csv">Preuzmi CSV</a>'
    "</div>"
)

# A page with one store whose archive holds files for other dates and one
# store whose archive holds no files at all: for the wanted date both fall
# back to latest.csv, and every fallback must be counted (Luna finding 1,
# PR #216).
INDEX_HTML_BOTH_FALLBACKS = (
    '<div class="block pricelist-section" id="pricelist-001">'
    '<div class="block-title">'
    "<strong>Farmacia 23 Bjelovar Mihanoviceva 8 001</strong>"
    "<span>&middot; Mihanoviceva 8 43000 Bjelovar</span>"
    "</div>"
    '<a class="action primary" '
    'href="https://farmacia.hr/cjenik/001/latest.csv">Preuzmi CSV</a>'
    "<details><a "
    'href="https://farmacia.hr/cjenik/001/x_001_1_2026-11-25_080013.csv">'
    "25. stu 2026.</a></details>"
    "</div>"
    '<div class="block pricelist-section" id="pricelist-003">'
    '<div class="block-title">'
    "<strong>Farmacia 3 Zagreb Ilica 20 003</strong>"
    "<span>&middot; Ilica 20 10000 Zagreb</span>"
    "</div>"
    '<a class="action primary" '
    'href="https://farmacia.hr/cjenik/003/latest.csv">Preuzmi CSV</a>'
    "</div>"
)


@pytest.fixture(scope="module")
def crawler() -> FarmaciaCrawler:
    return FarmaciaCrawler()


def serve_offline(
    crawler: FarmaciaCrawler,
    monkeypatch: pytest.MonkeyPatch,
    pages: dict[str, tuple[bytes, dict[str, str]]],
) -> list[str]:
    """
    Point the crawler's client at canned responses; no network.

    pages maps URL to (content bytes, response headers). Returns the list of
    URLs the crawler requests, in order. Pacing is zeroed so the run is fast;
    the real fetch_text and the real Last-Modified reader run offline.
    """
    requested: list[str] = []

    def fake_get(url, **kwargs):
        requested.append(url)
        content, headers = pages[url]
        return httpx.Response(
            200, content=content, headers=headers, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(crawler, "REQUEST_DELAY", 0.0)
    monkeypatch.setattr(crawler.client, "get", fake_get)
    return requested


def test_parse_index_finds_branch_and_webshop(crawler):
    """The index yields one descriptor per block, branch and webshop alike."""
    descriptors = crawler.parse_index(INDEX_HTML)

    assert len(descriptors) == 2
    by_id = {d[0].store_id: d for d in descriptors}

    branch = by_id["001"][0]
    assert branch.chain == "farmacia"
    assert branch.store_type == "pharmacy"
    assert branch.name == "Farmacia 23 Bjelovar Mihanoviceva 8 001"
    assert branch.street_address == "Mihanoviceva 8"
    assert branch.zipcode == "43000"
    assert branch.city == "Bjelovar"
    assert by_id["001"][1] == "https://farmacia.hr/cjenik/001/latest.csv"
    assert by_id["001"][2] == {
        "2026-11-25": "https://farmacia.hr/cjenik/001/x_001_1_2026-11-25_080013.csv"
    }

    webshop = by_id["webshop"][0]
    assert webshop.store_type == "webshop"
    assert webshop.name == "FARMACIA-SPEC 938"
    assert webshop.city == ""
    assert by_id["webshop"][1] == "https://farmacia.hr/cjenik/latest.csv"
    assert by_id["webshop"][2] == {
        "2026-12-08": "https://farmacia.hr/cjenik/farmacia-spec_web-shop_938_22_2026-12-08_050004.csv"
    }


# Synthetic DA-sale rows in the webshop shape (the saved webshop file carries
# only NE rows): one row with the DA flag and a sale-form name, one with NE.
# Synthetic product IDs follow the repo convention.
SALE_WEBHOP_CSV = (
    "naziv,sifra,brend,mjerna_jedinica,cijena_po_mjernoj_jedinici,"
    "maloprodajna_cijena,poseban_oblik_prodaje,"
    "naziv_posebnog_oblika_prodaje,sidrena_cijena,barkod,dostupnost\n"
    "Test Akcija ARTIKAL,SYN-SALE-1,TESTBEND,,,9.99,DA,Akcija,12.99,,dostupno\n"
    "Test Navadni ARTIKAL,SYN-PLAIN-1,TESTBEND,,,5.50,NE,,7.00,,dostupno\n"
)


def test_parse_index_without_blocks_raises(crawler):
    """A page with no price-list blocks means the structure changed."""
    with pytest.raises(ValueError, match="No price-list sections"):
        crawler.parse_index("<html><body><p>nothing here</p></body></html>")


def test_unrecognized_latest_url_shape_rejected(crawler, caplog):
    """A latest.csv URL that is neither the webshop root nor a numeric
    branch directory is rejected with a warning, not silently assigned the
    shared "webshop" ID (Luna finding 2, PR #216). The validated block on
    the same page is still parsed."""
    html = (
        '<div class="block pricelist-section" id="pricelist-001">'
        '<div class="block-title">'
        "<strong>Farmacia 23 Bjelovar Mihanoviceva 8 001</strong>"
        "<span>&middot; Mihanoviceva 8 43000 Bjelovar</span>"
        "</div>"
        '<a href="https://farmacia.hr/cjenik/001/latest.csv">Preuzmi CSV</a>'
        "</div>"
        '<div class="block pricelist-section" id="pricelist-spec">'
        '<div class="block-title">'
        "<strong>Spec Store</strong>"
        "<span>&middot; Ulica 1 10000 Zagreb</span>"
        "</div>"
        '<a href="https://farmacia.hr/cjenik/spec-store/latest.csv">'
        "Preuzmi CSV</a>"
        "</div>"
    )
    caplog.set_level(logging.WARNING, logger="crawler.store.farmacia")
    descriptors = crawler.parse_index(html)

    # Only the validated numeric branch block survives; the unrecognized
    # shape is rejected, not labeled "webshop".
    assert [d[0].store_id for d in descriptors] == ["001"]
    assert descriptors[0][0].store_type == "pharmacy"
    assert any("unrecognized latest.csv URL" in r.getMessage() for r in caplog.records)


def test_parse_address_splits_street_city_zip():
    """The subtitle carries street, postcode and city in that order."""
    assert FarmaciaCrawler._parse_address("Mihanoviceva 8 43000 Bjelovar") == (
        "Mihanoviceva 8",
        "Bjelovar",
        "43000",
    )


def test_parse_address_without_postcode(crawler):
    """A subtitle with no five-digit token splits on its last token."""
    assert FarmaciaCrawler._parse_address("Some Street 21") == ("Some Street", "21", "")


def test_branch_csv_parses_products(crawler):
    """The branch shape parses into Products with the NN 132/2026 fields."""
    items = crawler.parse_csv(BRANCH_CSV, delimiter=";")

    # The service row is skipped; the two product rows are kept.
    assert len(items) == 2
    assert all(isinstance(item, Product) for item in items)

    first = items[0]
    assert first.product_id == "C052676"
    assert first.product == "A CERUMEN SPREJ ZA UHO 40ml"
    assert first.price == Decimal("12.05")
    assert first.unit_price == Decimal("301.25")
    assert first.unit == "1L"
    assert first.anchor_price == Decimal("12.05")
    assert first.anchor_price_date == "2026-09-10"
    assert first.available is True
    # No barkod in the file, so the barcode is synthesized from the chain ID.
    assert first.barcode == "farmacia:C052676"

    second = items[1]
    assert second.price == Decimal("45.96")
    # No unit price published, so it falls back to the price.
    assert second.unit_price == Decimal("45.96")
    assert second.available is False

    # The branch shape publishes no sale flag, so no row gets a special price.
    assert all(item.special_price is None for item in items)


def test_webshop_csv_parses_products(crawler):
    """The webshop shape parses with its own column names."""
    items = crawler.parse_csv(WEBSHOP_CSV, delimiter=",")

    # Both rows parse: the zero-price "nedostupno" row is kept too, so its
    # sidrena_cijena comparison price is not hidden (Luna FIX finding,
    # PR #216).
    assert len(items) == 2
    item = items[0]
    assert item.product_id == "C067942"
    assert item.product == "Melilax Pediatric, mikroklizma za djecu"
    assert item.brand == "MARIFARM"
    assert item.price == Decimal("14.82")
    assert item.anchor_price == Decimal("14.82")
    # The webshop shape states no anchor date, so it stays empty.
    assert item.anchor_price_date is None
    assert item.available is True
    # The zero-price row: the retail price stays the honest 0, the published
    # sidrena_cijena survives as the comparison price, no sale price is
    # fabricated from it, and the availability flag is stored.
    hidden = items[1]
    assert hidden.product_id == "C037905"
    assert hidden.price == Decimal("0.00")
    assert hidden.anchor_price == Decimal("6.87")
    assert hidden.special_price is None
    assert hidden.available is False


def test_fix_product_data_marks_sale(crawler):
    """A DA sale flag with a published anchor above the price stores the price
    as the special price: a real discount (Luna FIX finding, PR #216)."""
    data = {
        "product": "Test",
        "product_id": "X1",
        "brand": "",
        "quantity": "",
        "unit": "",
        "price": Decimal("9.99"),
        "unit_price": None,
        "barcode": "",
        "category": "",
        "special_sale_type": "Akcija",
        "anchor_price": Decimal("12.99"),
        "anchor_price_date": None,
        "on_special": True,
        "available": True,
    }
    fixed = crawler.fix_product_data(data)
    assert fixed["special_price"] == Decimal("9.99")
    assert fixed["price"] == Decimal("9.99")


def test_iter_stores_end_to_end_offline(crawler, monkeypatch):
    """The whole iter_stores path runs offline against a fake client.get."""
    pages = {
        FarmaciaCrawler.INDEX_URL: (INDEX_HTML.encode(), {}),
        "https://farmacia.hr/cjenik/001/latest.csv": (BRANCH_CSV.encode(), {}),
        "https://farmacia.hr/cjenik/latest.csv": (WEBSHOP_CSV.encode(), {}),
    }
    requested = serve_offline(crawler, monkeypatch, pages)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 9)))

    assert len(stores) == 2
    by_id = {store.store_id: store for store in stores}
    assert len(by_id["001"].items) == 2
    # Both webshop rows parse: the zero-price "nedostupno" row is kept too
    # (Luna FIX finding, PR #216).
    assert len(by_id["webshop"].items) == 2
    # Neither store has an archive file for 2026-12-09 (the branch archive
    # holds 2026-11-25, the webshop 2026-12-08), so both read latest.csv.
    assert "https://farmacia.hr/cjenik/001/latest.csv" in requested
    assert "https://farmacia.hr/cjenik/latest.csv" in requested
    assert not [url for url in requested if "_2026-" in url]


def test_iter_stores_prefers_dated_archive(crawler, monkeypatch):
    """A store with an archive file for the date reads it, not latest.csv."""
    pages = {
        FarmaciaCrawler.INDEX_URL: (INDEX_HTML.encode(), {}),
        "https://farmacia.hr/cjenik/001/x_001_1_2026-11-25_080013.csv": (
            BRANCH_CSV.encode(),
            {},
        ),
        "https://farmacia.hr/cjenik/latest.csv": (WEBSHOP_CSV.encode(), {}),
    }
    requested = serve_offline(crawler, monkeypatch, pages)

    stores = list(crawler.iter_stores(datetime.date(2026, 11, 25)))

    by_id = {store.store_id: store for store in stores}
    assert len(by_id["001"].items) == 2
    assert "https://farmacia.hr/cjenik/001/x_001_1_2026-11-25_080013.csv" in requested
    assert "https://farmacia.hr/cjenik/001/latest.csv" not in requested


def test_fallback_records_last_modified_date(crawler, monkeypatch, caplog):
    """A latest.csv fallback carries the file's real publication date, not
    the wanted date; an archive hit carries its own date (Luna finding 1,
    PR #216). The fallback is logged once per run, not per store."""
    pages = {
        FarmaciaCrawler.INDEX_URL: (INDEX_HTML.encode(), {}),
        "https://farmacia.hr/cjenik/001/x_001_1_2026-11-25_080013.csv": (
            BRANCH_CSV.encode(),
            {},
        ),
        "https://farmacia.hr/cjenik/latest.csv": (
            WEBSHOP_CSV.encode(),
            {"last-modified": "Tue, 08 Dec 2026 05:00:04 GMT"},
        ),
    }
    serve_offline(crawler, monkeypatch, pages)

    caplog.set_level(logging.INFO, logger="crawler.store.farmacia")
    stores = list(crawler.iter_stores(datetime.date(2026, 11, 25)))
    by_id = {store.store_id: store for store in stores}

    # The branch store matched its 2026-11-25 archive: its date is that date.
    branch_item = by_id["001"].items[0]
    assert branch_item.published_date == datetime.date(2026, 11, 25)
    assert branch_item.source_url == (
        "https://farmacia.hr/cjenik/001/x_001_1_2026-11-25_080013.csv"
    )
    assert branch_item.source_file == "x_001_1_2026-11-25_080013.csv"

    # The webshop has no file for 2026-11-25; it reads latest.csv, whose real
    # publication date the server states. It is NOT recorded as 2026-11-25.
    webshop_item = by_id["webshop"].items[0]
    assert webshop_item.published_date == datetime.date(2026, 12, 8)
    assert webshop_item.source_file == "latest.csv"
    assert webshop_item.source_url == "https://farmacia.hr/cjenik/latest.csv"

    fallback_logs = [
        r for r in caplog.records if "fell back to latest.csv" in r.getMessage()
    ]
    assert len(fallback_logs) == 1


def test_fallback_without_last_modified_stays_none(crawler, monkeypatch):
    """With no Last-Modified the publication date stays None; it is never
    guessed as the wanted date (Luna finding 1, PR #216). A block whose
    archive holds no files at all still reads its latest.csv."""
    pages = {
        FarmaciaCrawler.INDEX_URL: (INDEX_HTML_NO_ARCHIVE.encode(), {}),
        "https://farmacia.hr/cjenik/003/latest.csv": (BRANCH_CSV.encode(), {}),
    }
    serve_offline(crawler, monkeypatch, pages)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 9)))

    assert len(stores) == 1
    item = stores[0].items[0]
    assert item.published_date is None
    assert item.source_file == "latest.csv"


def test_fallback_unparseable_last_modified_stays_none(crawler, monkeypatch):
    """An unparseable Last-Modified leaves the date None rather than a guess."""
    pages = {
        FarmaciaCrawler.INDEX_URL: (INDEX_HTML_NO_ARCHIVE.encode(), {}),
        "https://farmacia.hr/cjenik/003/latest.csv": (
            BRANCH_CSV.encode(),
            {"last-modified": "not a date at all"},
        ),
    }
    serve_offline(crawler, monkeypatch, pages)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 9)))

    assert stores[0].items[0].published_date is None


def test_empty_archive_fallback_counted_and_reported(crawler, monkeypatch, caplog):
    """A store whose archive holds no files at all falls back to latest.csv
    like any other store: the fallback is counted and reported, and its
    products carry the file's real publication date, never the wanted date
    (Luna finding 1, PR #216)."""
    pages = {
        FarmaciaCrawler.INDEX_URL: (INDEX_HTML_NO_ARCHIVE.encode(), {}),
        "https://farmacia.hr/cjenik/003/latest.csv": (
            BRANCH_CSV.encode(),
            {"last-modified": "Tue, 01 Dec 2026 08:00:00 GMT"},
        ),
    }
    serve_offline(crawler, monkeypatch, pages)

    caplog.set_level(logging.INFO, logger="crawler.store.farmacia")
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 9)))

    assert len(stores) == 1
    item = stores[0].items[0]
    # The date the server states, not the wanted date.
    assert item.published_date == datetime.date(2026, 12, 1)

    fallback_logs = [
        r for r in caplog.records if "fell back to latest.csv" in r.getMessage()
    ]
    assert len(fallback_logs) == 1
    assert "1 Farmacia store(s)" in fallback_logs[0].getMessage()


def test_every_fallback_counted_including_empty_archive(crawler, monkeypatch, caplog):
    """A date-miss fallback and an archive-less fallback in one run are both
    counted and reported: an unavailable archive must not pass silently
    (Luna finding 1, PR #216). Neither store's products claim the wanted
    date."""
    pages = {
        FarmaciaCrawler.INDEX_URL: (INDEX_HTML_BOTH_FALLBACKS.encode(), {}),
        "https://farmacia.hr/cjenik/001/latest.csv": (BRANCH_CSV.encode(), {}),
        "https://farmacia.hr/cjenik/003/latest.csv": (
            BRANCH_CSV.encode(),
            {"last-modified": "Tue, 01 Dec 2026 08:00:00 GMT"},
        ),
    }
    serve_offline(crawler, monkeypatch, pages)

    caplog.set_level(logging.INFO, logger="crawler.store.farmacia")
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 9)))

    by_id = {store.store_id: store for store in stores}
    assert set(by_id) == {"001", "003"}
    # Neither store read an archive file; both fell back to latest.csv.
    assert all(
        item.published_date != datetime.date(2026, 12, 9)
        for store in stores
        for item in store.items
    )
    assert by_id["003"].items[0].published_date == datetime.date(2026, 12, 1)

    fallback_logs = [
        r for r in caplog.records if "fell back to latest.csv" in r.getMessage()
    ]
    assert len(fallback_logs) == 1
    assert "2 Farmacia store(s)" in fallback_logs[0].getMessage()


def test_webshop_sale_flag_rows(crawler):
    """A DA sale-flag row stores the price as both regular and special; an NE
    row stores no special price (Luna finding 2, PR #216)."""
    items = crawler.parse_csv(SALE_WEBHOP_CSV, delimiter=",")

    assert len(items) == 2
    da, ne = items
    assert da.special_sale_type == "Akcija"
    assert da.price == Decimal("9.99")
    assert da.special_price == Decimal("9.99")
    # No sale form name and no sale flag on the NE row: nothing special.
    assert not ne.special_sale_type
    assert ne.special_price is None


def test_zero_price_sale_row_no_fabricated_special_price(crawler):
    """A zero-price row flagged DA keeps the honest 0 and gets no fabricated
    special_price: the base parser reads a 0 special_price as none, so the
    sale-price mirror must not run on a price the chain did not publish
    (Luna finding 3, PR #216). The sale flag is preserved through
    special_sale_type."""
    csv_text = (
        "naziv,sifra,brend,mjerna_jedinica,cijena_po_mjernoj_jedinici,"
        "maloprodajna_cijena,poseban_oblik_prodaje,"
        "naziv_posebnog_oblika_prodaje,sidrena_cijena,barkod,dostupnost\n"
        "Test Zero Sale ARTIKAL,SYN-ZS-1,TESTBEND,,,0.00,DA,Akcija,0.00,,"
        "dostupno\n"
    )
    items = crawler.parse_csv(csv_text, delimiter=",")

    # An available zero-price row is kept for review (Luna finding 2).
    assert len(items) == 1
    item = items[0]
    assert item.price == Decimal("0.00")
    # No sale price fabricated: 0 means the chain published no price, and
    # the base parser reads a 0 special_price as none.
    assert item.special_price is None
    # The sale flag itself survives.
    assert item.special_sale_type == "Akcija"


def test_webshop_da_row_without_anchor_no_fabricated_special_price(crawler):
    """A DA webshop row with no anchor/regular price keeps the sale flag but
    does NOT fabricate a special_price (Luna FIX finding, PR #216). The source
    publishes no discount amount and no regular price on such a row, so
    mirroring the price into special_price would show an undiscounted price
    as a sale; the flag alone carries the sale and no sale price is invented."""
    csv_text = (
        "naziv,sifra,brend,mjerna_jedinica,cijena_po_mjernoj_jedinici,"
        "maloprodajna_cijena,poseban_oblik_prodaje,"
        "naziv_posebnog_oblika_prodaje,sidrena_cijena,barkod,dostupnost\n"
        "Test Akcija BEZ SIDRE,SYN-NS-1,TESTBEND,,,9.99,DA,Akcija,,,dostupno\n"
    )
    items = crawler.parse_csv(csv_text, delimiter=",")

    # An available DA row is kept for review.
    assert len(items) == 1
    item = items[0]
    # The sale flag survives...
    assert item.special_sale_type == "Akcija"
    # ...but no sale price is fabricated: no sidrena_cijena anchor means the
    # source provides no discount reference, so special_price stays None and
    # the undiscounted 9.99 is not presented as a sale.
    assert item.special_price is None
    assert item.price == Decimal("9.99")


def test_webshop_ne_row_with_sale_type_not_treated_as_on_sale(crawler):
    """A webshop row the chain explicitly marks NE keeps no special_price even
    when the sale-type column happens to be populated (Luna FIX finding, PR
    #216). OR-ing the flag with a populated special_sale_type treated such a
    row as on sale and stored the price as a sale price from the anchor; the
    gate is the explicit poseban_oblik_prodaje flag being true alone. The sale
    form name is still stored on the row."""
    csv_text = (
        "naziv,sifra,brend,mjerna_jedinica,cijena_po_mjernoj_jedinici,"
        "maloprodajna_cijena,poseban_oblik_prodaje,"
        "naziv_posebnog_oblika_prodaje,sidrena_cijena,barkod,dostupnost\n"
        "Test NE Sale ARTIKAL,SYN-NE-1,TESTBEND,,,14.99,NE,Akcija,19.99,,"
        "dostupno\n"
    )
    items = crawler.parse_csv(csv_text, delimiter=",")

    assert len(items) == 1
    item = items[0]
    # The explicit flag is NE: no sale handling runs.
    assert item.price == Decimal("14.99")
    assert item.special_price is None
    # The sale form name survives as data; it is not a sale gate.
    assert item.special_sale_type == "Akcija"


def test_parse_address_edge_cases():
    """Empty subtitles and middot separators parse without inventing parts."""
    assert FarmaciaCrawler._parse_address("") == ("", "", "")
    assert FarmaciaCrawler._parse_address("Mihanoviceva 8 · 43000 Bjelovar") == (
        "Mihanoviceva 8",
        "Bjelovar",
        "43000",
    )
    # A subtitle that is only a postcode leaves street and city empty.
    assert FarmaciaCrawler._parse_address("43000") == ("", "", "43000")


def test_duplicate_date_archive_keeps_first_listed(crawler):
    """Two archive rows for one date: the page lists newest-first, so the
    first seen is kept (Luna finding 2, PR #216)."""
    html = (
        '<div class="block pricelist-section">'
        '<div class="block-title"><strong>Store X</strong>'
        "<span>&middot; Ulica 1 10000 Zagreb</span></div>"
        '<a href="https://farmacia.hr/cjenik/002/latest.csv">Preuzmi CSV</a>'
        "<details>"
        '<a href="https://farmacia.hr/cjenik/002/x_002_1_2026-11-20_080017.csv">'
        "20. stu 2026.</a>"
        '<a href="https://farmacia.hr/cjenik/002/x_002_2_2026-11-20_131917.csv">'
        "20. stu 2026. (2)</a>"
        "</details>"
        "</div>"
    )
    descriptors = crawler.parse_index(html)

    assert descriptors[0][2] == {
        "2026-11-20": "https://farmacia.hr/cjenik/002/x_002_1_2026-11-20_080017.csv"
    }


# Synthetic rows in the webshop shape carrying the space-separated retail
# price header "maloprodajna cijena" (the defensive alternate spelling;
# the header the webshop actually publishes is "maloprodajna_cijena",
# covered by WEBSHOP_CSV above). Synthetic product IDs follow the repo
# convention.
ALT_HEADER_WEBSHOP_CSV = (
    "naziv,sifra,brend,mjerna_jedinica,cijena_po_mjernoj_jedinici,"
    "maloprodajna cijena,poseban_oblik_prodaje,"
    "naziv_posebnog_oblika_prodaje,sidrena_cijena,barkod,dostupnost\n"
    "Test Alt Header ARTIKAL,SYN-ALT-1,TESTBEND,,,7.77,NE,,7.77,,dostupno\n"
)


def test_price_header_alternate_spelling_accepted(crawler):
    """A file whose retail price column carries the alternate spelling is
    accepted, not rejected (Luna finding 1, PR #216). The price is read
    from that column."""
    items = crawler.parse_csv(ALT_HEADER_WEBSHOP_CSV, delimiter=",")

    assert len(items) == 1
    assert items[0].product_id == "SYN-ALT-1"
    assert items[0].price == Decimal("7.77")
    assert items[0].anchor_price == Decimal("7.77")


def test_price_header_missing_rejects_file(crawler):
    """A file carrying neither retail-price spelling is still abandoned:
    the column check must not become lenient (Luna finding 1, PR #216)."""
    csv_text = (
        "naziv,sifra,brend,dostupnost\n"
        "Test No Price ARTIKAL,SYN-NOPRICE-1,TESTBEND,dostupno\n"
    )
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv(csv_text, delimiter=",")


def test_keep_row_zero_price_rows_kept_regardless_of_availability(crawler):
    """A zero-price row is kept whatever the availability flag (Luna FIX
    finding, PR #216). An earlier revision dropped zero-price rows marked
    "nedostupno" as not-for-sale, but 375 of the 390 zero-price rows in the
    2026-12-09 webshop file publish a positive sidrena_cijena, so dropping
    them hid a valid NN 132/2026 comparison price."""

    def row(price: str, dostupnost: str | None) -> dict[str, str]:
        data = {"naziv": "Test", "sifra": "SYN-ZP-1", "maloprodajna_cijena": price}
        if dostupnost is not None:
            data["dostupnost"] = dostupnost
        return data

    # The evidence pattern: every zero-price row is "nedostupno"; the rows
    # are kept so their comparison prices survive.
    assert crawler.keep_row(row("0.00", "nedostupno")) is True
    # An available zero-price row is retained for review.
    assert crawler.keep_row(row("0.00", "dostupno")) is True
    # A zero-price row the source does not mark either way is retained.
    assert crawler.keep_row(row("0.00", None)) is True
    # A priced row is kept regardless of availability.
    assert crawler.keep_row(row("12.05", "nedostupno")) is True


def test_zero_price_unavailable_row_with_anchor_not_hidden(crawler):
    """A zero-price "nedostupno" row that publishes a positive sidrena_cijena
    is kept, not dropped (Luna FIX finding, PR #216). Real row from the
    2026-12-09 webshop file (evidence/farmacia-965/webshop-latest.csv, and
    the same row in the dated archive file for 2026-12-09): 375 of the 390
    zero-price rows carry an anchor, and dropping them hid a valid NN
    132/2026 comparison price. The retail price stays the honest 0 — the
    anchor is kept as the comparison price, never substituted as the price.
    Pre-fix the row was dropped here (zero price + nedostupno)."""
    csv_text = (
        "naziv,sifra,brend,mjerna_jedinica,cijena_po_mjernoj_jedinici,"
        "maloprodajna_cijena,poseban_oblik_prodaje,"
        "naziv_posebnog_oblika_prodaje,sidrena_cijena,barkod,dostupnost\n"
        '"Proculin® Tears",C037905,"ALKALOID OSTALO",,,0.00,NE,,6.87,,'
        "nedostupno\n"
    )
    items = crawler.parse_csv(csv_text, delimiter=",")

    assert [item.product_id for item in items] == ["C037905"]
    item = items[0]
    # Zero is preserved as the retail price ...
    assert item.price == Decimal("0.00")
    # ... and the published anchor survives as the comparison price.
    assert item.anchor_price == Decimal("6.87")
    # The anchor is not substituted as the price and no sale price is
    # fabricated from it.
    assert item.special_price is None
    assert item.available is False


def test_zero_price_available_row_keeps_zero_not_unit_price(crawler):
    """An available row with maloprodajna_cijena=0 keeps the honest 0 and
    does not get unit_price substituted as the retail price (Luna finding,
    PR #216). Farmacia's unit price is the per-litre/per-kilo price NN
    101/2026 requires, so the base parser's zero-means-missing substitution
    would publish a false retail price possibly hundreds of euros too high.
    The 0 is the repo-wide "no price" value (price_flags, the importer's
    clean_price); the row survives so the chain's publication is not hidden,
    and no per-row error is logged."""
    csv_text = (
        "naziv,sifra,brend,mjerna_jedinica,cijena_po_mjernoj_jedinici,"
        "maloprodajna_cijena,poseban_oblik_prodaje,"
        "naziv_posebnog_oblika_prodaje,sidrena_cijena,barkod,dostupnost\n"
        "Test Ok ARTIKAL,SYN-OK-1,TESTBEND,,,5.00,NE,,5.00,,dostupno\n"
        "Test Zero Available ARTIKAL,SYN-ZP-2,TESTBEND,,,0.00,NE,,0.00,,"
        "dostupno\n"
    )
    items = crawler.parse_csv(csv_text, delimiter=",")

    # Both rows parse; the zero-price row carries price 0.00, not a
    # substituted retail price, and its unit price is 0 too (the webshop
    # publishes no cijena_po_mjernoj_jedinici for it either).
    assert [item.product_id for item in items] == ["SYN-OK-1", "SYN-ZP-2"]
    assert items[1].price == Decimal("0.00")
    assert items[1].unit_price == Decimal("0.00")


def test_zero_price_row_does_not_inherit_branch_unit_price(crawler):
    """The branch shape publishes cijena_za_jedinicu_mjere (per-litre/
    per-kilo price) next to maloprodajna_cijena=0: the base parser would
    substitute the unit price as the retail price — 301.25 EUR/L for a
    product whose retail price is published as 0 (Luna finding, PR #216).
    The adapter keeps the 0 and the published unit price untouched."""
    row = {
        "sifra": "C000001",
        "naziv": "TEST ZERO ARTIKAL",
        "vrsta": "proizvod",
        "maloprodajna_cijena": "0",
        "jedinica_mjere": "1L",
        "cijena_za_jedinicu_mjere": "301.25",
        "sidrena_cijena": "",
        "sidrena_cijena_datum": "",
        "barkod": "",
        "dostupnost": "dostupno",
    }
    assert crawler.keep_row(row) is True
    product = crawler.parse_csv_row(row)

    assert product.price == Decimal("0.00")
    # The published unit price survives; it is not published as the price.
    assert product.unit_price == Decimal("301.25")
    assert product.available is True


# --- Luna FIX findings (round 2), PR #216 ---------------------------------
# Regression tests for the two Luna FIX findings against sha 3a33803: each
# fails against the pre-fix code and passes after the fix.

# A decoy price-list file: same branch shape as BRANCH_CSV but a distinct
# product ID, so a test can tell which file a store actually read.
DECOY_ARCHIVE_CSV = (
    "sifra;naziv;vrsta;maloprodajna_cijena;jedinica_mjere;"
    "cijena_za_jedinicu_mjere;sidrena_cijena;sidrena_cijena_datum;"
    "barkod;dostupnost\n"
    "C999999;DECOY WRONG PRICE LIST;proizvod;1.11;;;1.11;2026-11-25;;"
    "dostupno\n"
)

# A block whose archive link carries an unrelated date: the date sits in a
# path segment, not in the archive file name's date position (the
# "..._YYYY-MM-DD_HHMMSS.csv" shape every real archive link carries, verified
# against all 1180 dated links of the 2026-12-09 census). Pre-fix, any date
# substring indexed the link as an archive date, so this decoy would be
# selected as the 2026-11-25 price list (Luna FIX finding 2, PR #216).
INDEX_HTML_DECOY_DATE = (
    '<div class="block pricelist-section" id="pricelist-001">'
    '<div class="block-title">'
    "<strong>Farmacia 23 Bjelovar Mihanoviceva 8 001</strong>"
    "<span>&middot; Mihanoviceva 8 43000 Bjelovar</span>"
    "</div>"
    '<a class="action primary" '
    'href="https://farmacia.hr/cjenik/001/latest.csv">Preuzmi CSV</a>'
    "<details>"
    '<a href="https://farmacia.hr/cjenik/001/2026-11-25/cjenik-pregled.csv">'
    "Pregled 25. stu 2026.</a>"
    "</details>"
    "</div>"
)


def test_fallback_report_logged_when_run_aborts_blocked(monkeypatch, caplog):
    """A CrawlerBlocked abort mid-loop must not swallow the fallback report
    (Luna FIX finding 1, PR #216): both stores below fall back to latest.csv
    for 2026-12-09, then the second store's download is refused with a 403,
    so the run aborts before the loop ends. The fallback count (2) must still
    be logged: the report runs in a finally block, so fallback use stays
    visible on interrupted runs."""
    # A fresh crawler: the blocked flag set by the 403 must not leak into
    # other tests through the module-scoped fixture.
    crawler = FarmaciaCrawler()
    pages = {
        FarmaciaCrawler.INDEX_URL: (INDEX_HTML_BOTH_FALLBACKS.encode(), {}),
        "https://farmacia.hr/cjenik/001/latest.csv": (BRANCH_CSV.encode(), {}),
        "https://farmacia.hr/cjenik/003/latest.csv": (BRANCH_CSV.encode(), {}),
    }

    def fake_get(url, **kwargs):
        if url == "https://farmacia.hr/cjenik/003/latest.csv":
            # 403 is in BLOCKED_STATUS: _with_retry marks the crawler
            # blocked and raises CrawlerBlocked, aborting the run mid-loop.
            return httpx.Response(
                403,
                headers={"server": "cloudflare"},
                request=httpx.Request("GET", url),
            )
        content, headers = pages[url]
        return httpx.Response(
            200, content=content, headers=headers, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(crawler, "REQUEST_DELAY", 0.0)
    monkeypatch.setattr(crawler.client, "get", fake_get)

    caplog.set_level(logging.INFO, logger="crawler.store.farmacia")
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 9)))

    fallback_logs = [
        r for r in caplog.records if "fell back to latest.csv" in r.getMessage()
    ]
    assert len(fallback_logs) == 1
    assert "2 Farmacia store(s)" in fallback_logs[0].getMessage()


def test_decoy_date_not_indexed_as_archive(crawler):
    """A date substring that is not in the archive file name's date position
    is not indexed as an archive date (Luna FIX finding 2, PR #216): the
    decoy link's date sits in a path segment, while the real archive links
    carry "..._YYYY-MM-DD_HHMMSS.csv". The decoy date must not appear in the
    archive map."""
    descriptors = crawler.parse_index(INDEX_HTML_DECOY_DATE)

    assert len(descriptors) == 1
    assert descriptors[0][2] == {}


def test_decoy_date_does_not_select_wrong_price_list(crawler, monkeypatch):
    """The decoy date never selects a price list for the wanted day (Luna
    FIX finding 2, PR #216): for 2026-11-25 the store has no real archive
    file, so it falls back to latest.csv and reads the real list; the decoy
    file is never downloaded and no product claims the wanted date from an
    unrelated file."""
    pages = {
        FarmaciaCrawler.INDEX_URL: (INDEX_HTML_DECOY_DATE.encode(), {}),
        "https://farmacia.hr/cjenik/001/latest.csv": (BRANCH_CSV.encode(), {}),
        "https://farmacia.hr/cjenik/001/2026-11-25/cjenik-pregled.csv": (
            DECOY_ARCHIVE_CSV.encode(),
            {},
        ),
    }
    requested = serve_offline(crawler, monkeypatch, pages)

    stores = list(crawler.iter_stores(datetime.date(2026, 11, 25)))

    assert len(stores) == 1
    store = stores[0]
    # The decoy is never downloaded: its date is not an archive date.
    assert (
        "https://farmacia.hr/cjenik/001/2026-11-25/cjenik-pregled.csv" not in requested
    )
    # The store read its real latest.csv (fallback), not the decoy file.
    assert store.items[0].product_id == "C052676"
    assert store.items[0].source_url == "https://farmacia.hr/cjenik/001/latest.csv"
    # No product claims the wanted date from an unrelated file.
    assert all(
        item.published_date != datetime.date(2026, 11, 25) for item in store.items
    )
