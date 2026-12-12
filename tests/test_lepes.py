"""Tests for the Ljekarne LEPEŠ adapter (bureksirovic-web/necesrazbojnice-crawler#448).

Parser tests run against the REAL published sample under
evidence/lepes/sample.csv: a range fetch (bytes 0-2047 requested; 300
bytes stored, cut mid-row) of the chain's price-list file, recorded in the
2026-12-11 pharmacy census
(~/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/verify/samples/
ljekarne-lepes.hr.txt). The two "#" lines the census tool prepended
(index/file provenance) are not part of the CSV and are stripped, the
remaining bytes are kept exactly as published — CRLF line endings and the
trailing row cut mid-name by the range fetch included.

The live site is reachable (the rig's DNS for ljekarne-lepes.hr resolves
as of 2026-12-12): the Cjenik index and both physical-location file names
under branch id 70300524887 were live-probed, and the second location's
real file name is carried in the test index fixture below. Tests still
run offline — the network paths are mocked at the adapter's fetch_text
boundary, following tests/test_cakovec.py and tests/test_istarske.py; no
test touches the network.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from crawler.crawl import CRAWLERS
from crawler.cli.daily import EXPECTED
from crawler.store.base import CrawlerBlocked
from crawler.store.lepes import LepesCrawler
from service.chain_categories import CHAIN_CATEGORIES
from service.chain_names import CHAIN_DISPLAY_NAMES

SAMPLE = Path(__file__).resolve().parents[1] / "evidence" / "lepes" / "sample.csv"

# The real published file name, from the census sample's provenance lines:
# branch identifier 70300524887, published 2026-12-09 at 08:22. This is the
# Tuhelj/Toplice dispensing unit's list.
REAL_URL = (
    "https://ljekarne-lepes.hr/UserDocsImages/Webcjenici/"
    "70300524887_LJEKARNE-LEPES_VELIKO-TRGOVISCE-LJEK-JED-TUH-TOPLICE"
    "_101_ROBA_001_20261209_0822.CSV"
)

# The second physical location the live site publishes under the SAME
# branch id 70300524887 (PR #467 review, S2-1): the Veliko Trgovišće
# TRG-S-I-F-TUĐMANA-4 location. Real file name, live-probed 2026-12-12
# against the Cjenik index; published 2026-12-03 at 07:29 (its newest ROBA
# file on the index at probe time).
TRG_URL = (
    "https://ljekarne-lepes.hr/UserDocsImages/Webcjenici/"
    "70300524887_LJEKARNE-LEPES_VELIKO-TRGOVISCE-TRG-S-I-F-TUĐMANA-4"
    "_100_ROBA_001_20261203_0729.CSV"
)

# The issue #448 ENRICHED guide's fixture: the real header and the first
# two complete rows of the published sample.
GUIDE_FIXTURE = (
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;bazna_cijena\n"
    "ABASAGLAR KWIKPEN 5*3 ML 100 I.J.;1001215;;;;45.96;;;;;45.96\n"
    "ABATIXENT FILM TBL 60x2,5mg     L *;0001028;;;;30.86;;;;;30.86\n"
)

# The same schema as one row, for the barcode-preference cases.
HEADER = (
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;bazna_cijena"
)

# A mock index page carrying the real file names plus the edge cases the
# guide lists: a newer same-branch file (latest wins), the SECOND physical
# location under the same branch id (S2-1: both locations must survive as
# separate entries), a services file (excluded), a second branch (its own
# latest), a lowercase ".csv" extension (case-insensitive), an http:// link,
# an off-host link (both rejected), and a non-price-list document (skipped).
INDEX_HTML = (
    """<!DOCTYPE html>
<html><body><ul>
<li><a href="/UserDocsImages/Webcjenici/70300524887_LJEKARNE-LEPES_VELIKO-TRGOVISCE-LJEK-JED-TUH-TOPLICE_101_ROBA_001_20261210_0815.CSV">Roba 10.12.</a></li>
<li><a href="""
    + '"'
    + REAL_URL
    + """">Roba 09.12.</a></li>
<li><a href="""
    + '"'
    + TRG_URL
    + """">Trg S. Tuđmana 4</a></li>
