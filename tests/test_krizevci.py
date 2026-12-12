"""Tests for the Ljekarna Križevci / Ljekarne ŠAMUGA adapter (issue #439).

The parser tests run offline against the REAL captured samples, which are
byte-exact copies of the 2026-12-11 census captures (immutable copies
under evidence/krizevci/, the census directory itself is never modified):

- evidence/krizevci/sample-issue-body.csv — the issue #439 body sample:
  the census tool's provenance "#" lines stripped, the remaining bytes
  kept exactly as captured (CRLF line endings, the trailing row cut
  mid-name by the 2 KB range fetch included). Header + two complete rows.
- evidence/krizevci/census-verify-head.txt — the census verify.json head
  field for the same URL, byte-exact (CRLF kept): header + three complete
  rows + a fourth cut mid-row.

Fixture rows are never invented: every price, EAN, barcode and date
asserted below is copied from those captures. The synthetic rows in the
barcode-preference and price-guard cases below use one valid EAN-13
("9900000000523", verified against common.barcodes) and mark it as a
test value, never published data.

The live site was reachable from the rig on 2026-12-12 (DNS resolves):
the /objava-cjenika/ index page and all three current store files were
live-probed, and their real file names are used below. Tests still run
offline — the network paths are mocked at the fetch boundary; no test
touches the network.
"""

import csv
import datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path

import httpx
import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.krizevci import KrizevciCrawler

# --- the real captures (immutable copies under evidence/krizevci/) ---------

SAMPLE = (
    Path(__file__).resolve().parents[1]
    / "evidence"
    / "krizevci"
    / "sample-issue-body.csv"
)
CENSUS_HEAD = (
    Path(__file__).resolve().parents[1]
    / "evidence"
    / "krizevci"
    / "census-verify-head.txt"
)

# The real published file names. The 001 URL is the issue/census sample
# URL; the 002/003 URLs and the older 20261126/20261117 files were
# live-probed on the /objava-cjenika/ index 2026-12-12 (the census lane
# records confirmed=true for 001 and 003).
BASE = "https://www.ljekarna-krizevci.hr"
DIR = "/wp-content/uploads/kt_bazna_cijena/"
URL_001 = (
    f"{BASE}{DIR}50560357007_LJEKARNA-PETRA-ZRINSKOG_001_ROBA_001_20261209_2141.CSV"
)
URL_002 = (
    f"{BASE}{DIR}50560357007_LJEKARNA-IVANA-ZAKMARDIJA_002_ROBA_001_20261209_2141.CSV"
)
URL_003 = (
    f"{BASE}{DIR}50560357007_LJEKARNA-SV-IVAN-ZABNO_003_ROBA_001_20261209_2141.CSV"
)
URL_001_OLD = (
    f"{BASE}{DIR}50560357007_LJEKARNA-PETRA-ZRINSKOG_001_ROBA_001_20261126_0840.CSV"
)
URL_002_OLD = (
    f"{BASE}{DIR}50560357007_LJEKARNA-IVANA-ZAKMARDIJA_002_ROBA_001_20261126_0840.CSV"
)
URL_003_OLD = (
    f"{BASE}{DIR}50560357007_LJEKARNA-SV-IVAN-ZABNO_003_ROBA_001_20261126_0840.CSV"
)
URL_001_ARCHIVE = f"{BASE}{DIR}50560357007_LJEKARNA-PETRA-ZRINSKOG1_KRIZEVCI_001_ROBA_001_20261117_0901.csv"
URL_002_ARCHIVE = (
    f"{BASE}{DIR}50560357007_LJEKARNA-IVANA-ZAKMARDIJA_DIJANKOVECKOG2_KRIZEVCI_"
    "002_ROBA_001_20261117_0901.csv"
)
URL_003_ARCHIVE = (
    f"{BASE}{DIR}50560357007_LJEKARNA_TRG_KARLA_LUKASA3_SVETI_IVAN_ZABNO_003_"
    "ROBA_001_20261117_0901.csv"
)

