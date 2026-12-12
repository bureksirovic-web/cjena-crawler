"""Tests for the Ljekarne Jagatić adapter (necesrazbojnice-crawler#434).

Parser tests run against the real published sample saved as
evidence/jagatic-434/sample.csv: the ticket's Srednjaci goods file
(https://www.ljekarne-jagatic.hr/cjenici/47025616118_prodavaonica_
Srednjaci_14_10000_Zagreb_000000001_ROBA_67_20261211_0745.csv), saved
byte for byte on 2026-12-12 — UTF-8 with BOM, CRLF, ";" delimited,
7,418 data rows. The live index page
(https://www.pharmacy.hr/cjenik/, captured 2026-12-12) is saved as
evidence/jagatic-434/index.html and its robots.txt as
evidence/jagatic-434/robots.txt; the network paths in the iter_stores
tests are mocked against fetch_text. No test touches the network.

The tenant host www.ljekarne-jagatic.hr 301-redirects to the platform
host www.pharmacy.hr for /cjenik/, the CSV downloads and robots.txt
(measured 2026-12-12; the pages are byte-identical), so the adapter
works against the platform host and accepts links on either verified
host.
"""

import datetime
import logging
import runpy
import warnings
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.base import BaseCrawler, CrawlerBlocked
from crawler.store.jagatic import JagaticCrawler

FIXTURE = (
    Path(__file__).resolve().parents[1] / "evidence" / "jagatic-434" / "sample.csv"
)
INDEX_FIXTURE = (
    Path(__file__).resolve().parents[1] / "evidence" / "jagatic-434" / "index.html"
)
ROBOTS_FIXTURE = (
    Path(__file__).resolve().parents[1] / "evidence" / "jagatic-434" / "robots.txt"
)

# The ticket's URL, on the tenant host: accepted because the tenant
# host is one of the two verified HTTPS hosts (it 301-redirects to the
# platform host, which the client follows).
SREDNJACI_URL = (
    "https://www.ljekarne-jagatic.hr/cjenici/47025616118_prodavaonica_"
    "Srednjaci_14_10000_Zagreb_000000001_ROBA_67_20261211_0745.csv"
)

# The ticket's required parse fixture, verbatim: the header and one row
# of the published file. The row carries a leading space in the name,
# an empty neto_kolicina, the quantity in mjerna_jedinica, an empty
# barkod/ean_barkod, the sale flag "ne", and an empty
# jedinicna_cijena (which must fall back to the price).
PINNED_CSV = (
    "naziv;sifra;marka;neto_kolicina;mjerna_jedinica;maloprodajna_cijena;"
    "poseban_oblik_prodaje;jedinicna_cijena;barkod;ean_barkod;bazna_cijena\r\n"
    '" Neutrogena lip balzam za usne";"C039558";"Neutrogena";;"4,5g";"3.19";'
    '"ne";;;;"3.19"\r\n'
)


@pytest.fixture(scope="module")
def crawler():
    return JagaticCrawler()


def index_row(name, csv_href, xml_href=None):
    """A row of the live index table: name cell, date cell, format cell."""
    links = f'<a href="{csv_href}">CSV</a>'
    if xml_href:
        links += f' <a class="price-list-xml-link" href="{xml_href}">XML</a>'
    return f"<tr><td>{name}</td><td>11.12.2026. 07:45</td><td>{links}</td></tr>"


def index_html(*rows):
    return (
        '<html><body><h1>Cjenik</h1><table class="table">'
        "<thead><tr><th>Objekt</th><th>Datum objave</th><th>Format</th></tr>"
        "</thead><tbody>" + "".join(rows) + "</tbody></table></body></html>"
    )


def robots_ok():
    return "User-agent: *\nDisallow: /private\n"


# --- the guide's required parse test ------------------------------------


