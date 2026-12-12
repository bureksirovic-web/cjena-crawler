"""Tests for the Ljekarna Dubrovnik adapter (issue #438).

The parser tests run offline against the REAL captured samples, which are
byte-exact copies of the 2026-12-11 census captures (the census directory
itself is never modified; the copies live under tests/fixtures/dubrovnik/):

- tests/fixtures/dubrovnik/sample-issue-body.csv — the issue #438 body
  sample: the census tool's provenance "#" lines stripped, the remaining
  bytes kept exactly as captured (CRLF line endings, the trailing row cut
  mid-name by the 2 KB range fetch included). Header + two complete rows +
  a cut row. sha256 232108259598b03f4391bc16f1594b74cfe7a0d55e4b83bfe12669c6455052bd.
- tests/fixtures/dubrovnik/census-verify-head.txt — the census verify.json
  head field for the same URL, byte-exact (CRLF kept): header + four
  complete rows. sha256 ee6b808949e1e34053270a22aba2f04848690c8a8356e992a34f9e564a890a60.

Fixture rows are never invented: every price, EAN, barcode and date
asserted below is copied from those captures. The synthetic rows in the
barcode-preference and price-guard cases below use one valid EAN-13
("9900000000523", verified against common.barcodes) and mark it as a
test value, never published data.

The live site was reachable from the rig on 2026-12-12 (DNS resolves):
the /cjenici/ index page and the current store files were live-probed,
and their real file names are used below. Tests still run offline — the
network paths are mocked at the fetch boundary; no test touches the
network.
"""

import csv
import datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path

import httpx
import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.dubrovnik import DubrovnikCrawler

# --- the real captures (byte-exact copies under tests/fixtures/dubrovnik/) --

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "dubrovnik"
SAMPLE = FIXTURES / "sample-issue-body.csv"
CENSUS_HEAD = FIXTURES / "census-verify-head.txt"

# The real published file names. The /cjenici/ index (live-probed
# 2026-12-12) publishes the 20261212_0600 files as the current ("Važeći
# cjenici") lists; the 20261211_0600 file for store 002 is the census/
# issue sample URL. The 000000012_* file is a real archive file under the
# chain's former OIB (same store token 012, same store name token).
BASE = "https://ljekarna-dubrovnik.hr"
DIR = "/ftp/"
URL_002 = f"{BASE}{DIR}76696926779_ZVONIK_PLACA-4-20000-DUBROVNIK_002_ROBA_001_20261212_0600.CSV"
URL_004 = f"{BASE}{DIR}76696926779_MALA-BRACA_PLACA-30-20000-DUBROVNIK_004_ROBA_001_20261212_0600.CSV"
URL_007 = f"{BASE}{DIR}76696926779_GRUZ_OBALA-PAPE-IVANA-PAVLA-II-9-20000-DUBROVNIK_007_ROBA_001_20261212_0600.CSV"
URL_009 = f"{BASE}{DIR}76696926779_TRPANJ_PUT-DUBOKOG-DOCA-1-20240-TRPANJ_009_ROBA_001_20261212_0600.CSV"
URL_010 = f"{BASE}{DIR}76696926779_LAPAD_MATA-VODOPICA-30-20000-DUBROVNIK_010_ROBA_001_20261212_0600.CSV"
URL_011 = f"{BASE}{DIR}76696926779_MLJET_ZABREZJE-47-20225-MLJET_011_ROBA_001_20261212_0600.CSV"
URL_012 = f"{BASE}{DIR}76696926779_CILIPI_BEROJE-75-A-20213-CILIPI_012_ROBA_001_20261212_0600.CSV"
# The census/issue sample URL (store 002, published 2026-12-11).
URL_002_PREV = f"{BASE}{DIR}76696926779_ZVONIK_PLACA-4-20000-DUBROVNIK_002_ROBA_001_20261211_0600.CSV"
# Real archive files: two publications on 2026-11-25 (the time tie-break)
# and the former-OIB file for store 012.
URL_007_OLD_AM = f"{BASE}{DIR}76696926779_GRUZ_OBALA-PAPE-IVANA-PAVLA-II-9-20000-DUBROVNIK_007_ROBA_001_20261125_0742.CSV"
URL_007_OLD_PM = f"{BASE}{DIR}76696926779_GRUZ_OBALA-PAPE-IVANA-PAVLA-II-9-20000-DUBROVNIK_007_ROBA_001_20261125_1502.CSV"
URL_012_OLD_OIB = f"{BASE}{DIR}000000012_CILIPI_BEROJE-75-A-20213-CILIPI_012_ROBA_001_20261125_1502.CSV"