ROBOTS_URL = f"{BASE}/robots.txt"
INDEX_URL = f"{BASE}/objava-cjenika/"

# The exact header the chain publishes (census capture, byte-exact).
HEADER = (
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;bazna_cijena"
)

# A valid EAN-13 reused from the Ljekarne Talan tests (verified there and
# here against common.barcodes). Test value only, never published data.
VALID_EAN = "9900000000523"
# An invalid barcode (verified not a valid GTIN): "328779402903" is 12
# digits with a bad check digit (real shape from the live 001 file), "12"
# is far too short.
INVALID_EAN_12 = "328779402903"
INVALID_EAN_SHORT = "12"

# robots.txt content that allows everything (no Disallow line).
ROBOTS_ALLOW = "User-agent: *\n"


@pytest.fixture(scope="module")
def crawler():
    """A crawler for the pure parser tests; no network involved."""
    return KrizevciCrawler()


def raw_rows(text: str):
    return list(csv.DictReader(StringIO(text), delimiter=";"))


def test_chain_and_urls():
    # The chain key decision (issue #439): ONE chain key "krizevci" for the
    # whole ljekarna-krizevci.hr host. Census evidence: price_list_sources.
    # csv records one host ("ljekarna-krizevci.hr", 7 pharmacies, owners
    # "Ljekarna  Križevci | Ljekarna Križevci | Ljekarne ŠAMUGA"); every
    # one of the 7 census rows points at the same host, and all current
    # store files carry the SAME OIB 50560357007 in their file names. The
    # site self-titles "Ljekarna Križevci" (live <title>, 2026-12-12).
    assert KrizevciCrawler.CHAIN == "krizevci"
    assert KrizevciCrawler.BASE_URL == BASE
    # Files are discovered through the published index page, never through
    # the hardcoded dated sample (the lepes/talan rule).
    assert KrizevciCrawler.INDEX_URL == INDEX_URL


def test_politeness_and_invalid_gtin_handling():
    # The ticket asks for >= 1 s/request; the base throttles per host.
    assert KrizevciCrawler.REQUEST_DELAY >= 1.0
    # Rows without a valid GTIN synthesize through the #416 mechanism
    # (krizevci:<sifra>), never export an invalid GTIN.
    assert KrizevciCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True


# --- the issue body sample (authoritative fixture) -------------------------


def test_issue_body_sample_rows_parse_with_published_values(crawler):
    """The issue #439 body sample: header + two complete rows + a row cut
    mid-name. The two complete rows parse to products with the published
    values; the cut row carries no price and is rejected (base contract).
    Every asserted value is copied from the capture, never invented."""
    text = SAMPLE.read_text(encoding="utf-8")
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 2

    # Row 1, exactly as published: ABENA AKTIV GEL 250 ML;C004640;;250;ML;
    # 5.20;;0.02;5703538933097;5703538933097;5.20
    p0 = products[0]
    assert p0.product == "ABENA AKTIV GEL 250 ML"
    assert p0.product_id == "C004640"
    assert p0.price == Decimal("5.20")
    # The unit-price column is published on this row (0.02) and is read
    # from cijena_za_jedinicu_mjere — not fallen back to the price.
    assert p0.unit_price == Decimal("0.02")
    # Both barcode columns carry the same valid EAN-13; the preference
    # keeps it.
    assert p0.barcode == "5703538933097"
    assert p0.anchor_price == Decimal("5.20")
    assert p0.quantity == "250"
    assert p0.unit == "ML"

    # Row 2, exactly as published: every trailing field empty except the
    # price and the anchor price. Empty fields are handled honestly: no
    # value is invented for them.
    p1 = products[1]
    assert p1.product == "ABENA FILM FLAST. S OKVIROM 10X12  A100"
    assert p1.product_id == "C014044"
    assert p1.price == Decimal("0.48")
    assert p1.anchor_price == Decimal("0.48")
    assert p1.barcode == "krizevci:C014044"
    # No unit price published: the base contract's fallback applies
    # (unit_price falls back to the retail price — the Čakovec/LEPEŠ
    # convention), not an invented per-unit number.
    assert p1.unit_price == p1.price
    assert p1.quantity == ""
    assert p1.unit == ""
    for p in products:
        # No availability column is published, and the header states no
        # anchor reference date: absence must not be read as "unavailable",
        # and no date is invented.
        assert p.available is None
        assert p.anchor_price_date is None


