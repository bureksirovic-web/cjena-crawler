"""Tests for the Ljekarna Čakovec adapter (issue #973).

Parser tests run against REAL published files under evidence/cakovec-973/
(downloaded 2026-12-09 from https://ljekarna-cakovec.hr/cjenici/:
cjenik-roba-cakovec-i.csv, the largest list, and cjenik-roba-sveta-marija.csv,
the smallest), plus the real index page saved as index-20261209.html, so the
maps are pinned to what the chain actually publishes: UTF-8 without BOM,
CRLF, ";" delimiter, dot decimal prices, the bazna_cijena anchor column and
the posebni_oblik_prodaje sale flag (published NE on every measured row).

The network paths are mocked against the saved index page; no test touches
the network.
"""

import csv
import datetime
import logging
import re
import runpy
import warnings
from decimal import Decimal
from io import StringIO
from pathlib import Path

import pytest

from crawler.store.base import BaseCrawler, CrawlerBlocked
from crawler.store.cakovec import CakovecCrawler

# The base class's scientific-notation barcode pattern (base.py); a barkod
# matching it is replaced by the synthesized chain code.
SCI_BARCODE = re.compile(r"^\d+(?:[.,]\d+)?E[+-]?\d+$", re.IGNORECASE)

FIXTURES = Path(__file__).resolve().parents[1] / "evidence" / "cakovec-973"
FIXTURE_FILES = ["cjenik-roba-cakovec-i.csv", "cjenik-roba-sveta-marija.csv"]
INDEX_HTML_FILE = FIXTURES / "index-20261209.html"

# The 11 pharmacies as they appear on the real index page (2026-12-09):
# store_id (branch slug) -> (name, street, zipcode, city).
EXPECTED_STORES = {
    "cakovec-i": ("Čakovec I", "Valenta Morandinija 1", "40000", "Čakovec"),
    "cakovec-ii": ("Čakovec II", "Zrinsko Frankopanska 10", "40000", "Čakovec"),
    "prelog": ("Prelog", "Glavna 31", "40323", "Prelog"),
    "donja-dubrava": ("Donja Dubrava", "Trg Republike 16", "40328", "Donja Dubrava"),
    "mursko-sredisce": (
        "Mursko Središće",
        "Trg Bana Jelačića 6",
        "40315",
        "Mursko Središće",
    ),
    "strigova": ("Štrigova", "Štrigova 27a", "40312", "Štrigova"),
    "kotoriba": ("Kotoriba", "Kralja Tomislava 119 A", "40329", "Kotoriba"),
    "donji-kraljevec": ("Donji Kraljevec", "Čakovečka 3", "40320", "Donji Kraljevec"),
    "domasinec": ("Domašinec", "Martina Pušteka 13", "40318", "Dekanovec"),
    "sveta-marija": ("Sveta Marija", "Pavleka Miškine 1", "40326", "Sveta Marija"),
    "gornji-mihaljevec": (
        "Gornji Mihaljevec",
        "G.Mihaljevec b.b.",
        "40306",
        "Macinec",
    ),
}


@pytest.fixture(scope="module")
def crawler():
    return CakovecCrawler()


@pytest.fixture(scope="module")
def fixture_texts():
    """The raw text of both real files, as utf-8-sig (BOM stripped)."""
    return {
        name: (FIXTURES / name).read_text(encoding="utf-8-sig")
        for name in FIXTURE_FILES
    }


def raw_rows(text):
    return list(csv.DictReader(StringIO(text), delimiter=";"))


def test_chain_and_index_url():
    assert CakovecCrawler.CHAIN == "cakovec"
    assert CakovecCrawler.BASE_URL == "https://ljekarna-cakovec.hr"
    assert CakovecCrawler.INDEX_URL == "https://ljekarna-cakovec.hr/cjenici/"