ROBOTS_URL = f"{BASE}/robots.txt"
INDEX_URL = f"{BASE}/cjenici/"

# The exact header the chain publishes (census capture, byte-exact).
HEADER = (
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;bazna_cijena"
)

# A valid EAN-13 reused from the Ljekarne Križevci tests (verified there
# and here against common.barcodes). Test value only, never published data.
VALID_EAN = "9900000000523"
# An invalid barcode (verified not a valid GTIN): "328779402903" is 12
# digits with a bad check digit, "12" is far too short.
INVALID_EAN_12 = "328779402903"
INVALID_EAN_SHORT = "12"

# robots.txt content that allows everything (no Disallow line).
ROBOTS_ALLOW = "User-agent: *\n"


@pytest.fixture(scope="module")
def crawler():
    """A crawler for the pure parser tests; no network involved."""
    return DubrovnikCrawler()


def raw_rows(text: str):
    return list(csv.DictReader(StringIO(text), delimiter=";"))


def test_chain_and_urls():
    # The chain key decision (issue #438): ONE chain key "dubrovnik" for
    # the whole ljekarna-dubrovnik.hr host. Census evidence:
    # price_list_sources.csv records one host row ("ljekarna-dubrovnik.hr",
    # owner "Ljekarna Dubrovnik", 7 pharmacies, csv) and every one of the
    # 7 census rows points at the same host. The site self-titles
    # "Ljekarna Dubrovnik" (live <title>, 2026-12-12).
    assert DubrovnikCrawler.CHAIN == "dubrovnik"
    assert DubrovnikCrawler.BASE_URL == BASE
    # Files are discovered through the published index page, never through
    # the hardcoded dated sample (the lepes/talan rule).
    assert DubrovnikCrawler.INDEX_URL == INDEX_URL


def test_politeness_and_invalid_gtin_handling():
    # The ticket asks for >= 1 s/request; the lane brief asks for 2.0.
    assert DubrovnikCrawler.REQUEST_DELAY >= 1.0
    # Rows without a valid GTIN synthesize through the #416 mechanism
    # (dubrovnik:<sifra>), never export an invalid GTIN.
    assert DubrovnikCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True


# --- the issue body sample (authoritative fixture) -------------------------


def test_issue_body_sample_rows_parse_with_published_values(crawler):
    """The issue #438 body sample: header + two complete rows + a row cut
    mid-name. The two complete rows parse to products with the published
    values; the cut row carries no price and is rejected (base contract).
    Every asserted value is copied from the capture, never invented."""
    text = SAMPLE.read_text(encoding="utf-8")
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 2

    # Row 1, exactly as published: A CERUMEN AMP 10 X 2ml;C002140;;;;8.86;;;
    # 3518646060724;3518646060724;8.86
    p0 = products[0]
    assert p0.product == "A CERUMEN AMP 10 X 2ml"
    assert p0.product_id == "C002140"
    assert p0.price == Decimal("8.86")
    # Both barcode columns carry the same valid EAN-13 (copied from the
    # capture); the preference keeps it.
    assert p0.barcode == "3518646060724"
    assert p0.anchor_price == Decimal("8.86")
    # No unit price published: the base contract's fallback applies
    # (unit_price falls back to the retail price — the Čakovec/LEPEŠ
    # convention), not an invented per-unit number.
    assert p0.unit_price == p0.price
    assert p0.quantity == ""
    assert p0.unit == ""

    # Row 2, exactly as published: A CERUMEN SPR 40ml;C002149;;;;12.05;;;
    # 3518646060717;3518646060717;12.05
    p1 = products[1]
    assert p1.product == "A CERUMEN SPR 40ml"
    assert p1.product_id == "C002149"
    assert p1.price == Decimal("12.05")
    assert p1.barcode == "3518646060717"
    assert p1.anchor_price == Decimal("12.05")

    for p in products:
        # No availability column is published, and the header states no
        # anchor reference date: absence must not be read as "unavailable",
        # and no date is invented.
        assert p.available is None
        assert p.anchor_price_date is None