def test_srednjaci_csv_and_store():
    """The ticket's pinned expectations for the Srednjaci file."""
    crawler = JagaticCrawler()

    # The store: one pharmacy parsed from the published file name.
    html = index_row("ZAGREB - Srednjaci", SREDNJACI_URL)
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 11))
    assert len(entries) == 1
    url, store, published = entries[0]
    assert url == SREDNJACI_URL
    assert published == datetime.date(2026, 12, 11)
    assert store.chain == "jagatic"
    assert store.store_type == "pharmacy"
    assert store.street_address == "Srednjaci 14"
    assert store.zipcode == "10000"
    assert store.city == "Zagreb"
    # The published coordinates stay None: a coordinate is never invented
    # (crawler/store/models.py contract); geocoding is the deferred step.
    assert store.lat is None
    assert store.lon is None

    # The item: one product parsed from the pinned row.
    products = crawler.parse_csv(PINNED_CSV, delimiter=";")
    assert len(products) == 1
    product = products[0]
    assert product.product_id == "C039558"
    assert product.product == "Neutrogena lip balzam za usne"
    assert product.unit == "4,5g"
    # No barcode column carries a value, so the chain SKU is synthesized.
    assert product.barcode == "jagatic:C039558"
    assert product.price == Decimal("3.19")
    assert product.unit_price == Decimal("3.19")
    assert product.anchor_price == Decimal("3.19")
    assert product.special_price is None


def test_real_fixture_parses_every_row():
    """The full published file parses: every row yields a product with a
    valid price, and the measured edge rows behave as measured."""
    crawler = JagaticCrawler()
    products = crawler.parse_csv(FIXTURE.read_text(encoding="utf-8-sig"), delimiter=";")
    # Every one of the 7,418 published rows has a valid price, so none is
    # dropped by keep_row.
    assert len(products) == 7418
    assert all(p.price is not None and p.price > 0 for p in products)

    by_id = {p.product_id: p for p in products}

    # A sale row (poseban_oblik_prodaje "da"): the published price is the
    # sale price and doubles as special_price (#37 neutral state).
    sale = by_id["C030259"]
    assert sale.price == Decimal("19.98")
    assert sale.special_price == Decimal("19.98")
    assert sale.anchor_price == Decimal("24.98")
    assert sale.barcode == "jagatic:C030259"

    # A non-sale row whose anchor price differs from the price.
    anchor = by_id["C038728"]
    assert anchor.price == Decimal("26.89")
    assert anchor.anchor_price == Decimal("25.90")
    assert anchor.special_price is None

    # A barkod that is not a GTIN (internal code) exports the chain SKU.
    internal = by_id["C004687"]
    assert internal.barcode == "jagatic:C004687"

    # A valid 13-digit GTIN passes through unchanged.
    gtin = by_id["C004000"]
    assert gtin.barcode == "3282779202558"

    # An empty bazna_cijena publishes no anchor price.
    no_anchor = by_id["C041019"]
    assert no_anchor.anchor_price is None
    assert no_anchor.unit_price == no_anchor.price == Decimal("51.64")


# --- class constants ------------------------------------------------------


def test_chain_and_urls():
    crawler = JagaticCrawler()
    assert crawler.CHAIN == "jagatic"
    # The platform host serves the index, the CSVs and robots.txt with the
    # default client user agent (measured 2026-12-12); the tenant host
    # 301-redirects to it and stays on the verified-host allow-list.
    assert crawler.BASE_URL == "https://www.pharmacy.hr"
    assert crawler.INDEX_URL == "https://www.pharmacy.hr/cjenik/"
    assert crawler.TENANT_URL == "https://www.ljekarne-jagatic.hr"
    assert crawler.USER_AGENT is None


def test_politeness_and_chain_id_settings():
    crawler = JagaticCrawler()
    # The ticket requires at least one second between requests; the most
    # recent adapters use two.
    assert crawler.REQUEST_DELAY >= 1.0
    # "sifra" is a pharmacy-internal code and some "barkod" values are
    # internal codes too: export the chain SKU when there is no valid GTIN.
    assert crawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True
    # The chain regenerates its downloads daily; leftovers beyond this age
    # are stale.
    assert crawler.MAX_STALE_DAYS == 2
    # No column states the date of the anchor price.
    assert crawler.ANCHOR_PRICE_DATE is None


# --- row filters ----------------------------------------------------------


def test_missing_price_header_is_rejected(crawler):
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv("naziv;sifra\nA;1\n", delimiter=";")


def test_zero_and_negative_price_rows_are_skipped(crawler):
    header = "naziv;sifra;maloprodajna_cijena;bazna_cijena;barkod;ean_barkod\n"
    rows = header + "A;1;0.00;1.00;;\nB;2;-1.50;1.00;;\nC;3;2.00;1.00;;\n"
    products = crawler.parse_csv(rows, delimiter=";")
    assert [p.product_id for p in products] == ["3"]