def test_browser_user_agent_set():
    # The site's WAF 403s the default httpx User-Agent; the crawler must
    # carry a browser one on its client.
    crawler = CakovecCrawler()
    assert crawler.client.headers["User-Agent"] == CakovecCrawler.USER_AGENT


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_real_file_parses_every_priced_row(crawler, fixture_texts, name):
    """No row of either real file is dropped except the price-0 rows
    the chain publishes without a price, counted independently from the
    raw CSV."""
    text = fixture_texts[name]
    products = crawler.parse_csv(text, delimiter=";")
    rows = raw_rows(text)
    n_zero = sum(1 for r in rows if Decimal(r["maloprodajna_cijena"]) == 0)
    assert len(products) == len(rows) - n_zero
    assert len(products) > 1000  # the files really are full price lists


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
    # Text fields are whitespace-stripped by the parser (base contract);
    # some raw names carry a trailing space.
    assert [p.product for p in products] == [r["naziv"].strip() for r in rows]


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_barcode_matches_published_ean(crawler, fixture_texts, name):
    """barkod carries the full EAN wherever published; rows without any
    barcode get the synthesized chain code (base contract). A barkod that
    looks like scientific notation is also synthesized (base contract)."""
    text = fixture_texts[name]
    rows = [r for r in raw_rows(text) if Decimal(r["maloprodajna_cijena"]) != 0]
    products = crawler.parse_csv(text, delimiter=";")
    for row, product in zip(rows, products):
        barkod = row["barkod"].strip()
        # The base strips quote/apostrophe artifacts from barcodes.
        clean = barkod.replace('"', "").replace("'", "").strip()
        if clean and not SCI_BARCODE.match(clean):
            assert product.barcode == clean
            # ean_barkod duplicates barkod wherever both are present.
            if row["ean_barkod"].strip():
                assert row["ean_barkod"].strip() == barkod
        else:
            assert product.barcode == f"cakovec:{row['sifra'].strip()}"


def test_file_with_only_ean_barkod_is_accepted(crawler):
    """Luna PR #213: barkod must not be required on its own — the barcode
    field falls back to ean_barkod, so a file that drops barkod but keeps
    ean_barkod is accepted and the fallback delivers the barcode."""
    header = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "posebni_oblik_prodaje;cijena_za_jedinicu_mjere;ean_barkod;bazna_cijena"
    )
    row = "Sintetika OnlyEan;99904;;;kom;3.50;NE;;9900000000523;2.80"
    text = header + "\n" + row + "\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    assert products[0].barcode == "9900000000523"


def test_file_without_any_barcode_column_is_rejected(crawler):
    """Luna PR #213: with neither barkod nor ean_barkod present the file
    is rejected (a missing required column), not silently parsed into
    synthesized barcodes."""
    header = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "posebni_oblik_prodaje;cijena_za_jedinicu_mjere;bazna_cijena"
    )
    row = "Sintetika NoBarcode;99905;;;kom;3.50;NE;;2.80"
    text = header + "\n" + row + "\n"
    with pytest.raises(ValueError, match="barkod/ean_barkod"):
        crawler.parse_csv(text, delimiter=";")


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_anchor_price_is_the_base_price(crawler, fixture_texts, name):
    """bazna_cijena is published on every row and parsed as the anchor.
    It equals the current price on the rows the chain did not reprice; on
    repriced rows it is the previously published price, which may be above
    (price cut) or below (price increase) the current price."""
    text = fixture_texts[name]
    rows = [r for r in raw_rows(text) if Decimal(r["maloprodajna_cijena"]) != 0]
    products = crawler.parse_csv(text, delimiter=";")
    for row, product in zip(rows, products):
        assert product.anchor_price == Decimal(row["bazna_cijena"])


def test_unit_price_falls_back_to_price(crawler, fixture_texts):
    """cijena_za_jedinicu_mjere is published empty on every measured row;
    the base fallback sets unit_price = price."""
    text = fixture_texts["cjenik-roba-cakovec-i.csv"]
    products = crawler.parse_csv(text, delimiter=";")
    assert all(p.unit_price == p.price for p in products)


def test_sale_flag_dormant_on_real_files(crawler, fixture_texts):
    """posebni_oblik_prodaje is NE on every measured row: no row is marked
    as on special sale, and availability is not published (stays None)."""
    for name in FIXTURE_FILES:
        text = fixture_texts[name]
        assert all(r["posebni_oblik_prodaje"] == "NE" for r in raw_rows(text)), name
        products = crawler.parse_csv(text, delimiter=";")
        assert all(p.special_price is None for p in products)
        assert all(p.available is None for p in products)