def test_census_verify_head_parses_every_priced_row(crawler):
    """The census verify.json head capture (byte-exact, CRLF kept) carries
    the header and four complete rows. The last two rows publish no
    barcode and no anchor price: the barcode is synthesized from the chain
    code and the anchor stays None — the capture's emptiness is kept,
    never filled in."""
    text = CENSUS_HEAD.read_text(encoding="utf-8")
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 4
    assert [p.product_id for p in products] == [
        "C002140",
        "C002149",
        "C018194",
        "C018195",
    ]
    # ABATIXENT FILM TBL. 60 X 2,5mg;C018194;;;;30.86;;;;; — no barcode
    # published anywhere on the row: the chain code is synthesized.
    assert products[2].product == "ABATIXENT FILM TBL. 60 X 2,5mg"
    assert products[2].price == Decimal("30.86")
    assert products[2].barcode == "dubrovnik:C018194"
    # bazna_cijena empty on this row: the anchor stays None, not guessed.
    assert products[2].anchor_price is None
    assert products[3].product == "ABATIXENT FILM TBL. 60 X 5mg"
    assert products[3].price == Decimal("30.86")
    assert products[3].barcode == "dubrovnik:C018195"
    assert products[3].anchor_price is None


# --- barcode preference (value-based, the Istarske/Zadar/LEPEŠ pattern) ----


def test_valid_ean_barkod_preferred_over_barkod(crawler):
    # The ean_barkod column wins when it carries a valid GTIN. The barkod
    # value here is the invalid 12-digit shape.
    text = HEADER + "\n" + f"X;C000001;;;;9.99;;;{INVALID_EAN_12};{VALID_EAN};9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == VALID_EAN


def test_valid_barkod_used_when_ean_barkod_empty(crawler):
    text = HEADER + "\n" + f"X;C000001;;;;9.99;;;{VALID_EAN};;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == VALID_EAN


def test_invalid_ean_barkod_falls_back_to_valid_barkod(crawler):
    # The goal is a valid GTIN for the importer, not column presence:
    # an invalid ean_barkod falls through to barkod (the LEPEŠ rule).
    text = HEADER + "\n" + f"X;C000001;;;;9.99;;,{INVALID_EAN_SHORT};{VALID_EAN};9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == VALID_EAN


def test_no_valid_barcode_synthesizes_chain_code(crawler):
    text = HEADER + "\n" + "X;C000001;;;;9.99;;;ABC;12;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == "dubrovnik:C000001"


def test_invalid_gtin_replaced_by_chain_code_in_fix(crawler):
    """Pins USE_CHAIN_ID_FOR_INVALID_GTIN (#416): a barcode that is not a
    valid GTIN is replaced by the chain product ID, never exported as-is.
    In the normal parse flow parse_csv_row already clears invalid barcodes
    before fix_product_data sees them, so the flag's own contribution is
    pinned here by calling fix_product_data directly with an invalid-GTIN
    barcode (a 13-digit internal code shape). With the flag off the invalid
    code would be exported as-is."""
    data = {
        "barcode": "1234567890123",  # 13 digits, invalid check digit
        "product_id": "C000001",
        "price": Decimal("9.99"),
        "unit_price": None,
    }
    fixed = crawler.fix_product_data(data)
    assert fixed["barcode"] == "dubrovnik:C000001"


# --- price guards (keep_row) ------------------------------------------------