def test_missing_or_malformed_price_is_rejected(crawler, caplog):
    header = "naziv;sifra;maloprodajna_cijena;bazna_cijena;barkod;ean_barkod\n"
    rows = header + "A;1;;1.00;;\nB;2;abc;1.00;;\nC;3;2.00;1.00;;\n"
    with caplog.at_level(logging.WARNING, logger="crawler.store.jagatic"):
        products = crawler.parse_csv(rows, delimiter=";")
    assert [p.product_id for p in products] == ["3"]
    assert any("no valid price" in r.getMessage() for r in caplog.records)


# --- barcode preference ---------------------------------------------------


def test_ean_barkod_preferred_over_barkod(crawler):
    # barkod holds an internal code, ean_barkod a valid GTIN: the
    # preference must fall through to the populated ean_barkod.
    header = "naziv;sifra;maloprodajna_cijena;bazna_cijena;barkod;ean_barkod\n"
    rows = header + "A;1;2.00;2.00;UZU8RK;3282779202558\n"
    products = crawler.parse_csv(rows, delimiter=";")
    assert products[0].barcode == "3282779202558"


def test_invalid_gtin_barcode_exports_chain_sku(crawler):
    header = "naziv;sifra;maloprodajna_cijena;bazna_cijena;barkod;ean_barkod\n"
    rows = header + "A;1;2.00;2.00;UZU8RK;\n"
    products = crawler.parse_csv(rows, delimiter=";")
    assert products[0].barcode == "jagatic:1"


def test_valid_gtin_barcode_passes_through(crawler):
    header = "naziv;sifra;maloprodajna_cijena;bazna_cijena;barkod;ean_barkod\n"
    rows = header + "A;1;2.00;2.00;3282779202558;\n"
    products = crawler.parse_csv(rows, delimiter=";")
    assert products[0].barcode == "3282779202558"


# --- sale flag ------------------------------------------------------------


def test_sale_flag_maps_exactly(crawler):
    header = "naziv;sifra;maloprodajna_cijena;bazna_cijena;barkod;ean_barkod;poseban_oblik_prodaje\n"
    rows = (
        header + "A;1;2.00;3.00;;;da\n" + "B;2;2.00;3.00;;;ne\n" + "C;3;2.00;3.00;;;\n"
    )
    products = crawler.parse_csv(rows, delimiter=";")
    assert products[0].special_price == Decimal("2.00")
    assert products[1].special_price is None
    assert products[2].special_price is None


# --- index page parsing ---------------------------------------------------


def test_index_page_yields_current_branch_file():
    crawler = JagaticCrawler()
    html = index_row("ZAGREB - Srednjaci", SREDNJACI_URL)
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 11))
    assert len(entries) == 1
    url, store, published = entries[0]
    assert url == SREDNJACI_URL
    assert published == datetime.date(2026, 12, 11)
    # The branch name comes from the page's name cell.
    assert store.name == "ZAGREB - Srednjaci"


def test_index_page_accepts_both_verified_hosts():
    crawler = JagaticCrawler()
    platform = (
        "https://www.pharmacy.hr/cjenici/47025616118_prodavaonica_"
        "Srednjaci_14_10000_Zagreb_000000001_ROBA_67_20261211_0745.csv"
    )
    tenant = SREDNJACI_URL
    html = index_row("ZAGREB - Srednjaci", platform) + index_row(
        "ZAGREB - Srednjaci", tenant
    )
    # Two links, one stem: the newest wins, but both hosts parse.
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 11))
    assert len(entries) == 1


def test_index_page_rejects_foreign_hosts():
    crawler = JagaticCrawler()
    # Well-formed file names: the host (or scheme) check is what rejects.
    tail = (
        "/cjenici/47025616118_prodavaonica_Srednjaci_14_10000_Zagreb_"
        "000000001_ROBA_67_20261211_0745.csv"
    )
    bad = [
        # A foreign host, a subdomain and plain HTTP would let an
        # attacker-controlled page supply the CSV that gets crawled.
        f"https://evil.example{tail}",
        f"https://sub.pharmacy.hr{tail}",
        f"http://www.pharmacy.hr{tail}",
        # The bare tenant host without "www" is not a verified host.
        f"https://ljekarne-jagatic.hr{tail}",
    ]
    for href in bad:
        html = index_row("X", href)
        with pytest.raises(ValueError):
            crawler.get_index_page(html, datetime.date(2026, 12, 11))