<li><a href="/UserDocsImages/Webcjenici/70300524887_LJEKARNE-LEPES_VELIKO-TRGOVISCE-LJEK-JED-TUH-TOPLICE_101_USLUGE_001_20261209_0822.CSV">Usluge</a></li>
<li><a href="/UserDocsImages/Webcjenici/88888_LJEKARNE-LEPES_DRUGA_JEDINICA_101_ROBA_001_20261209_0900.csv">Druga jedinica</a></li>
<li><a href="http://ljekarne-lepes.hr/UserDocsImages/Webcjenici/99999_LJEKARNE-LEPES_Bez_Veze_101_ROBA_001_20261209_0900.CSV">Bez veze</a></li>
<li><a href="https://other.example.org/UserDocsImages/Webcjenici/70300524887_LJEKARNE-LEPES_VELIKO-TRGOVISCE-LJEK-JED-TUH-TOPLICE_101_ROBA_001_20261209_0822.CSV">Tuđi host</a></li>
<li><a href="/UserDocsImages/Webcjenici/napomena.pdf">Napomena</a></li>
</ul></body></html>"""
)

# robots.txt content that allows everything (no Disallow line).
ROBOTS_ALLOW = "User-agent: *\n"

ROBOTS_URL = "https://ljekarne-lepes.hr/robots.txt"


@pytest.fixture(scope="module")
def crawler():
    """A crawler for the pure parser tests; no network involved."""
    return LepesCrawler()


def test_chain_and_index_url():
    assert LepesCrawler.CHAIN == "lepes"
    assert LepesCrawler.BASE_URL == "https://ljekarne-lepes.hr"
    # The guide: files are discovered through the Cjenik index page, never
    # through the hardcoded dated sample.
    assert LepesCrawler.INDEX_URL == "https://ljekarne-lepes.hr/web/cjenik/34141/"


def test_politeness_and_invalid_gtin_handling():
    # The guide: REQUEST_DELAY = 2.0 (ticket acceptance: >= 1 s/request).
    assert LepesCrawler.REQUEST_DELAY == 2.0
    # The guide: barcodes without a valid GTIN synthesize through the #416
    # mechanism (lepes:<sifra>), never export an invalid GTIN.
    assert LepesCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True


# --- the guide's failing test, verbatim ---------------------------------


def test_lepes_sample_preserves_sku_and_anchor_price():
    """The issue #448 ENRICHED guide's failing test: exactly two products
    from the real header and first two rows, sifra (leading zeros included)
    and bazna_cijena preserved, barcodes synthesized because the row
    publishes none."""
    crawler = LepesCrawler()
    products = crawler.parse_csv(GUIDE_FIXTURE, delimiter=";")
    assert len(products) == 2
    assert [(p.product_id, p.barcode, p.price, p.anchor_price) for p in products] == [
        ("1001215", "lepes:1001215", Decimal("45.96"), Decimal("45.96")),
        ("0001028", "lepes:0001028", Decimal("30.86"), Decimal("30.86")),
    ]
    for p in products:
        # The chain publishes no availability column and no anchor
        # reference date, so both stay None: absence must not be read as
        # "unavailable", and no date is invented.
        assert p.available is None
        assert p.anchor_price_date is None
        # The guide lists unit_price as None for these rows; the Product
        # model requires a Decimal, so the base contract's fallback applies
        # (fix_product_data falls an unpublished unit_price back to the
        # retail price — the same convention as Ljekarna Čakovec, Ljekarne
        # SDZ and Ljekarne Srce). The published cijena_za_jedinicu_mjere is
        # empty on every measured row.
        assert p.unit_price == p.price


# --- the real census sample ----------------------------------------------


def test_sample_file_parses_to_the_two_complete_rows(crawler):
    """The census sample is a truncated 2 KB range fetch: the header, two
    complete rows, and a third row cut mid-name. The cut row carries no
    price and is rejected during parsing — a malformed row must not become
    a product."""
    text = SAMPLE.read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 2
    assert products[0].product == "ABASAGLAR KWIKPEN 5*3 ML 100 I.J."
    assert products[0].product_id == "1001215"
    # Leading zeros in sifra are preserved (never read as a number).
    assert products[1].product_id == "0001028"
    assert products[1].product == "ABATIXENT FILM TBL 60x2,5mg     L *"
    for p in products:
        assert p.price == p.anchor_price
        assert p.barcode == f"lepes:{p.product_id}"
        assert p.available is None
        assert p.anchor_price_date is None


# --- barcode preference (guide edge case) ---------------------------------


def test_valid_ean_barkod_preferred_over_barkod(crawler):
    # 4006381333931 and 3859889425032 are both valid EAN-13s; the guide's
    # rule prefers ean_barkod.
    text = HEADER + "\n" + "X;0001028;;;;9.99;;;3859889425032;4006381333931;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == "4006381333931"


def test_valid_barkod_used_when_ean_barkod_empty(crawler):
    text = HEADER + "\n" + "X;0001028;;;;9.99;;;3859889425032;;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == "3859889425032"


def test_invalid_ean_barkod_falls_back_to_valid_barkod(crawler):
    # "12" is not a valid GTIN: the preference must fall through to barkod.
    text = HEADER + "\n" + "X;0001028;;;;9.99;;;3859889425032;12;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == "3859889425032"


def test_no_valid_barcode_synthesizes_chain_code(crawler):
    text = HEADER + "\n" + "X;0001028;;;;9.99;;;ABC;12;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == "lepes:0001028"


# --- keep_row (price guards) ----------------------------------------------


def test_zero_price_row_is_skipped(crawler):
    # Rows the chain publishes without a price (0.00) are not for sale.
    text = HEADER + "\n" + "X;0001028;;;;0.00;;;;;9.99\n"
    assert crawler.parse_csv(text, delimiter=";") == []


def test_missing_or_malformed_price_is_rejected_with_a_warning(crawler, caplog):
    text = HEADER + "\n" + "X;0001028;;;;9.99;;;;;9.99\n" + "Y;0001029;;;;abc;;;;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    assert products[0].product_id == "0001028"
    assert "0001029" in caplog.text


# --- index discovery (guide: never hardcode the dated sample) -------------


def test_get_index_page_selects_latest_roba_file_per_location():
    crawler = LepesCrawler()
    entries = crawler.get_index_page(INDEX_HTML, datetime.date(2026, 12, 10))
    # One entry per physical location: the newest file published on or
    # before the requested date; services files, postdate files, http://
    # and off-host links, and non-price-list documents are excluded.
    # Entries are ordered by store id. S2-1 (PR #467 review): the two
    # locations under branch 70300524887 ("L..." < "T...") are BOTH
    # selected — the Tuhelj/Toplice unit's newest file (2026-12-10) wins
    # over the census file (2026-12-09), and the TRG-S-I-F-TUĐMANA-4
    # location keeps its own newest file (2026-12-03).
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (
            "https://ljekarne-lepes.hr/UserDocsImages/Webcjenici/"
            "70300524887_LJEKARNE-LEPES_VELIKO-TRGOVISCE-LJEK-JED-TUH-TOPLICE"
            "_101_ROBA_001_20261210_0815.CSV",
            "70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-LJEK-JED-TUH-TOPLICE_101",
            datetime.date(2026, 12, 10),
        ),
        (
            TRG_URL,
            "70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-TRG-S-I-F-TUĐMANA-4_100",
            datetime.date(2026, 12, 3),
        ),
        (
            "https://ljekarne-lepes.hr/UserDocsImages/Webcjenici/"
            "88888_LJEKARNE-LEPES_DRUGA_JEDINICA_101_ROBA_001_20261209_0900.csv",
            "88888-LJEKARNE-LEPES_DRUGA_JEDINICA_101",
            datetime.date(2026, 12, 9),
        ),
    ]


def test_two_locations_under_one_branch_id_yield_two_distinct_stores(monkeypatch):
    # S2-1 (PR #467 review, live-probed 2026-12-12): the live site
    # publishes TWO distinct physical locations under the SAME branch id
    # 70300524887 — the Tuhelj/Toplice dispensing unit and the Veliko
    # Trgovišće TRG-S-I-F-TUĐMANA-4 location. Keying the per-location
    # "best file" dict by the bare branch id collapses them to one entry
    # and silently drops one location's price list, so iter_stores yields
    # 1 store while EXPECTED["lepes"] stores floor is 2 and the chain is
    # re-crawled forever. Both real file names must survive as separate
    # entries with DISTINCT store ids, and iter_stores must yield 2
    # stores.
    crawler = LepesCrawler()
    html = (
        "<html><body><ul>"
        f'<li><a href="{REAL_URL}">Tuhelj/Toplice</a></li>'
        f'<li><a href="{TRG_URL}">Trg S. Tuđmana 4</a></li>'
        "</ul></body></html>"
    )
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 10))
    assert len(entries) == 2
    store_ids = [store_id for _url, store_id, _published in entries]
    assert len(set(store_ids)) == 2
    assert all(store_id.startswith("70300524887-") for store_id in store_ids)

    # iter_stores must yield BOTH locations as separate stores.
    fetched = []

    def fake_fetch(url, **kwargs):
        fetched.append(url)
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        if url == LepesCrawler.INDEX_URL:
            return html
        return SAMPLE.read_text(encoding="utf-8-sig")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 10)))
    # Store ids sort "L..." before "T...", so the fetch order follows.
    assert fetched == [
        ROBOTS_URL,
        LepesCrawler.INDEX_URL,
        REAL_URL,
        TRG_URL,
    ]
    assert len(stores) == 2
    assert len({s.store_id for s in stores}) == 2
    assert all(s.chain == "lepes" and s.store_type == "pharmacy" for s in stores)


def test_get_index_page_ignores_files_published_after_the_date():
    crawler = LepesCrawler()
    entries = crawler.get_index_page(INDEX_HTML, datetime.date(2026, 12, 9))
    # The 20261210 file postdates the wanted date: the LJEK location falls
    # back to the 20261209 file (the list valid for 2026-12-09); the TRG
    # location keeps its own 20261203 file; branch 88888 keeps its only
    # file.
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (
            REAL_URL,
            "70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-LJEK-JED-TUH-TOPLICE_101",
            datetime.date(2026, 12, 9),
        ),
        (
            TRG_URL,
            "70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-TRG-S-I-F-TUĐMANA-4_100",
            datetime.date(2026, 12, 3),
        ),
        (
            "https://ljekarne-lepes.hr/UserDocsImages/Webcjenici/"
            "88888_LJEKARNE-LEPES_DRUGA_JEDINICA_101_ROBA_001_20261209_0900.csv",
            "88888-LJEKARNE-LEPES_DRUGA_JEDINICA_101",
            datetime.date(2026, 12, 9),
        ),
    ]


def test_get_index_page_without_recognized_links_raises():
    crawler = LepesCrawler()
    with pytest.raises(ValueError):
        crawler.get_index_page(
            "<html><body><p>Naslovnica</p></body></html>",
            datetime.date(2026, 12, 10),
        )


def test_get_index_page_skips_links_with_invalid_dates():
    crawler = LepesCrawler()
    # Luna finding (crawler#448, PR #467): the file-name pattern matches any
    # 8 digits, but not every 8-digit string is a real calendar date. One
    # link whose date digits are invalid (month 13) must be skipped with a
    # warning; the chain's other valid files are still selected, so the
    # chain is not marked incomplete because of a single bad link.
    html = (
        "<html><body><ul>"
        '<li><a href="/UserDocsImages/Webcjenici/70300524887_X_101_ROBA_001_20261340_0815.CSV">Bad date</a></li>'
        '<li><a href="/UserDocsImages/Webcjenici/88888_X_101_ROBA_001_20261209_0900.csv">Good date</a></li>'
        "</ul></body></html>"
    )
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 10))
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (
            "https://ljekarne-lepes.hr/UserDocsImages/Webcjenici/"
            "88888_X_101_ROBA_001_20261209_0900.csv",
            "88888-X_101",
            datetime.date(2026, 12, 9),
        ),
    ]
    # When EVERY link carries an invalid date, nothing valid remains and the
    # index still marks the chain incomplete (ValueError, as before).
    with pytest.raises(ValueError):
        crawler.get_index_page(
            "<html><body><ul>"
            '<li><a href="/UserDocsImages/Webcjenici/70300524887_X_101_ROBA_001_20261340_0815.CSV">Bad date</a></li>'
            "</ul></body></html>",
            datetime.date(2026, 12, 10),
        )


def test_invalid_date_link_is_skipped_not_fatal():
    # Orchestrator-named red-first pin for the Luna finding (crawler#448,
    # PR #467): PRICE_FILE_PATTERN accepts any 8 digits as a date, so a
    # link like ..._20261301_1200.csv (month 13) matches the pattern but
    # is not a real calendar date. Pre-fix, datetime.date(...) raised
    # ValueError and the whole chain was marked incomplete. The bad link
    # must be skipped, the valid link must still be selected, and
    # get_index_page must not raise.
    crawler = LepesCrawler()
    html = (
        "<html><body><ul>"
        '<li><a href="/UserDocsImages/Webcjenici/051_X_101_ROBA_001_20261201_1200.csv">Valid date</a></li>'
        '<li><a href="/UserDocsImages/Webcjenici/052_X_101_ROBA_001_20261301_1200.csv">Month 13</a></li>'
        "</ul></body></html>"
    )
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 10))
    assert len(entries) == 1
    url, store_id, published = entries[0]
    # Store ids carry the location token (S2-1 scheme): branch 051,
    # location "X" -> "051-X".
    assert store_id == "051-X_101"
    assert published == datetime.date(2026, 12, 1)
    assert url == (
        "https://ljekarne-lepes.hr/UserDocsImages/Webcjenici/"
        "051_X_101_ROBA_001_20261201_1200.csv"
    )


def test_get_index_downloads_the_cjenik_page(monkeypatch):
    crawler = LepesCrawler()
    fetched = []

    def fake_fetch(url, **kwargs):
        fetched.append(url)
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        return INDEX_HTML

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    entries = crawler.get_index(datetime.date(2026, 12, 10))
    assert fetched[0] == ROBOTS_URL
    assert fetched[1] == LepesCrawler.INDEX_URL
    # Three locations: the two under branch 70300524887 (S2-1) plus 88888.
    assert len(entries) == 3


# --- iter_stores (guide: incomplete downloads; no fabricated coordinates) -


def test_iter_stores_yields_one_store_per_location_with_provenance(monkeypatch):
    crawler = LepesCrawler()
    sample_text = SAMPLE.read_text(encoding="utf-8-sig")
    fetched = []

    def fake_fetch(url, **kwargs):
        fetched.append(url)
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        if url.endswith("34141/"):
            return INDEX_HTML
        return sample_text

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 10)))

    # Entries are ordered by store id: the two locations under branch
    # 70300524887 ("L..." < "T...") come before 88888 (S2-1: both
    # locations of the shared branch id survive as separate stores).
    assert [s.store_id for s in stores] == [
        "70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-LJEK-JED-TUH-TOPLICE_101",
        "70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-TRG-S-I-F-TUĐMANA-4_100",
        "88888-LJEKARNE-LEPES_DRUGA_JEDINICA_101",
    ]
    assert fetched == [
        ROBOTS_URL,
        LepesCrawler.INDEX_URL,
        "https://ljekarne-lepes.hr/UserDocsImages/Webcjenici/"
        "70300524887_LJEKARNE-LEPES_VELIKO-TRGOVISCE-LJEK-JED-TUH-TOPLICE"
        "_101_ROBA_001_20261210_0815.CSV",
        TRG_URL,
        "https://ljekarne-lepes.hr/UserDocsImages/Webcjenici/"
        "88888_LJEKARNE-LEPES_DRUGA_JEDINICA_101_ROBA_001_20261209_0900.csv",
    ]
    published_by_store = {
        "70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-LJEK-JED-TUH-TOPLICE_101": datetime.date(
            2026, 12, 10
        ),
        "70300524887-LJEKARNE-LEPES_VELIKO-TRGOVISCE-TRG-S-I-F-TUĐMANA-4_100": datetime.date(
            2026, 12, 3
        ),
        "88888-LJEKARNE-LEPES_DRUGA_JEDINICA_101": datetime.date(2026, 12, 9),
    }
    for store in stores:
        assert store.chain == "lepes"
        assert store.store_type == "pharmacy"
        assert len(store.items) == 2
        # Per-price provenance (#581): the file name carries the
        # publication date — recorded, never guessed. The wanted date is
        # 2026-12-10; each location's newest file on or before it wins
        # (the TRG location's is from 2026-12-03, 88888's from 2026-12-09).
        assert all(p.source_url for p in store.items)
        assert all(p.source_file for p in store.items)
        assert {p.published_date for p in store.items} == {
            published_by_store[store.store_id]
        }
        # The guide: census coordinates are blank — never fabricate town
        # centroids. Coordinates stay None until the location is geocoded.
        assert store.lat is None
        assert store.lon is None


def test_failed_branch_download_marks_chain_incomplete(monkeypatch):
    crawler = LepesCrawler()

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        if url.endswith("34141/"):
            return INDEX_HTML
        raise httpx.ConnectError("branch file gone")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 10)))
    assert crawler.blocked


def test_malformed_branch_file_marks_chain_incomplete(monkeypatch):
    crawler = LepesCrawler()

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        if url.endswith("34141/"):
            return INDEX_HTML
        return "not,the,published,schema\n1;2;3\n"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 10)))
    assert crawler.blocked


def test_index_without_goods_lists_marks_chain_incomplete(monkeypatch):
    crawler = LepesCrawler()
    monkeypatch.setattr(
        crawler,
        "fetch_text",
        lambda url, **kwargs: (
            ROBOTS_ALLOW
            if url.endswith("/robots.txt")
            else "<html><body><p>Naslovnica</p></body></html>"
        ),
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 10)))
    assert crawler.blocked


# --- robots.txt (guide: respect robots.txt; RFC 9309 posture) -------------


def robots_crawler(monkeypatch, robots_response):
    """A crawler whose robots.txt fetch returns/raises robots_response;
    every other URL fetches as "price,data"."""
    crawler = LepesCrawler()
    calls = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        if url.endswith("/robots.txt"):
            if isinstance(robots_response, Exception):
                raise robots_response
            return robots_response
        return "price,data"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    return crawler, calls


def test_robots_disallow_blocks_the_fetch(monkeypatch):
    crawler, calls = robots_crawler(monkeypatch, "User-agent: *\nDisallow: /")
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_polite("https://ljekarne-lepes.hr/web/cjenik/34141/")
    # The disallowed page itself was never fetched.
    assert calls == [ROBOTS_URL]


def test_robots_404_allows_everything(monkeypatch):
    request = httpx.Request("GET", ROBOTS_URL)
    crawler, _ = robots_crawler(
        monkeypatch,
        httpx.HTTPStatusError("404", request=request, response=httpx.Response(404)),
    )
    # RFC 9309: 4xx except 429 is treated as "no rules" — allow all.
    assert crawler.fetch_polite("https://ljekarne-lepes.hr/x.csv") == "price,data"


def test_robots_500_fails_closed(monkeypatch):
    request = httpx.Request("GET", ROBOTS_URL)
    crawler, _ = robots_crawler(
        monkeypatch,
        httpx.HTTPStatusError("500", request=request, response=httpx.Response(500)),
    )
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_polite("https://ljekarne-lepes.hr/x.csv")


def test_robots_403_fails_closed(monkeypatch):
    # The base reads a 403 as a ban (BLOCKED_STATUS): fail closed rather
    # than the locator's looser allow-all for a site that refuses robots.txt.
    crawler, _ = robots_crawler(monkeypatch, CrawlerBlocked("403"))
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_polite("https://ljekarne-lepes.hr/x.csv")


def test_robots_network_error_fails_closed(monkeypatch):
    crawler, _ = robots_crawler(monkeypatch, httpx.ConnectError("down"))
    with pytest.raises(CrawlerBlocked):
        crawler.fetch_polite("https://ljekarne-lepes.hr/x.csv")


def test_robots_is_fetched_once_per_host(monkeypatch):
    crawler, calls = robots_crawler(monkeypatch, ROBOTS_ALLOW)
    crawler.fetch_polite("https://ljekarne-lepes.hr/a.csv")
    crawler.fetch_polite("https://ljekarne-lepes.hr/b.csv")
    assert calls.count(ROBOTS_URL) == 1


# --- registration ----------------------------------------------------------


def test_registered_in_crawlers():
    assert CRAWLERS.get("lepes") is LepesCrawler


def test_display_name_and_category():
    assert CHAIN_DISPLAY_NAMES["lepes"] == "Ljekarne LEPEŠ"
    assert CHAIN_CATEGORIES["lepes"] == "pharmacy"


def test_daily_expected_entry_exists():
    # Every registered chain needs an EXPECTED entry (daily.py refuses to
    # run without one). The counts are lower bounds from the census sample
    # until the first full run establishes a baseline (#23, #643 pattern).
    stores, products, prices = EXPECTED["lepes"]
    assert stores >= 1
    assert products >= 2
    assert prices >= 2