def test_keep_row_rejects_zero_and_unparsable_prices(crawler):
    text = (
        HEADER
        + "\n"
        + "X;C000001;;;;0.00;;;;;9.99\n"  # zero: not for sale
        + "Y;C000002;;;;abc;;;;9.99\n"  # malformed
        + "Z;C000003;;;;9.99;;;;9.99\n"  # valid
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert [p.product_id for p in products] == ["C000003"]


def test_keep_row_guard_directly_pins_the_price_gate(crawler):
    """The price guard is pinned at the guard itself: keep_row must return
    False for a zero and for a malformed price, and True for a valid one.
    (The base fix_product_data would also drop zero-price rows via its
    all-missing fallback, so a parse-level test alone cannot distinguish a
    working guard from a disabled one; this direct test can.)"""
    rows = raw_rows(
        HEADER
        + "\n"
        + "X;C000001;;;;0.00;;;;;9.99\n"
        + "Y;C000002;;;;abc;;;;9.99\n"
        + "Z;C000003;;;;9.99;;;;9.99\n"
    )
    assert crawler.keep_row(rows[0]) is False
    assert crawler.keep_row(rows[1]) is False
    assert crawler.keep_row(rows[2]) is True


def test_keep_row_case_insensitive_price_lookup(crawler):
    # The row keys arrive in the chain's original casing; a header in
    # different casing must not silently drop every row (the Talan
    # pattern). Synthetic row, test value only.
    row = {"NAZIV": "X", "SIFRA": "C000001", "MALOPRODAJNA_CIJENA": "9.99"}
    assert crawler.keep_row(row) is True


def test_keep_row_rejects_missing_price_column_value(crawler, caplog):
    # A row whose price cell is empty (the captured cut-row shape) is
    # rejected with a warning, never emitted priceless.
    text = HEADER + "\n" + "ABATIX"
    products = crawler.parse_csv(text, delimiter=";")
    assert products == []
    assert "ABATIX" in caplog.text


def test_unit_price_column_is_read_not_fallen_back(crawler):
    # Pins the unit-price mapping: cijena_za_jedinicu_mjere feeds
    # unit_price when published; a mutation that repoints unit_price at
    # another column (or drops the mapping) fails this.
    # Synthetic test row: price 9.99, unit price 0.55 published, both
    # barcode columns empty, anchor 9.99.
    text = HEADER + "\n" + "X;C000001;;;;9.99;;0.55;;;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].unit_price == Decimal("0.55")
    assert products[0].price == Decimal("9.99")


def test_empty_optional_fields_are_handled_without_inventing(crawler):
    # A row with every optional field empty (the shape the captured rows
    # have): parses with empty strings and None values — no invented
    # brand, quantity, unit, anchor or flag.
    text = HEADER + "\n" + "X;C000001;;;;9.99;;;;;\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    p = products[0]
    assert p.brand == ""
    assert p.quantity == ""
    assert p.unit == ""
    assert p.anchor_price is None
    assert p.anchor_price_date is None
    assert p.available is None
    assert p.barcode == "dubrovnik:C000001"


def test_extra_fields_beyond_header_are_dropped(crawler):
    # A row with more fields than the header puts the extras under csv's
    # None key (restkey); they are dropped, not lost with the row.
    text = HEADER + "\n" + "X;C000001;;;;9.99;;;;;9.99;EXTRA\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    assert products[0].product_id == "C000001"


def test_missing_required_column_abandons_file(crawler):
    # A file missing the price column is a breaking format change: it is
    # abandoned (ValueError), never parsed as one column.
    bad_header = "naziv;sifra;marka;bazna_cijena\n"
    with pytest.raises(ValueError, match="column"):
        crawler.parse_csv(bad_header + "X;C000001;;9.99\n", delimiter=";")


# --- file-name pattern (discovery guards) ----------------------------------


def test_published_file_names_parse():
    crawler = DubrovnikCrawler()
    # The seven current files: store id is the 3-digit store token, the
    # publication date and time come from the name (never guessed).
    for url, store_id in [
        (URL_002, "002"),
        (URL_004, "004"),
        (URL_007, "007"),
        (URL_009, "009"),
        (URL_010, "010"),
        (URL_011, "011"),
        (URL_012, "012"),
    ]:
        parsed = crawler._parse_price_file_name(url)
        assert parsed is not None, url
        published, published_time, found_id = parsed
        assert found_id == store_id
        assert published == datetime.date(2026, 12, 12)
        assert published_time == "0600"
    # The census/issue sample file (store 002, 2026-12-11).
    parsed = crawler._parse_price_file_name(URL_002_PREV)
    assert parsed is not None
    assert parsed[0] == datetime.date(2026, 12, 11)
    # The former-OIB archive file: the OIB is any digit string (the chain
    # changed OIB around 2026-11-26); the store token is what identifies
    # the store.
    parsed = crawler._parse_price_file_name(URL_012_OLD_OIB)
    assert parsed is not None
    assert parsed[2] == "012"
    assert parsed[0] == datetime.date(2026, 11, 25)


def test_file_pattern_rejects_services_and_foreign_shapes():
    crawler = DubrovnikCrawler()
    # A services (USLUGE) file is not a goods price list. The index
    # publishes both types ("ROBA" and "USLUGA", the live names probed
    # 2026-12-12); only ROBA files are price lists.
    assert crawler._parse_price_file_name(URL_002.replace("ROBA", "USLUGA")) is None
    # A foreign directory is not the chain's published directory.
    assert (
        crawler._parse_price_file_name(
            f"{BASE}/wp-content/uploads/other/76696926779_X_002_ROBA_001_20261212_0600.CSV"
        )
        is None
    )
    # An impossible date (month 13) is not a publication date.
    assert (
        crawler._parse_price_file_name(
            f"{BASE}{DIR}76696926779_X_002_ROBA_001_20261340_0600.CSV"
        )
        is None
    )
    # A non-CSV extension is not a price list.
    assert (
        crawler._parse_price_file_name(
            f"{BASE}{DIR}76696926779_X_002_ROBA_001_20261212_0600.PDF"
        )
        is None
    )


# --- index discovery (host, traversal, date) --------------------------------


def make_index_html(*hrefs: str) -> str:
    items = "".join(f'<li><a href="{h}">x</a></li>' for h in hrefs)
    return f"<!DOCTYPE html><html><body><ul>{items}</ul></body></html>"


def test_get_index_page_selects_latest_file_per_store():
    crawler = DubrovnikCrawler()
    html = make_index_html(
        URL_002,
        URL_004,
        URL_007,
        URL_009,
        URL_010,
        URL_011,
        URL_012,
        URL_002_PREV,
    )
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 12))
    # One entry per store: the newest file published on or before the
    # wanted date wins per store (the 20261212 files), ordered by store id.
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (URL_002, "002", datetime.date(2026, 12, 12)),
        (URL_004, "004", datetime.date(2026, 12, 12)),
        (URL_007, "007", datetime.date(2026, 12, 12)),
        (URL_009, "009", datetime.date(2026, 12, 12)),
        (URL_010, "010", datetime.date(2026, 12, 12)),
        (URL_011, "011", datetime.date(2026, 12, 12)),
        (URL_012, "012", datetime.date(2026, 12, 12)),
    ]