def test_index_page_rejects_stale_dates():
    crawler = JagaticCrawler()
    date = datetime.date(2026, 12, 11)
    # Two days old is the current list boundary; three is a leftover.
    fresh = (
        "https://www.pharmacy.hr/cjenici/47025616118_prodavaonica_"
        "Srednjaci_14_10000_Zagreb_000000001_ROBA_65_20261209_0745.csv"
    )
    entries = crawler.get_index_page(index_row("X", fresh), date)
    assert len(entries) == 1

    stale = (
        "https://www.pharmacy.hr/cjenici/47025616118_prodavaonica_"
        "Srednjaci_14_10000_Zagreb_000000001_ROBA_64_20261208_0745.csv"
    )
    with pytest.raises(ValueError):
        crawler.get_index_page(index_row("X", stale), date)

    future = (
        "https://www.pharmacy.hr/cjenici/47025616118_prodavaonica_"
        "Srednjaci_14_10000_Zagreb_000000001_ROBA_68_20261213_0745.csv"
    )
    with pytest.raises(ValueError):
        crawler.get_index_page(index_row("X", future), date)


def test_index_page_deduplicates_branch_files():
    crawler = JagaticCrawler()
    date = datetime.date(2026, 12, 11)
    stem = (
        "https://www.pharmacy.hr/cjenici/47025616118_prodavaonica_"
        "Srednjaci_14_10000_Zagreb_000000001_ROBA_"
    )
    older = stem + "66_20261210_0745.csv"
    newer = stem + "67_20261211_0745.csv"
    entries = crawler.get_index_page(
        index_row("X", older) + index_row("X", newer), date
    )
    assert len(entries) == 1
    assert entries[0][0] == newer
    assert entries[0][2] == date

    # Same date, different generation time: the later time wins.
    earlier_time = stem + "67_20261211_0700.csv"
    entries = crawler.get_index_page(
        index_row("X", newer) + index_row("X", earlier_time), date
    )
    assert len(entries) == 1
    assert entries[0][0] == newer


def test_index_page_skips_old_format_and_undated_links():
    crawler = JagaticCrawler()
    date = datetime.date(2026, 12, 11)
    # The old naming scheme (DD.MM.YYYY stamp) and the undated
    # "/cjenik-aktualni" links are not read: only the dated ROBA files.
    old_format = (
        "https://www.pharmacy.hr/cjenici/47025616118_prodavaonica_"
        "Srednjaci_14_10000_Zagreb_000000001_53_26.11.2026_07.45.13.410.csv"
    )
    undated = "https://www.pharmacy.hr/cjenik-aktualni/43/roba.csv"
    with pytest.raises(ValueError):
        crawler.get_index_page(
            index_row("X", old_format) + index_row("Y", undated), date
        )


def test_index_page_excludes_internet_trgovina():
    crawler = JagaticCrawler()
    web_shop = (
        "https://www.pharmacy.hr/cjenici/47025616118_internet-trgovina_"
        "Trg_Antuna_Mihanovi%C4%87a_1__Dubec__10040_Dubrava__Hrvatska_"
        "Pharmacy_ROBA_67_20261211_0745.csv"
    )
    with pytest.raises(ValueError):
        crawler.get_index_page(
            index_row("Web shop", web_shop), datetime.date(2026, 12, 11)
        )


def test_index_page_ignores_xml_links():
    crawler = JagaticCrawler()
    csv_href = (
        "https://www.pharmacy.hr/cjenici/47025616118_prodavaonica_"
        "Srednjaci_14_10000_Zagreb_000000001_ROBA_67_20261211_0745.csv"
    )
    xml_href = csv_href[:-4] + ".xml"
    html = index_row("ZAGREB - Srednjaci", csv_href, xml_href)
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 11))
    assert len(entries) == 1
    assert entries[0][0] == csv_href


def test_index_page_without_recognized_links():
    crawler = JagaticCrawler()
    with pytest.raises(ValueError):
        crawler.get_index_page(
            "<html><body></body></html>", datetime.date(2026, 12, 11)
        )