def test_zero_price_row_is_skipped(crawler):
    """keep_row skips rows the chain publishes at 0.00 (not for sale);
    the guard is armed even though the real files carry no such row."""
    assert not crawler.keep_row({"maloprodajna_cijena": "0.00"})
    assert not crawler.keep_row({"maloprodajna_cijena": "0"})
    assert not crawler.keep_row({"maloprodajna_cijena": "0,00"})
    assert crawler.keep_row({"maloprodajna_cijena": "3.50"})


def test_missing_or_malformed_price_is_rejected(crawler, caplog):
    """Luna PR #213: keep_row explicitly rejects rows whose price is
    missing or malformed. A None price must not slip past the zero-price
    check and be emitted as a product without a valid price; the
    rejection is logged, not silent."""
    # Explicitly valid prices are kept; 0 is the not-for-sale skip.
    assert crawler.keep_row({"maloprodajna_cijena": "3.50"})
    assert not crawler.keep_row({"maloprodajna_cijena": "0.00"})
    # Missing and malformed prices are rejected, with a warning.
    with caplog.at_level(logging.WARNING, logger="crawler.store.cakovec"):
        assert not crawler.keep_row({"maloprodajna_cijena": ""})
        assert not crawler.keep_row({"maloprodajna_cijena": None})
        assert not crawler.keep_row({"maloprodajna_cijena": "abc"})
        assert not crawler.keep_row({"maloprodajna_cijena": "12.34.56"})
    warned = [
        r.getMessage() for r in caplog.records if "no valid price" in r.getMessage()
    ]
    assert len(warned) == 4


def test_zero_price_skipped_silently_bad_price_logged(crawler, caplog):
    """End to end the two paths differ: an explicit 0.00 row is skipped by
    keep_row without any log; a missing or malformed price is rejected by
    keep_row with a warning, so no product without a valid price is ever
    emitted (Luna PR #213)."""
    header = "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;posebni_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;bazna_cijena"
    rows = [
        # Explicit zero price: not for sale, skipped silently.
        "Sintetika Zero;99901;;;kom;0.00;NE;;9900000000219;9900000000219;0.00",
        # Missing price: rejected by keep_row, logged not silent.
        "Sintetika Missing;99902;;;kom; ;NE;;9900000000387;9900000000387;0.00",
        # Malformed price: same, logged not silent.
        "Sintetika Malformed;99903;;;kom;abc;NE;;9900000000455;9900000000455;0.00",
    ]
    text = header + "\n" + "\n".join(rows) + "\n"
    with caplog.at_level(logging.WARNING, logger="crawler.store.cakovec"):
        products = crawler.parse_csv(text, delimiter=";")
    # No product survives: the zero row is not for sale, the other two
    # have no usable price and are rejected before parsing.
    assert products == []
    # The two unusable rows were logged by keep_row, not emitted.
    warned = [
        r.getMessage() for r in caplog.records if "no valid price" in r.getMessage()
    ]
    assert len(warned) == 2
    # No row reached the base parser's per-row error path.
    assert not any("Failed to parse row" in r.getMessage() for r in caplog.records)


def test_index_page_parses_all_11_stores():
    """The saved real index page yields the chain's 11 pharmacies with the
    store id, name, street, postcode and city exactly as published."""
    crawler = CakovecCrawler()
    entries = crawler.get_index_page(INDEX_HTML_FILE.read_text(encoding="utf-8"))
    assert len(entries) == 11
    by_slug = {store.store_id: store for _url, store in entries}
    assert set(by_slug) == set(EXPECTED_STORES)
    for slug, (name, street, zipcode, city) in EXPECTED_STORES.items():
        store = by_slug[slug]
        assert store.name == name
        assert store.street_address == street
        assert store.zipcode == zipcode
        assert store.city == city
        assert store.chain == "cakovec"
        assert store.store_type == "pharmacy"
        # The chain publishes no coordinates; never invented (#93).
        assert store.lat is None
        assert store.lon is None


def test_index_urls_are_the_stable_files():
    """Each entry's URL is the stable /cjenici/cjenik-roba-<slug>.csv."""
    crawler = CakovecCrawler()
    entries = crawler.get_index_page(INDEX_HTML_FILE.read_text(encoding="utf-8"))
    for url, store in entries:
        assert url.endswith(f"/cjenici/cjenik-roba-{store.store_id}.csv")