def test_get_index_page_time_breaks_same_day_tie():
    crawler = DubrovnikCrawler()
    # Real archive shape: store 007 published twice on 2026-11-25 (07:42
    # and 15:02). The later time wins.
    html = make_index_html(URL_007_OLD_AM, URL_007_OLD_PM)
    entries = crawler.get_index_page(html, datetime.date(2026, 11, 25))
    assert entries == [(URL_007_OLD_PM, "007", datetime.date(2026, 11, 25))]


def test_get_index_page_date_filter_falls_back_to_older_file():
    crawler = DubrovnikCrawler()
    html = make_index_html(URL_002, URL_002_PREV, URL_012_OLD_OIB)
    # The wanted date predates the 20261212 and 20261211 files: for store
    # 002 nothing is published on or before 2026-11-26 among these three,
    # so store 002 is absent; store 012 keeps its 2026-11-25 file.
    entries = crawler.get_index_page(html, datetime.date(2026, 11, 26))
    assert entries == [(URL_012_OLD_OIB, "012", datetime.date(2026, 11, 25))]


def test_get_index_page_former_oib_file_loses_to_current_oib_same_store():
    crawler = DubrovnikCrawler()
    # Store 012 exists under both the former OIB (000000012) and the
    # current one (76696926779) in the archive. Stores are keyed by store
    # token: one entry for 012, the newest file wins regardless of OIB.
    html = make_index_html(URL_012_OLD_OIB, URL_012)
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 12))
    assert entries == [(URL_012, "012", datetime.date(2026, 12, 12))]