def test_real_index_page_fixture():
    """The captured live index page yields one store per physical branch:
    ten prodavaonica, the web shop excluded, each with its own file."""
    crawler = JagaticCrawler()
    entries = crawler.get_index_page(
        INDEX_FIXTURE.read_text(encoding="utf-8"), datetime.date(2026, 12, 11)
    )
    assert len(entries) == 10
    stores = [store for _url, store, _published in entries]
    ids = [store.store_id for store in stores]
    assert len(set(ids)) == 10
    # The web shop is excluded, and no store is named after it.
    assert not any("Web shop" in store.name for store in stores)

    by_id = {store.store_id: store for store in stores}
    srednjaci = by_id["000000001"]
    assert srednjaci.street_address == "Srednjaci 14"
    assert srednjaci.zipcode == "10000"
    assert srednjaci.city == "Zagreb"
    assert srednjaci.name == "ZAGREB - Srednjaci"
    # Bedenica publishes no postcode in its file name: the postcode stays
    # empty rather than guessed, the street and city are the published
    # tokens, and the branch is still read.
    bedenica = by_id["P-43"]
    assert bedenica.street_address == "Bedenica 105G"
    assert bedenica.zipcode == ""
    assert bedenica.city == "BEDENICA"
    # Every entry is dated the newest published date.
    assert all(
        published == datetime.date(2026, 12, 11) for _u, _s, published in entries
    )


def test_multiword_city_keeps_every_token_after_the_postcode(crawler):
    """A multiword city keeps every token after the postcode, not just the
    last one: the real Gornja Rijeka stem (evidence/jagatic-434/index.html,
    href /cjenici/47025616118_prodavaonica_Trg_S._Rubido_3_48268__Gornja_
    Rijeka_380930609_ROBA_67_20261211_0745.csv) ends in the two tokens
    "Gornja" and "Rijeka"; the city is their join, and the street and
    postcode parsing are unchanged by the fix."""
    stem = "prodavaonica_Trg_S._Rubido_3_48268__Gornja_Rijeka_380930609"
    store = crawler._make_store(stem, "GORNJA RIJEKA")
    assert store is not None
    assert store.city == "Gornja Rijeka"
    # The street and postcode behaviour is untouched by the fix.
    assert store.street_address == "Trg S. Rubido 3"
    assert store.zipcode == "48268"
    assert store.store_id == "380930609"


def test_repeated_postcode_city_follows_the_last_postcode(crawler):
    """Some published file names repeat the postcode. The real Zagreb–Dubec
    stem (evidence/jagatic-434/index.html, href
    /cjenici/...prodavaonica_Trg_Antuna_Mihanovi%C4%87a_1__Dubec_10040_
    Dubrava_10040_Zagreb_306130602_ROBA_67_20261211_0745.csv) splits into
    tokens ["Trg", "Antuna", "Mihanovića", "1", "Dubec", "10040",
    "Dubrava", "10040", "Zagreb"]: the city is the tokens after the LAST
    five-digit postcode ("Zagreb"), not everything after the first
    ("Dubrava 10040 Zagreb"). The postcode stays the FIRST one ("10040",
    the published one) and the street logic (tokens before the first
    postcode) is unchanged."""
    stem = (
        "prodavaonica_Trg_Antuna_Mihanovića_1__Dubec_10040_"
        "Dubrava_10040_Zagreb_306130602"
    )
    store = crawler._make_store(stem, "ZAGREB - Dubec")
    assert store is not None
    assert store.city == "Zagreb"
    assert store.zipcode == "10040"
    assert store.store_id == "306130602"


# --- robots.txt -----------------------------------------------------------


def test_real_robots_fixture_rules(monkeypatch):
    """The published robots.txt carries a UTF-8 BOM; the BOM must be
    stripped before parsing, or the Disallow rules silently stop matching
    (measured 2026-12-12)."""
    crawler = JagaticCrawler()
    monkeypatch.setattr(
        crawler, "fetch_text", lambda url, **kw: ROBOTS_FIXTURE.read_text()
    )
    crawler._ensure_robots()
    assert crawler._robots_allow("https://www.pharmacy.hr/cjenik/") is True
    assert crawler._robots_allow("https://www.pharmacy.hr/cjenici/x.csv") is True
    assert crawler._robots_allow("https://www.pharmacy.hr/cjenici/x?query=1") is False