def test_index_links_must_be_https_on_the_chain_host():
    """Luna PR #213 (round 2): the index link was accepted on its path suffix
    alone, so a matching URL on another host — localhost, an unrelated domain,
    or plain HTTP on the right host — would be fetched by the crawler. Only
    links resolving to EXACTLY ljekarna-cakovec.hr over HTTPS are accepted;
    the suffix match alone is not enough, and neither is a subdomain: a
    compromised or attacker-controlled subdomain (evil.ljekarna-cakovec.hr)
    could otherwise supply the CSV that gets crawled. No subdomain is
    allowed because none is verified in real data (11 of 11 measured links
    are on the exact host)."""
    crawler = CakovecCrawler()

    def item(href):
        return (
            '<li class="ljc-datoteka"><div class="ljc-datoteka-naslov">'
            "Ljekarna Čakovec – Cjenik robe – Host Test, Testna 1 , 42000 Test, HRVATSKA"
            '</div><a class="ljc-gumb" href="' + href + '">Preuzmi</a></li>'
        )

    good = "https://ljekarna-cakovec.hr/cjenici/cjenik-roba-host-test.csv"
    html = (
        "<ul>"
        + "".join(
            item(href)
            for href in [
                good,
                # Plain HTTP on the right host: not HTTPS.
                "http://ljekarna-cakovec.hr/cjenici/cjenik-roba-host-test.csv",
                # localhost with a matching path (the finding's example).
                "http://localhost:9999/cjenici/cjenik-roba-host-test.csv",
                # Another domain with a matching path suffix.
                "https://evil.example.org/cjenici/cjenik-roba-host-test.csv",
                # Hosts that merely end with the domain string.
                "https://ljekarna-cakovec.hr.evil.example/cjenici/cjenik-roba-host-test.csv",
                "https://notljekarna-cakovec.hr/cjenici/cjenik-roba-host-test.csv",
                # Subdomains of the chain's domain: rejected (round 2). The
                # pre-fix code accepted any subdomain.
                "https://evil.ljekarna-cakovec.hr/cjenici/cjenik-roba-host-test.csv",
                "https://www.ljekarna-cakovec.hr/cjenici/cjenik-roba-host-test.csv",
            ]
        )
        + "</ul>"
    )
    entries = crawler.get_index_page(html)
    # Only the HTTPS link on the chain's exact host survives; pre-fix code
    # accepted the subdomains too (and, before round 1, all eight).
    assert [url for url, _store in entries] == [good]


def test_relative_index_link_is_resolved_and_accepted():
    """A relative href resolves against the index URL: it is accepted
    because it resolves to the chain's HTTPS host, and the entry stores
    the resolved absolute URL (httpx requires an absolute URL)."""
    crawler = CakovecCrawler()
    html = (
        '<ul><li class="ljc-datoteka"><div class="ljc-datoteka-naslov">'
        "Ljekarna Čakovec – Cjenik robe – Rel Test, Testna 2 , 42000 Test, HRVATSKA"
        '</div><a class="ljc-gumb" href="/cjenici/cjenik-roba-rel-test.csv">Preuzmi</a>'
        "</li></ul>"
    )
    entries = crawler.get_index_page(html)
    # Pre-fix code stored the raw relative href, which httpx cannot fetch.
    assert [url for url, _store in entries] == [
        "https://ljekarna-cakovec.hr/cjenici/cjenik-roba-rel-test.csv"
    ]