def test_get_index_page_skips_files_published_after_the_date():
    crawler = DubrovnikCrawler()
    # Synthetic future-dated file (test value, shape from the live names).
    future = f"{BASE}{DIR}76696926779_X_099_ROBA_001_20261220_0800.CSV"
    html = make_index_html(URL_002, future)
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 12))
    # The future-dated file is skipped; only the 20261212 file remains.
    assert entries == [(URL_002, "002", datetime.date(2026, 12, 12))]


def test_get_index_page_rejects_foreign_hosts_and_traversal():
    crawler = DubrovnikCrawler()
    html = make_index_html(
        # Plain HTTP on the chain host: rejected (https only).
        URL_002.replace("https://", "http://"),
        # A foreign host: rejected.
        f"https://evil.example.org{DIR}76696926779_X_002_ROBA_001_20261212_0600.CSV",
        # A subdomain of the chain host: rejected (not verified in real data).
        f"https://cdn.ljekarna-dubrovnik.hr{DIR}76696926779_X_002_ROBA_001_20261212_0600.CSV",
        # A traversal path (raw href carries ".."): rejected even though
        # urljoin would fold it to a valid-looking URL.
        f"{DIR[:-1]}/../../wp-config.php",
        # A traversal that folds back INTO the published directory to a
        # valid file name (urljoin result passes every other check): still
        # rejected, because the raw href carries ".." (the VZZ
        # defense-in-depth rule — a compromised link is not trusted even
        # when it folds to something valid).
        f"{DIR}x/../76696926779_ZVONIK_PLACA-4-20000-DUBROVNIK_002_ROBA_001_20261212_0600.CSV",
        # Userinfo on the chain host: rejected (would connect to an
        # unexpected service even on the right host).
        f"https://user:pass@ljekarna-dubrovnik.hr{DIR}76696926779_X_002_ROBA_001_20261212_0600.CSV",
        # A non-default port: rejected.
        f"https://ljekarna-dubrovnik.hr:8443{DIR}76696926779_X_002_ROBA_001_20261212_0600.CSV",
        # A non-price-list document: rejected.
        f"{BASE}/napomena.pdf",
        # The one valid link.
        URL_002,
    )
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 12))
    assert entries == [(URL_002, "002", datetime.date(2026, 12, 12))]


def test_get_index_page_raises_when_no_price_lists():
    crawler = DubrovnikCrawler()
    html = make_index_html(f"{BASE}/napomena.pdf")
    with pytest.raises(ValueError, match="no price-list"):
        crawler.get_index_page(html, datetime.date(2026, 12, 12))


def test_raw_traversal_href_rejected_before_folding():
    """The raw-href traversal check is pinned on its own: this href folds
    (via urljoin) INTO the published directory to a valid file URL, and it
    is the only link on the page. With the raw check disabled the folded
    URL would be accepted and the page would look valid; with the check,
    the page carries no price lists (ValueError). The raw ".." is rejected
    before urljoin can fold it away (the VZZ defense-in-depth rule)."""
    crawler = DubrovnikCrawler()
    html = make_index_html(
        f"{DIR}x/../76696926779_MALA-BRACA_PLACA-30-20000-DUBROVNIK_004_ROBA_001_20261212_0600.CSV"
    )
    with pytest.raises(ValueError, match="no price-list"):
        crawler.get_index_page(html, datetime.date(2026, 12, 12))


# --- robots.txt (fail-closed, RFC 9309) -------------------------------------


def resp(status: int, text: str = "") -> httpx.Response:
    """A mocked response carrying a request, so raise_for_status works."""
    return httpx.Response(
        status,
        text=text,
        request=httpx.Request("GET", "https://ljekarna-dubrovnik.hr/"),
    )


def test_robots_disallow_blocks_the_chain(monkeypatch):
    """robots.txt is fetched once per host before the first request; a
    Disallow rule for the URL stops the chain (CrawlerBlocked)."""
    crawler = DubrovnikCrawler()
    crawler.REQUEST_DELAY = 0.0
    robots = resp(200, "User-agent: *\nDisallow: /cjenici/\n")
    monkeypatch.setattr(crawler.client, "get", lambda url, **kw: robots)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_polite(INDEX_URL)
    assert crawler.blocked