def test_bom_robots_disallow_is_enforced(monkeypatch):
    crawler = JagaticCrawler()
    monkeypatch.setattr(
        crawler,
        "fetch_text",
        lambda url, **kw: "\ufeffUser-agent: *\nDisallow: /cjenik/\n",
    )
    crawler._ensure_robots()
    assert crawler._robots_allow("https://www.pharmacy.hr/cjenik/") is False


# --- iter_stores (network mocked at fetch_text) --------------------------


def test_iter_stores_yields_parsed_stores(monkeypatch):
    crawler = JagaticCrawler()
    pages = {
        "https://www.pharmacy.hr/robots.txt": robots_ok(),
        JagaticCrawler.INDEX_URL: index_row("ZAGREB - Srednjaci", SREDNJACI_URL),
        SREDNJACI_URL: PINNED_CSV,
    }

    def fake_fetch(url, **kwargs):
        if url not in pages:
            raise OSError(f"unexpected URL requested: {url}")
        return pages[url]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 1
    store = stores[0]
    assert store.store_id == "000000001"
    assert len(store.items) == 1
    # Per-price provenance: the file's publication date and URL, and the
    # file name, are recorded — never guessed (#581).
    assert all(p.published_date == datetime.date(2026, 12, 11) for p in store.items)
    assert all(p.source_url == SREDNJACI_URL for p in store.items)
    assert all(
        p.source_file
        == "47025616118_prodavaonica_Srednjaci_14_10000_Zagreb_000000001_ROBA_67_20261211_0745.csv"
        for p in store.items
    )


def test_robots_disallow_blocks_chain(monkeypatch):
    crawler = JagaticCrawler()
    pages = {
        "https://www.pharmacy.hr/robots.txt": "User-agent: *\nDisallow: /\n",
        JagaticCrawler.INDEX_URL: index_row("X", SREDNJACI_URL),
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_robots_missing_allows_all(monkeypatch):
    """A robots.txt that cannot be fetched publishes no rules: the crawl
    proceeds (the files are public downloads)."""
    crawler = JagaticCrawler()

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            raise OSError("no robots.txt")
        if url == JagaticCrawler.INDEX_URL:
            return index_row("X", SREDNJACI_URL)
        if url == SREDNJACI_URL:
            return PINNED_CSV
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 1


def test_failed_branch_download_marks_chain_incomplete(monkeypatch):
    crawler = JagaticCrawler()
    pages = {
        "https://www.pharmacy.hr/robots.txt": robots_ok(),
        JagaticCrawler.INDEX_URL: index_row("X", SREDNJACI_URL),
    }

    def fake_fetch(url, **kwargs):
        if url == SREDNJACI_URL:
            raise OSError("download failed")
        return pages[url]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_malformed_branch_csv_marks_chain_incomplete(monkeypatch):
    crawler = JagaticCrawler()
    pages = {
        "https://www.pharmacy.hr/robots.txt": robots_ok(),
        JagaticCrawler.INDEX_URL: index_row("X", SREDNJACI_URL),
        SREDNJACI_URL: "naziv;sifra\nA;1\n",  # missing required columns
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_index_without_recognized_links_marks_chain_incomplete(monkeypatch):
    crawler = JagaticCrawler()
    pages = {
        "https://www.pharmacy.hr/robots.txt": robots_ok(),
        JagaticCrawler.INDEX_URL: "<html><body></body></html>",
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_get_all_products_returns_list(monkeypatch):
    crawler = JagaticCrawler()
    pages = {
        "https://www.pharmacy.hr/robots.txt": robots_ok(),
        JagaticCrawler.INDEX_URL: index_row("X", SREDNJACI_URL),
        SREDNJACI_URL: PINNED_CSV,
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    stores = crawler.get_all_products(datetime.date(2026, 12, 12))
    assert isinstance(stores, list)
    assert len(stores) == 1


def test_example_runner_reports_incomplete_chain_without_crashing(monkeypatch, capsys):
    """The __main__ block reports an incomplete chain instead of crashing
    or claiming success (cakovec pattern)."""
    monkeypatch.setattr(
        BaseCrawler,
        "fetch_text",
        lambda self, url, **kw: "<html><body></body></html>",
    )
    # runpy warns that the module is already imported (this test module
    # imports it); re-executing it is exactly what we want here.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        runpy.run_module("crawler.store.jagatic", run_name="__main__")
    captured = capsys.readouterr()
    assert "Chain incomplete" in captured.out
    assert "No products" not in captured.out