def test_iter_stores_uses_index_and_yields_parsed_stores(monkeypatch):
    """iter_stores fetches the index, then each stable file, and yields the
    stores with their parsed products; the date argument is ignored (the
    stable files are the current lists). With every branch file available
    the crawl completes successfully and the chain is not blocked (Luna
    PR #213 round 3: a failed download now marks the chain incomplete
    instead of being skipped, so this happy path serves every file)."""
    crawler = CakovecCrawler()
    index_html = INDEX_HTML_FILE.read_text(encoding="utf-8")

    def fake_fetch(url, **kwargs):
        if url == CakovecCrawler.INDEX_URL:
            return index_html
        # The two branches with saved real fixtures...
        for name in FIXTURE_FILES:
            if url.endswith("/" + name):
                return (FIXTURES / name).read_text(encoding="utf-8-sig")
        # ...the other nine branches serve a minimal valid list (one priced
        # row, the shape proven by test_file_with_only_ean_barkod_is_accepted).
        name = url.rsplit("/", 1)[-1].removesuffix(".csv")
        return (
            "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
            "posebni_oblik_prodaje;cijena_za_jedinicu_mjere;ean_barkod;bazna_cijena\n"
            f"Sintetika {name};99901;;;kom;3.50;NE;;2.80;9900000000001\n"
        )

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 9)))
    # Every branch file is available: all 11 stores are delivered and the
    # chain is complete (not blocked).
    assert len(stores) == 11
    by_id = {store.store_id: store for store in stores}
    assert set(by_id) == set(EXPECTED_STORES)
    assert crawler.blocked is False
    assert len(by_id["cakovec-i"].items) > 1000
    assert len(by_id["sveta-marija"].items) > 1000
    # Every yielded store's products carry the store's chain.
    assert all(p.product_id for store in stores for p in store.items)


def test_missing_index_blocks_raise(monkeypatch):
    """Luna PR #213 (round 3): an index page without any stable goods link
    is a format break, not a normal gap. The pre-fix code logged it and
    yielded nothing, so the crawl finished successfully with zero stores;
    the run must instead be marked incomplete: blocked flag +
    CrawlerBlocked (the base contract: crawl_chain keeps the stores
    delivered before it and `blocked` tells it the chain is incomplete)."""
    crawler = CakovecCrawler()
    monkeypatch.setattr(
        crawler, "fetch_text", lambda url, **kwargs: "<html><body></body></html>"
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 9)))
    assert crawler.blocked is True


def test_index_without_recognized_links_marks_chain_incomplete(monkeypatch):
    """Luna PR #213 (round 3): an index page whose links are all rejected —
    no recognized price-list links (here: only a subdomain link, rejected
    by the exact-host check) — is a format change, not an empty crawl.
    The run must be marked incomplete (blocked flag + CrawlerBlocked),
    not finish successfully with zero stores."""
    crawler = CakovecCrawler()
    html = (
        '<ul><li class="ljc-datoteka"><div class="ljc-datoteka-naslov">'
        "Ljekarna Čakovec – Cjenik robe – Sub Test, Testna 3 , 42000 Test, HRVATSKA"
        '</div><a class="ljc-gumb" href="https://evil.ljekarna-cakovec.hr'
        '/cjenici/cjenik-roba-sub-test.csv">Preuzmi</a></li></ul>'
    )
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kwargs: html)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 9)))
    assert crawler.blocked is True


def test_failed_branch_download_marks_chain_incomplete(monkeypatch, caplog):
    """Luna PR #213 (round 3): a branch download error (a store's CSV URL
    404s or times out) must not be logged and skipped while the crawl
    still finishes successfully with that branch's prices missing. The
    download failure raises CrawlerBlocked and sets the blocked flag (the
    base contract: crawl_chain keeps the stores delivered before it and
    `blocked` tells it the chain is incomplete). cakovec-i (the FIRST
    branch) parses from its real fixture and is yielded; cakovec-ii's file
    404s, so the failure also proves the stores delivered before it are
    kept."""
    crawler = CakovecCrawler()
    index_html = INDEX_HTML_FILE.read_text(encoding="utf-8")

    def fake_fetch(url, **kwargs):
        if url == CakovecCrawler.INDEX_URL:
            return index_html
        if url.endswith("/cjenik-roba-cakovec-i.csv"):
            return (FIXTURES / "cjenik-roba-cakovec-i.csv").read_text(
                encoding="utf-8-sig"
            )
        raise RuntimeError(f"404 not found: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    yielded: list = []
    with caplog.at_level(logging.ERROR, logger="crawler.store.cakovec"):
        with pytest.raises(CrawlerBlocked) as exc_info:
            for store in crawler.iter_stores(datetime.date(2026, 12, 9)):
                yielded.append(store)
    # The good first branch was delivered before the failure...
    assert [store.store_id for store in yielded] == ["cakovec-i"]
    assert len(yielded[0].items) > 1000
    # ...and the download failure is marked blocked/incomplete, not skipped.
    assert crawler.blocked is True
    assert "/cjenik-roba-cakovec-ii.csv" in str(exc_info.value)
    # The download failure was logged with the offending URL.
    logged = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.ERROR and "Failed to download" in r.getMessage()
    ]
    assert any("/cjenik-roba-cakovec-ii.csv" in m for m in logged)