def test_census_verify_head_parses_every_priced_row(crawler):
    """The census verify.json head capture (byte-exact, CRLF kept) carries
    the header, three complete rows and a fourth row cut mid-row by the
    2 KB range fetch. The cut row (ABOCA) still publishes its price, so
    it parses with the published price and empty trailing fields — the
    cut does not invent the missing fields."""
    text = CENSUS_HEAD.read_text(encoding="utf-8")
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 4
    assert [p.product_id for p in products] == [
        "C004640",
        "C014044",
        "C011773",
        "C009328",
    ]
    # ABILAR 10% MAST ZA RANE 20 G;C011773;;;;17.75;;;;;17.75 — no barcode
    # published anywhere on the row: the chain code is synthesized.
    assert products[2].product == "ABILAR 10% MAST ZA RANE 20 G"
    assert products[2].price == Decimal("17.75")
    assert products[2].anchor_price == Decimal("17.75")
    assert products[2].barcode == "krizevci:C011773"
    # ABOCA FITONASAL SPRAY DJEČJI;C009328;;;;18.31;; — cut by the range
    # fetch after the price: the price is kept (published), the missing
    # trailing fields stay empty (never invented), anchor stays None.
    assert products[3].product == "ABOCA FITONASAL SPRAY DJEČJI"
    assert products[3].price == Decimal("18.31")
    assert products[3].anchor_price is None
    assert products[3].barcode == "krizevci:C009328"


# --- barcode preference (value-based, the Istarske/Zadar/LEPEŠ pattern) ----


def test_valid_ean_barkod_preferred_over_barkod(crawler):
    # The ean_barkod column wins when it carries a valid GTIN. The barkod
    # value here is the invalid 12-digit shape from the live file.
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
    assert products[0].barcode == "krizevci:C000001"


def test_invalid_gtin_replaced_by_chain_code_in_fix(crawler):
    """Pins USE_CHAIN_ID_FOR_INVALID_GTIN (#416): a barcode that is not a
    valid GTIN is replaced by the chain product ID, never exported as-is.
    In the normal parse flow parse_csv_row already clears invalid barcodes
    before fix_product_data sees them, so the flag's own contribution is
    pinned here by calling fix_product_data directly with an invalid-GTIN
    barcode (a 13-digit internal code shape, the live barkod column's
    shape). With the flag off the invalid code would be exported as-is."""
    data = {
        "barcode": "1234567890123",  # 13 digits, invalid check digit
        "product_id": "C000001",
        "price": Decimal("9.99"),
        "unit_price": None,
    }
    fixed = crawler.fix_product_data(data)
    assert fixed["barcode"] == "krizevci:C000001"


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


def test_keep_row_rejects_missing_price_column_value(crawler, caplog):
    # A row whose price cell is empty (the captured cut-row shape) is
    # rejected with a warning, never emitted priceless.
    text = HEADER + "\n" + "ABIL"
    products = crawler.parse_csv(text, delimiter=";")
    assert products == []
    assert "ABIL" in caplog.text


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
    # A row with every optional field empty (the shape the captured cut
    # rows and many live rows have): parses with empty strings and None
    # values — no invented brand, quantity, unit, anchor or flag.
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
    assert p.barcode == "krizevci:C000001"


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
    crawler = KrizevciCrawler()
    # The three current files: store id is the 3-digit store token, the
    # publication date and time come from the name (never guessed).
    for url, store_id in [
        (URL_001, "001"),
        (URL_002, "002"),
        (URL_003, "003"),
    ]:
        parsed = crawler._parse_price_file_name(url)
        assert parsed is not None, url
        published, published_time, found_id = parsed
        assert found_id == store_id
        assert published == datetime.date(2026, 12, 9)
        assert published_time == "2141"
    # The archive names (different name tokens, same store tokens).
    for url, store_id in [
        (URL_001_ARCHIVE, "001"),
        (URL_002_ARCHIVE, "002"),
        (URL_003_ARCHIVE, "003"),
    ]:
        parsed = crawler._parse_price_file_name(url)
        assert parsed is not None, url
        assert parsed[2] == store_id
        assert parsed[0] == datetime.date(2026, 11, 17)