def test_robots_missing_allows_the_fetch(monkeypatch):
    """A 404 robots.txt means no rules: the fetch proceeds (RFC 9309,
    logged). The live site answers 404 on robots.txt (probed 2026-12-12)."""
    crawler = DubrovnikCrawler()
    crawler.REQUEST_DELAY = 0.0
    responses = {
        ROBOTS_URL: resp(404),
        INDEX_URL: resp(200, "<html></html>"),
    }
    monkeypatch.setattr(crawler.client, "get", lambda url, **kw: responses[url])

    assert crawler.fetch_polite(INDEX_URL) == "<html></html>"


def test_robots_allow_allows_the_fetch(monkeypatch):
    crawler = DubrovnikCrawler()
    crawler.REQUEST_DELAY = 0.0
    robots = resp(200, "User-agent: *\nAllow: /\n")
    index = resp(200, "<html>ok</html>")
    monkeypatch.setattr(
        crawler.client,
        "get",
        lambda url, **kw: robots if url.endswith("/robots.txt") else index,
    )

    assert crawler.fetch_polite(INDEX_URL) == "<html>ok</html>"


def test_robots_5xx_fails_closed(monkeypatch):
    """A 5xx (or 429) on robots.txt fails closed: everything is disallowed,
    so the fetch raises CrawlerBlocked rather than silently allow-all
    scraping during a transient outage."""
    crawler = DubrovnikCrawler()
    crawler.REQUEST_DELAY = 0.0
    err = httpx.HTTPStatusError(
        "Service Unavailable",
        request=httpx.Request("GET", ROBOTS_URL),
        response=resp(503),
    )

    def boom(url, send, attempts=None):
        raise err

    monkeypatch.setattr(crawler, "_with_retry", boom)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_polite(INDEX_URL)
    assert crawler.blocked


def test_robots_403_blocks_the_chain(monkeypatch):
    """A 403 on robots.txt is an upstream refusal (the base block rule,
    BLOCKED_STATUS), not a "no rules" 4xx: it fails closed with
    CrawlerBlocked and the index request is never made."""
    crawler = DubrovnikCrawler()
    crawler.REQUEST_DELAY = 0.0
    fetched: list[str] = []

    def fake_get(url, **kw):
        fetched.append(url)
        if url.endswith("/robots.txt"):
            return resp(403)
        return resp(200, "<html>ok</html>")

    monkeypatch.setattr(crawler.client, "get", fake_get)

    err = httpx.HTTPStatusError(
        "Forbidden", request=httpx.Request("GET", ROBOTS_URL), response=resp(403)
    )
    real_with_retry = crawler._with_retry

    def robots_403(url, send, attempts=None):
        if url.endswith("/robots.txt"):
            raise err
        return real_with_retry(url, send, attempts)

    monkeypatch.setattr(crawler, "_with_retry", robots_403)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_polite(INDEX_URL)
    assert crawler.blocked
    # The index was never fetched: the 403 failed closed before it.
    assert INDEX_URL not in fetched


def test_robots_network_error_fails_closed(monkeypatch):
    """A network failure on robots.txt fails closed (disallow all), the
    same posture as a 5xx."""
    crawler = DubrovnikCrawler()
    crawler.REQUEST_DELAY = 0.0

    def boom(url, send, attempts=None):
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(crawler, "_with_retry", boom)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_polite(INDEX_URL)
    assert crawler.blocked


def test_robots_base_crawler_blocked_fails_closed(monkeypatch):
    """The base converts a 403 robots.txt into CrawlerBlocked (its
    BLOCKED_STATUS rule, with the blocked flag set); the adapter re-raises
    it (fail closed) and the index is never fetched. If that re-raise were
    a fail-open ("no rules"), the index fetch would proceed."""
    crawler = DubrovnikCrawler()
    crawler.REQUEST_DELAY = 0.0
    fetched: list[str] = []

    def fake_fetch(url, **kwargs):
        fetched.append(url)
        if url.endswith("/robots.txt"):
            # The base's real shape: blocked flag set, CrawlerBlocked.
            crawler.blocked = True
            raise CrawlerBlocked("dubrovnik: blocked with HTTP 403")
        return "<html>ok</html>"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    with pytest.raises(CrawlerBlocked):
        crawler.fetch_polite(INDEX_URL)
    assert crawler.blocked
    # The index was never fetched: the robots block failed closed before it.
    assert INDEX_URL not in fetched