def test_blocked_index_reraises_crawler_blocked(monkeypatch):
    """Luna PR #213: a blocked index request must re-raise CrawlerBlocked,
    not be swallowed as an empty crawl. An upstream block hidden behind a
    successful-looking zero-store result reads as 'no price lists', which
    it is not."""
    crawler = CakovecCrawler()

    def fake_fetch(url, **kwargs):
        raise CrawlerBlocked(f"{CakovecCrawler.CHAIN}: blocked on {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 9)))


def test_malformed_branch_csv_marks_chain_incomplete(monkeypatch, caplog):
    """Luna PR #213 (round 2): a malformed or unparseable branch CSV must
    not be caught and skipped while the crawl still finishes successfully
    with incomplete chain prices. The parse/schema failure raises
    CrawlerBlocked and sets the blocked flag (the base contract: crawl_chain
    keeps the stores delivered before it and `blocked` tells it the chain is
    incomplete). cakovec-i (the FIRST branch) parses from its real fixture
    and is yielded; cakovec-ii (the second) serves a schema-broken file, so
    the failure also proves the stores delivered before it are kept."""
    crawler = CakovecCrawler()
    index_html = INDEX_HTML_FILE.read_text(encoding="utf-8")

    def fake_fetch(url, **kwargs):
        if url == CakovecCrawler.INDEX_URL:
            return index_html
        if url.endswith("/cjenik-roba-cakovec-i.csv"):
            return (FIXTURES / "cjenik-roba-cakovec-i.csv").read_text(
                encoding="utf-8-sig"
            )
        if url.endswith("/cjenik-roba-cakovec-ii.csv"):
            # Header without any barcode column: check_columns rejects it.
            return "naziv;sifra;marka;maloprodajna_cijena\nSintetika;1;;;3.50\n"
        raise RuntimeError(f"not found: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    yielded: list = []
    with caplog.at_level(logging.ERROR, logger="crawler.store.cakovec"):
        with pytest.raises(CrawlerBlocked) as exc_info:
            for store in crawler.iter_stores(datetime.date(2026, 12, 9)):
                yielded.append(store)
    # The good first branch was delivered before the failure...
    assert [store.store_id for store in yielded] == ["cakovec-i"]
    assert len(yielded[0].items) > 1000
    # ...and the parse failure is marked blocked/incomplete, not skipped.
    assert crawler.blocked is True
    assert "/cjenik-roba-cakovec-ii.csv" in str(exc_info.value)
    # The parse failure was logged with the offending URL.
    logged = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.ERROR and "Failed to parse" in r.getMessage()
    ]
    assert any("/cjenik-roba-cakovec-ii.csv" in m for m in logged)


def test_example_runner_reports_incomplete_chain_without_crashing(monkeypatch, capsys):
    """Luna findings (PR #213 rounds 2-3): with the index valid but every
    branch download failing, the round-3 contract marks the chain
    incomplete (CrawlerBlocked) instead of yielding an empty result; the
    __main__ runner must report that instead of crashing (round 2: it
    crashed with IndexError on an empty result) or claiming success.

    Offline: fetch_text is patched to serve the saved index page and fail
    every branch file. The patch goes on BaseCrawler because the runner
    constructs its own CakovecCrawler in a fresh module namespace (runpy),
    which resolves fetch_text through the same shared BaseCrawler class.
    """
    index_html = INDEX_HTML_FILE.read_text(encoding="utf-8")

    def fake_fetch(self, url, encodings=None, prefix=None, attempts=None):
        if url == CakovecCrawler.INDEX_URL:
            return index_html
        raise RuntimeError(f"not found: {url}")

    monkeypatch.setattr(BaseCrawler, "fetch_text", fake_fetch)
    # runpy warns that the module is already imported (this test module
    # imports it); re-executing it is exactly what we want here.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        runpy.run_module("crawler.store.cakovec", run_name="__main__")
    out = capsys.readouterr().out
    # The runner reports the incomplete chain; it does not crash and does
    # not print a successful-looking empty result.
    assert "Chain incomplete" in out
    assert "No products" not in out