def test_file_pattern_rejects_services_and_foreign_shapes():
    crawler = KrizevciCrawler()
    # A services (USLUGE) file is not a goods price list.
    assert crawler._parse_price_file_name(URL_001.replace("ROBA", "USLUGE")) is None
    # A foreign directory is not the chain's published directory.
    assert (
        crawler._parse_price_file_name(
            f"{BASE}/wp-content/uploads/other/50560357007_X_001_ROBA_001_20261209_2141.CSV"
        )
        is None
    )
    # An impossible date (month 13) is not a publication date.
    assert (
        crawler._parse_price_file_name(
            f"{BASE}{DIR}50560357007_X_001_ROBA_001_20261340_2141.CSV"
        )
        is None
    )
    # A non-CSV extension is not a price list.
    assert (
        crawler._parse_price_file_name(
            f"{BASE}{DIR}50560357007_X_001_ROBA_001_20261209_2141.PDF"
        )
        is None
    )


# --- index discovery (host, traversal, date) --------------------------------


def make_index_html(*hrefs: str) -> str:
    items = "".join(f'<li><a href="{h}">x</a></li>' for h in hrefs)
    return f"<!DOCTYPE html><html><body><ul>{items}</ul></body></html>"


def test_get_index_page_selects_latest_file_per_store():
    crawler = KrizevciCrawler()
    html = make_index_html(
        URL_001, URL_002, URL_003, URL_001_OLD, URL_002_OLD, URL_003_OLD
    )
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 10))
    # One entry per store: the newest file published on or before the
    # wanted date wins per store (the 20261209 files), ordered by store id.
    assert [(url, store_id, published) for url, store_id, published in entries] == [
        (URL_001, "001", datetime.date(2026, 12, 9)),
        (URL_002, "002", datetime.date(2026, 12, 9)),
        (URL_003, "003", datetime.date(2026, 12, 9)),
    ]


def test_get_index_page_date_filter_falls_back_to_older_file():
    crawler = KrizevciCrawler()
    html = make_index_html(URL_001, URL_001_OLD, URL_001_ARCHIVE)
    # The wanted date predates the 20261209 and 20261126 files: the
    # 20261117 archive file is the only one published on or before it.
    entries = crawler.get_index_page(html, datetime.date(2026, 11, 20))
    assert entries == [(URL_001_ARCHIVE, "001", datetime.date(2026, 11, 17))]


def test_get_index_page_skips_files_published_after_the_date():
    crawler = KrizevciCrawler()
    future = f"{BASE}{DIR}50560357007_X_009_ROBA_001_20261220_0800.CSV"
    html = make_index_html(URL_001, future)
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 10))
    # The future-dated file is skipped; only the 20261209 file remains.
    assert entries == [(URL_001, "001", datetime.date(2026, 12, 9))]