# --- iter_stores (fail-closed crawl, provenance) ----------------------------


def test_iter_stores_yields_stores_with_provenance(monkeypatch):
    """The index is fetched once; each store file is downloaded and parsed;
    every product carries the file's publication date and URL (per-price
    provenance, #581). The store name is the documented fallback (the
    census/store identity map is not 1:1 verifiable); coordinates stay
    None (#93)."""
    crawler = DubrovnikCrawler()
    crawler.REQUEST_DELAY = 0.0
    html = make_index_html(URL_002, URL_004, URL_007)
    sample = SAMPLE.read_text(encoding="utf-8")

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        if url == INDEX_URL:
            return html
        return sample

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))

    assert len(stores) == 3
    assert [s.store_id for s in stores] == ["002", "004", "007"]
    for s in stores:
        assert s.chain == "dubrovnik"
        assert s.store_type == "pharmacy"
        assert s.name == f"Ljekarna Dubrovnik {s.store_id}"
        # No coordinates are invented (#93): the price files carry none.
        assert s.lat is None
        assert s.lon is None
        assert len(s.items) == 2
        for item in s.items:
            assert item.published_date == datetime.date(2026, 12, 12)
            assert item.source_url in (URL_002, URL_004, URL_007)
            assert item.source_file == item.source_url.rsplit("/", 1)[-1]


def test_iter_stores_keeps_stores_yielded_before_a_failed_branch(monkeypatch):
    """A branch download failure is not a silent gap: it raises
    CrawlerBlocked (chain incomplete) after the successful stores have
    been yielded, and sets the blocked flag (the Čakovec pattern)."""
    crawler = DubrovnikCrawler()
    crawler.REQUEST_DELAY = 0.0
    html = make_index_html(URL_002, URL_004, URL_007)
    sample = SAMPLE.read_text(encoding="utf-8")

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        if url == INDEX_URL:
            return html
        if url == URL_004:
            raise httpx.ConnectError("boom")
        return sample

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    stores = []
    with pytest.raises(CrawlerBlocked, match="chain incomplete"):
        for store in crawler.iter_stores(datetime.date(2026, 12, 12)):
            stores.append(store)

    # Store 002 was yielded before the failure; 007 was never fetched.
    assert len(stores) == 1
    assert stores[0].store_id == "002"
    assert crawler.blocked


def test_iter_stores_empty_file_marks_chain_incomplete(monkeypatch):
    """A store file that parses to zero products is not a silent gap
    either: the chain is marked incomplete (the Vuković pattern)."""
    crawler = DubrovnikCrawler()
    crawler.REQUEST_DELAY = 0.0
    html = make_index_html(URL_002)

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        if url == INDEX_URL:
            return html
        return HEADER + "\n"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    with pytest.raises(CrawlerBlocked, match="chain incomplete"):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked


def test_iter_stores_index_failure_blocks(monkeypatch):
    """An index with no recognized price lists marks the chain incomplete
    (a format break, not an empty crawl)."""
    crawler = DubrovnikCrawler()
    crawler.REQUEST_DELAY = 0.0

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        return "<html><body><p>nothing here</p></body></html>"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    with pytest.raises(CrawlerBlocked, match="chain incomplete"):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked


# --- registration (additive, in the four shared files) ----------------------


def test_dubrovnik_registered_everywhere():
    """The chain is registered in every registry the completeness tests
    check: CRAWLERS, daily EXPECTED, display names, categories."""
    from crawler.cli.daily import EXPECTED
    from crawler.crawl import CRAWLERS
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert CRAWLERS["dubrovnik"] is DubrovnikCrawler
    assert "dubrovnik" in EXPECTED
    stores, products, prices = EXPECTED["dubrovnik"]
    assert stores >= 1
    assert products >= 0
    assert prices >= 0
    assert CHAIN_DISPLAY_NAMES["dubrovnik"] == "Ljekarna Dubrovnik"
    assert CHAIN_CATEGORIES["dubrovnik"] == "pharmacy"