def test_get_index_page_rejects_foreign_hosts_and_traversal():
    crawler = KrizevciCrawler()
    html = make_index_html(
        # Plain HTTP on the chain host: rejected (https only).
        URL_001.replace("https://", "http://"),
        # A foreign host: rejected.
        f"https://evil.example.org{DIR}50560357007_X_001_ROBA_001_20261209_2141.CSV",
        # A subdomain of the chain host: rejected (not verified in real data).
        f"https://cdn.ljekarna-krizevci.hr{DIR}50560357007_X_001_ROBA_001_20261209_2141.CSV",
        # The apex host (no www): rejected — the live site redirects it to
        # www, but the index publishes www links only.
        f"https://ljekarna-krizevci.hr{DIR}50560357007_X_001_ROBA_001_20261209_2141.CSV",
        # A traversal path (raw href carries ".."): rejected even though
        # urljoin would fold it to a valid-looking URL.
        f"{DIR[:-1]}/../../wp-config.php",
        # A traversal that folds back INTO the published directory to a
        # valid file name (urljoin result passes every other check): still
        # rejected, because the raw href carries ".." (the VZZ
        # defense-in-depth rule — a compromised link is not trusted even
        # when it folds to something valid).
        f"{DIR}x/../50560357007_LJEKARNA-IVANA-ZAKMARDIJA_002_ROBA_001_20261209_2141.CSV",
        # Userinfo on the chain host: rejected (would connect to an
        # unexpected service even on the right host).
        f"https://user:pass@www.ljekarna-krizevci.hr{DIR}50560357007_X_001_ROBA_001_20261209_2141.CSV",
        # A non-default port: rejected.
        f"https://www.ljekarna-krizevci.hr:8443{DIR}50560357007_X_001_ROBA_001_20261209_2141.CSV",
        # A non-price-list document: rejected.
        f"{BASE}/wp-content/uploads/kt_bazna_cijena/napomena.pdf",
        # The one valid link.
        URL_001,
    )
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 10))
    assert entries == [(URL_001, "001", datetime.date(2026, 12, 9))]


def test_get_index_page_raises_when_no_price_lists():
    crawler = KrizevciCrawler()
    html = make_index_html(f"{BASE}/wp-content/uploads/kt_bazna_cijena/napomena.pdf")
    with pytest.raises(ValueError, match="no price-list"):
        crawler.get_index_page(html, datetime.date(2026, 12, 10))


# --- robots.txt (fail-closed, RFC 9309) -------------------------------------


def resp(status: int, text: str = "") -> httpx.Response:
    """A mocked response carrying a request, so raise_for_status works."""
    return httpx.Response(
        status,
        text=text,
        request=httpx.Request("GET", "https://www.ljekarna-krizevci.hr/"),
    )


def test_robots_disallow_blocks_the_chain(monkeypatch):
    """robots.txt is fetched once per host before the first request; a
    Disallow rule for the URL stops the chain (CrawlerBlocked)."""
    crawler = KrizevciCrawler()
    crawler.REQUEST_DELAY = 0.0
    robots = resp(200, "User-agent: *\nDisallow: /objava-cjenika/\n")
    monkeypatch.setattr(crawler.client, "get", lambda url, **kw: robots)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_polite(INDEX_URL)
    assert crawler.blocked


def test_robots_missing_allows_the_fetch(monkeypatch):
    """A 404 robots.txt means no rules: the fetch proceeds (RFC 9309,
    logged)."""
    crawler = KrizevciCrawler()
    crawler.REQUEST_DELAY = 0.0
    responses = {
        ROBOTS_URL: resp(404),
        INDEX_URL: resp(200, "<html></html>"),
    }
    monkeypatch.setattr(crawler.client, "get", lambda url, **kw: responses[url])

    assert crawler.fetch_polite(INDEX_URL) == "<html></html>"


def test_robots_allow_allows_the_fetch(monkeypatch):
    crawler = KrizevciCrawler()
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
    crawler = KrizevciCrawler()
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
    crawler = KrizevciCrawler()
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
    crawler = KrizevciCrawler()
    crawler.REQUEST_DELAY = 0.0

    def boom(url, send, attempts=None):
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(crawler, "_with_retry", boom)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_polite(INDEX_URL)
    assert crawler.blocked


# --- iter_stores (fail-closed crawl, provenance) ----------------------------


def test_iter_stores_yields_stores_with_provenance(monkeypatch):
    """The index is fetched once; each store file is downloaded and parsed;
    every product carries the file's publication date and URL (per-price
    provenance, #581). The store name is the documented fallback (the file
    names carry no pharmacy name); coordinates stay None (#93)."""
    crawler = KrizevciCrawler()
    crawler.REQUEST_DELAY = 0.0
    html = make_index_html(URL_001, URL_002, URL_003)
    sample = SAMPLE.read_text(encoding="utf-8")

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        if url == INDEX_URL:
            return html
        return sample

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 10)))

    assert len(stores) == 3
    assert [s.store_id for s in stores] == ["001", "002", "003"]
    for s in stores:
        assert s.chain == "krizevci"
        assert s.store_type == "pharmacy"
        assert s.name == f"Ljekarna Križevci {s.store_id}"
        # No coordinates are invented (#93): the price files carry none.
        assert s.lat is None
        assert s.lon is None
        assert len(s.items) == 2
        for item in s.items:
            assert item.published_date == datetime.date(2026, 12, 9)
            assert item.source_url in (URL_001, URL_002, URL_003)
            assert item.source_file == item.source_url.rsplit("/", 1)[-1]


def test_iter_stores_keeps_stores_yielded_before_a_failed_branch(monkeypatch):
    """A branch download failure is not a silent gap: it raises
    CrawlerBlocked (chain incomplete) after the successful stores have
    been yielded, and sets the blocked flag (the Čakovec pattern)."""
    crawler = KrizevciCrawler()
    crawler.REQUEST_DELAY = 0.0
    html = make_index_html(URL_001, URL_002, URL_003)
    sample = SAMPLE.read_text(encoding="utf-8")

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        if url == INDEX_URL:
            return html
        if url == URL_002:
            raise httpx.ConnectError("boom")
        return sample

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    stores = []
    with pytest.raises(CrawlerBlocked, match="chain incomplete"):
        for store in crawler.iter_stores(datetime.date(2026, 12, 10)):
            stores.append(store)

    # Store 001 was yielded before the failure; 003 was never fetched.
    assert len(stores) == 1
    assert stores[0].store_id == "001"
    assert crawler.blocked


def test_iter_stores_empty_file_marks_chain_incomplete(monkeypatch):
    """A store file that parses to zero products is not a silent gap
    either: the chain is marked incomplete (the Vuković pattern)."""
    crawler = KrizevciCrawler()
    crawler.REQUEST_DELAY = 0.0
    html = make_index_html(URL_001)

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        if url == INDEX_URL:
            return html
        return HEADER + "\n"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    with pytest.raises(CrawlerBlocked, match="chain incomplete"):
        list(crawler.iter_stores(datetime.date(2026, 12, 10)))
    assert crawler.blocked


def test_iter_stores_index_failure_blocks(monkeypatch):
    """An index with no recognized price lists marks the chain incomplete
    (a format break, not an empty crawl)."""
    crawler = KrizevciCrawler()
    crawler.REQUEST_DELAY = 0.0

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_ALLOW
        return "<html><body><p>nothing here</p></body></html>"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    with pytest.raises(CrawlerBlocked, match="chain incomplete"):
        list(crawler.iter_stores(datetime.date(2026, 12, 10)))
    assert crawler.blocked


# --- registration (additive, in the four shared files) ----------------------


def test_krizevci_registered_everywhere():
    """The chain is registered in every registry the completeness tests
    check: CRAWLERS, daily EXPECTED, display names, categories."""
    from crawler.cli.daily import EXPECTED
    from crawler.crawl import CRAWLERS
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert CRAWLERS["krizevci"] is KrizevciCrawler
    assert "krizevci" in EXPECTED
    stores, products, prices = EXPECTED["krizevci"]
    assert stores >= 1
    assert products >= 0
    assert prices >= 0
    assert CHAIN_DISPLAY_NAMES["krizevci"] == "Ljekarna Križevci"
    assert CHAIN_CATEGORIES["krizevci"] == "pharmacy"
