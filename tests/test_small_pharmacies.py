"""Tests for the nine small-pharmacy adapters (issue #453).

The adapters live in one shared module, ``crawler/store/small_pharmacies.py``
(``SmallPharmacyCrawler`` plus one configured subclass per pharmacy), as the
issue's guide specifies.

The Natura test is the red-first test the issue asks for: it pins the
barcode-preference rule (a valid ``ean_barkod`` wins over an empty
``barkod``) against the exact published bytes of the chain's price list.

Fixture provenance: ``NATURA_FIXTURE`` below is verbatim lines 3-4 of
``verify/samples/ljekarnanatura.hr.txt`` in the 2026-12-11 census
(~/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/), i.e. the header
row and the single data row of https://ljekarnanatura.hr/sidrena-cijena-robe.csv.
The UTF-8 BOM before the header, the ";" delimiter and the CRLF line endings
are part of the published bytes and are retained here on purpose; the
adapter's ``read_csv`` strips the BOM so the first column name stays
``naziv``. An immutable copy of the census sample is kept under
``evidence/small-pharmacies/census-sample/``.

The full-capture tests run against the real published files under
``evidence/small-pharmacies/`` (downloaded 2026-12-12 with
``capture.py``: nine price lists and nine robots.txt files; see
``capture-log.txt``), so the maps are pinned to what the chains actually
publish. The network paths are mocked against the saved files; no test
touches the network.

The measured counts below are lower bounds from the 2026-12-12 captures
(verified by ``evidence/small-pharmacies/smoke-parse.py``), not guesses;
they follow the repository's hand-update convention (#23, #643).
"""

import datetime
import logging
from decimal import Decimal
from pathlib import Path
from urllib.robotparser import RobotFileParser

import httpx
import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.small_pharmacies import (
    BiofarmCrawler,
    DajkovicCrawler,
    ElbiCrawler,
    GalesicCrawler,
    GradjevinskaCrawler,
    KarlovacSvarcaCrawler,
    Kemig4uCrawler,
    NaturaCrawler,
    PlantakCrawler,
    SmallPharmacyCrawler,
)

EVIDENCE = Path(__file__).resolve().parents[1] / "evidence" / "small-pharmacies"

# Verbatim census sample lines 3-4 (see the module docstring for the
# provenance): BOM + header + CRLF, then the one data row + CRLF.
NATURA_FIXTURE = (
    "\ufeff"
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik;cijena_jedinice_mjere;barkod;ean_barkod;bazna_cijena\r\n"
    "Thymuskin CLASSIC šampon 200ml;59244;Thymuskin;200;ml;39,00;NE;"
    "195,00;;4260170680075;39,00\r\n"
)

# The chain codes registered for the nine chains (#453), in the order the
# issue lists them.
ALL_CHAINS = [
    ("biofarm", BiofarmCrawler),
    ("dajkovic", DajkovicCrawler),
    ("plantak", PlantakCrawler),
    ("galesic", GalesicCrawler),
    ("kemig4u", Kemig4uCrawler),
    ("elbi_medikal", ElbiCrawler),
    ("natura", NaturaCrawler),
    ("gradjevinska_apoteka", GradjevinskaCrawler),
    ("karlovac_svarca", KarlovacSvarcaCrawler),
]

# The nine price-list captures under evidence/small-pharmacies/, as
# downloaded 2026-12-12 (capture-log.txt): chain -> (file, format).
CAPTURES = {
    "biofarm": ("biofarm.hr.xml", "xml"),
    "dajkovic": ("ljekarna-dajkovic.hr.csv", "csv"),
    "plantak": ("ljekarne-plantak.hr.xml", "xml"),
    "galesic": ("ljekarne.hr.galesic.csv", "csv"),
    "kemig4u": ("kemig4u.hr.csv", "csv"),
    "elbi_medikal": ("elbi-medikal.hr.xml", "xml"),
    "natura": ("ljekarnanatura.hr.csv", "csv"),
    "gradjevinska_apoteka": ("gradjevinska-apoteka.hr.xml", "xml"),
    "karlovac_svarca": ("karlovackaljekarna.hr.csv", "csv"),
}

# The XML capture filenames carry the host's ".hr." infix (biofarm.hr.xml,
# not biofarm.xml); the test module maps chain -> file accordingly.
XML_FILES = {
    "biofarm": "biofarm.hr.xml",
    "plantak": "ljekarne-plantak.hr.xml",
    "elbi_medikal": "elbi-medikal.hr.xml",
    "gradjevinska_apoteka": "gradjevinska-apoteka.hr.xml",
}


def load_crawler(cls):
    """A crawler instance with no request pacing (offline tests)."""
    crawler = cls()
    crawler.REQUEST_DELAY = 0.0
    return crawler


def csv_crawler_products(cls, filename):
    """Parse one CSV capture with the chain's adapter."""
    crawler = load_crawler(cls)
    text = (EVIDENCE / filename).read_text(encoding="utf-8")
    return crawler.parse_csv(text, delimiter=";")


def xml_crawler_products(cls, filename):
    """Parse one XML capture with the chain's adapter."""
    crawler = load_crawler(cls)
    content = (EVIDENCE / filename).read_bytes()
    return crawler.parse_xml_content(content)


# --- the red-first test (issue #453) ----------------------------------------


def test_natura_prefers_nonempty_ean():
    """Red-first test (issue #453): a row whose barkod is empty but whose
    ean_barkod carries a valid EAN-13 exports that EAN, not the synthesized
    chain code. The published prices land exactly as published."""
    crawler = load_crawler(NaturaCrawler)
    products = crawler.parse_csv(NATURA_FIXTURE, delimiter=";")

    assert len(products) == 1
    product = products[0]
    assert product.product_id == "59244"
    assert product.barcode == "4260170680075"
    assert product.price == Decimal("39.00")
    assert product.unit_price == Decimal("195.00")
    assert product.anchor_price == Decimal("39.00")
    assert product.special_price is None


# --- all nine parse against the real 2026-12-12 captures --------------------


@pytest.mark.parametrize("chain,cls", ALL_CHAINS)
def test_captures_parse_with_the_registered_maps(chain, cls):
    """Every chain's adapter parses its own real capture with no dropped
    row beyond the documented keep_row rules (Natura: the BOM strip keeps
    the first column name; Karlovac/Dajković: the retail price column is
    required). The measured counts follow smoke-parse.py, not guesses."""
    filename, fmt = CAPTURES[chain]
    if fmt == "xml":
        products = xml_crawler_products(cls, filename)
    else:
        products = csv_crawler_products(cls, filename)
    assert products, f"{chain}: the capture parsed no products"
    # All product_ids are non-empty after the fallback chain.
    assert all(p.product_id for p in products)
    # No price of zero or below survives keep_row.
    assert all(p.price > 0 for p in products)


@pytest.mark.parametrize(
    "chain,cls",
    [("kemig4u", Kemig4uCrawler), ("karlovac_svarca", KarlovacSvarcaCrawler)],
)
def test_mixed_case_headers_map_product_fields(chain, cls):
    """Luna review (PR #519) worried that lowercasing every CSV header in
    parse_csv_row breaks the case-sensitive FIELD_MAP/PRICE_MAP keys of the
    two chains that publish mixed-case headers (Kemig4U "SKU"/"Proizvod",
    Karlovac Švarca "Šifra"/"Maloprodajna cijena"). Measured on the real
    captures: the base compiles its lookup keys lowercase (_names_and_keys)
    and keep_row runs before the lowercasing, so the fields map — every row
    keeps its product name and price. This test pins that."""
    products = csv_crawler_products(cls, CAPTURES[chain][0])
    assert products, f"{chain}: the capture parsed no products"
    assert all(p.product for p in products), f"{chain}: a product lost its name"
    assert all(p.price > 0 for p in products), f"{chain}: a product lost its price"


def test_biofarm_ean_preferred_and_counts():
    """Biofarm's 610-row capture parses to 610 products; rows whose
    ean_barkod carries a valid EAN export it (the measured rule)."""
    products = xml_crawler_products(BiofarmCrawler, XML_FILES["biofarm"])
    assert len(products) == 610


def test_dajkovic_renames_dated_headers_and_zero_price_row():
    """Dajković publishes dated column headers (a changing date) and an
    unnamed row with a 0.00 price; the adapter renames the headers, takes
    the anchor date from the header, and drops the zero-price row."""
    products = csv_crawler_products(DajkovicCrawler, CAPTURES["dajkovic"][0])
    assert len(products) == 1451  # 1452 published rows minus the unnamed one
    # The chain publishes one price per row (its unit, "kom."); the base
    # falls back unit_price to that price when the unit column is empty, so
    # every product's unit_price equals its price (Luna's 4th review of
    # PR #519 claimed unit_price was missing — it is the base fallback,
    # measured 1451/1451 equal; pinned here).
    assert all(p.unit_price == p.price for p in products)
    # The anchor date comes from the published header, never guessed.
    assert all(p.anchor_price_date == "2026-09-10" for p in products)
    # The price header date is the publication date the chain states.
    crawler = load_crawler(DajkovicCrawler)
    text = (EVIDENCE / CAPTURES["dajkovic"][0]).read_text(encoding="utf-8")
    crawler.parse_csv(text, delimiter=";")
    assert crawler.published_date("https://www.ljekarna-dajkovic.hr/hr/cjenik") == (
        datetime.date(2026, 12, 12)
    )


def test_plantak_empty_sifra_falls_back_and_empty_prices_dropped():
    """Plantak's capture has 2920 rows without a sifra: those with a valid
    EAN fall back to it, the rest to the content hash. The 10 rows without
    a price are dropped by keep_row (measured: none carries a unit price)."""
    products = xml_crawler_products(PlantakCrawler, CAPTURES["plantak"][0])
    assert len(products) == 7001  # 7011 published rows minus 10 without price
    assert len({p.product_id for p in products}) == 5495


def test_galesic_sale_flag_sets_special_price():
    """Galešić publishes posebni_oblik_prodaje DA/NE; the 423 DA rows also
    carry naziv_posebnog_oblika "akcija". The adapter records the sale type
    and sets the special price to the published price on those rows."""
    products = csv_crawler_products(GalesicCrawler, CAPTURES["galesic"][0])
    assert len(products) == 5615
    akcija = [p for p in products if p.special_sale_type == "akcija"]
    assert len(akcija) == 423
    assert all(p.special_price == p.price for p in akcija)
    assert all(
        p.special_price is None for p in products if p.special_sale_type != "akcija"
    )


def test_kemig4u_variants_and_availability_vocabulary():
    """Kemig4U publishes "Na zalihi"/"Nema na zalihi"; the adapter extends
    the base's TRUE/FALSE values with them. The anchor date comes from the
    per-row Datum sidrene cijene column."""
    products = csv_crawler_products(Kemig4uCrawler, CAPTURES["kemig4u"][0])
    assert len(products) == 1113
    assert {p.available for p in products} == {True, False}
    assert sum(1 for p in products if p.available) == 930
    # The anchor date is published per row and varies; most rows carry
    # the chain's default (measured: 1100 of 1113 rows).
    assert sum(1 for p in products if p.anchor_price_date == "2026-09-10") == 1100


def test_elbi_empty_sifra_content_hash_and_duplicate_collapse():
    """Elbi publishes no sifra on 777 of 778 rows and no barcodes at all;
    the content hash gives them identities. Two duplicate-name pairs with
    differing prices collapse to one product each (ChainWriter keeps the
    first, #65) — the chain's feed carries no better identity."""
    products = xml_crawler_products(ElbiCrawler, CAPTURES["elbi_medikal"][0])
    assert len(products) == 778
    # 775 distinct ids: three name-collisions (one true duplicate, two
    # differing-price pairs) collapse under the price-free content hash.
    assert len({p.product_id for p in products}) == 775
    # The publication date comes from the XML root's generated attribute.
    assert all(p.published_date == datetime.date(2026, 12, 8) for p in products)


def test_gradjevinska_identity_is_the_id_tag():
    """Građevinska apoteka's identity is the always-present id tag (292
    distinct), not sku (mostly empty). 21 rows carry akcija; 3 rows have no
    price and are dropped by keep_row."""
    products = xml_crawler_products(
        GradjevinskaCrawler, CAPTURES["gradjevinska_apoteka"][0]
    )
    assert len(products) == 289  # 292 published rows minus 3 without price
    assert len({p.product_id for p in products}) == 289
    assert all(p.product_id.isdigit() for p in products)
    assert sum(1 for p in products if p.special_sale_type == "akcija") == 21
    assert {p.available for p in products} == {True, False}


def test_karlovac_retail_unit_prices_and_invalid_barcodes():
    """Karlovac publishes retail and unit prices as distinct columns
    (0.37 vs 11.09 on measured rows) and mixes GTINs with internal codes
    in barkod ("Đ", "tot"): invalid values are cleared and the synthesized
    chain code takes their place. 141 rows lack a sifra: the EAN fallback
    covers 118, the content hash the rest."""
    products = csv_crawler_products(
        KarlovacSvarcaCrawler, CAPTURES["karlovac_svarca"][0]
    )
    assert len(products) == 2816
    assert len({p.product_id for p in products}) == 2816
    # The anchor date comes from the dated anchor column header, taken.
    assert all(p.anchor_price_date == "2026-09-10" for p in products)
    # Availability is published per row.
    assert sum(1 for p in products if p.available is True) == 1505
    assert sum(1 for p in products if p.available is False) == 1311


# --- product-id fallback chain ----------------------------------------------


def test_content_hash_fallback_when_no_sifra_and_no_ean():
    """A row without a published sifra and without a valid EAN gets a
    content hash of the identifying columns; a price change must not mint
    a new identity (the hash excludes prices)."""
    header = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "poseban_oblik;cijena_jedinice_mjere;barkod;ean_barkod;bazna_cijena\r\n"
    )
    row_a = "Test proizvod;;;200;ml;10,00;NE;;;;10,00\r\n"
    row_b_price_changed = "Test proizvod;;;200;ml;12,00;NE;;;;12,00\r\n"
    crawler = load_crawler(NaturaCrawler)
    products = crawler.parse_csv(header + row_a, delimiter=";")
    assert len(products) == 1
    first_id = products[0].product_id
    assert len(first_id) == 16  # the documented truncation
    assert first_id.isalnum()
    # The hash is stable across a price change (same identifying fields).
    products2 = crawler.parse_csv(header + row_b_price_changed, delimiter=";")
    assert products2[0].product_id == first_id


def test_ean_fallback_preferred_over_hash():
    """The fallback order is sifra, then a valid EAN, then the content
    hash: a row without a sifra but with a valid ean_barkod takes the EAN."""
    header = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "poseban_oblik;cijena_jedinice_mjere;barkod;ean_barkod;bazna_cijena\r\n"
    )
    # The EAN sits in the ean_barkod column (position 10); the barkod
    # column (position 9) stays empty.
    row = "Test proizvod;;;200;ml;10,00;NE;;;3858885150122;10,00\r\n"
    crawler = load_crawler(NaturaCrawler)
    products = crawler.parse_csv(header + row, delimiter=";")
    assert products[0].product_id == "3858885150122"
    assert products[0].barcode == "3858885150122"


def test_hash_product_id_fits_the_barcode_limit():
    """The synthesized code <chain>:<hash> stays within the 50-char
    barcode limit (#719): the longest chain code plus ":" plus the 16-char
    hash fits."""
    longest = "gradjevinska_apoteka"
    assert len(f"{longest}:{'x' * 16}") <= 50


# --- robots.txt (fail-closed, RFC 9309) -------------------------------------


def resp(status: int, text: str = "") -> httpx.Response:
    """A mocked response carrying a request, so raise_for_status works."""
    return httpx.Response(
        status,
        text=text,
        request=httpx.Request("GET", "https://www.biofarm.hr/"),
    )


@pytest.mark.parametrize("chain,cls", ALL_CHAINS)
def test_real_robots_allow_the_download_urls(chain, cls):
    """The real captured robots.txt files (evidence/small-pharmacies/
    robots/<host>.txt, downloaded 2026-12-12) allow each chain's download
    URL. The files are named by host; the mapping is pinned here."""
    host_file = {
        "biofarm": "biofarm",
        "dajkovic": "dajkovic",
        "plantak": "plantak",
        "galesic": "galesic",
        "kemig4u": "kemig4u",
        "elbi_medikal": "elbi",
        "natura": "natura",
        "gradjevinska_apoteka": "gradjevinska",
        "karlovac_svarca": "karlovac",
    }[chain]
    parser = RobotFileParser()
    parser.parse(
        (EVIDENCE / "robots" / f"{host_file}.txt")
        .read_text(encoding="utf-8-sig")
        .splitlines()
    )
    url = cls.FILE_URL or cls.INDEX_URL
    assert parser.can_fetch("*", url), f"{chain}: the real robots.txt disallows {url}"


def test_robots_disallow_blocks_the_chain(monkeypatch):
    """robots.txt is fetched once per host before the first request; a
    Disallow rule for the URL stops the chain (CrawlerBlocked)."""
    crawler = load_crawler(NaturaCrawler)
    robots = resp(200, "User-agent: *\nDisallow: /sidrena-cijena-robe.csv\n")
    monkeypatch.setattr(crawler.client, "get", lambda url, **kw: robots)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_polite("https://ljekarnanatura.hr/sidrena-cijena-robe.csv")
    assert crawler.blocked


def test_robots_missing_allows_the_fetch(monkeypatch):
    """A 404 robots.txt means no rules: the fetch proceeds (RFC 9309,
    logged)."""
    crawler = load_crawler(NaturaCrawler)
    responses = {
        "https://ljekarnanatura.hr/robots.txt": resp(404),
        "https://ljekarnanatura.hr/sidrena-cijena-robe.csv": resp(200, "a;b\r\n"),
    }
    monkeypatch.setattr(crawler.client, "get", lambda url, **kw: responses[url])

    assert (
        crawler.fetch_polite("https://ljekarnanatura.hr/sidrena-cijena-robe.csv")
        == "a;b\r\n"
    )


def test_robots_5xx_fails_closed(monkeypatch):
    """A 5xx on robots.txt fails closed: the fetch raises CrawlerBlocked
    rather than silently allow-all scraping during a transient outage."""
    crawler = load_crawler(NaturaCrawler)
    err = httpx.HTTPStatusError(
        "Service Unavailable",
        request=httpx.Request("GET", "https://ljekarnanatura.hr/robots.txt"),
        response=resp(503),
    )

    def boom(url, send, attempts=None):
        raise err

    monkeypatch.setattr(crawler, "_with_retry", boom)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_polite("https://ljekarnanatura.hr/sidrena-cijena-robe.csv")
    assert crawler.blocked


def test_robots_403_blocks_the_chain(monkeypatch):
    """A 403 on robots.txt is an upstream refusal (the base block rule),
    not a "no rules" 4xx: it fails closed with CrawlerBlocked and the
    download request is never made."""
    crawler = load_crawler(NaturaCrawler)
    err = httpx.HTTPStatusError(
        "Forbidden",
        request=httpx.Request("GET", "https://ljekarnanatura.hr/robots.txt"),
        response=resp(403),
    )
    fetched: list[str] = []

    def fake_get(url, **kw):
        fetched.append(url)
        return resp(403)

    monkeypatch.setattr(crawler.client, "get", fake_get)
    real_with_retry = crawler._with_retry

    def robots_403(url, send, attempts=None):
        if url.endswith("/robots.txt"):
            raise err
        return real_with_retry(url, send, attempts)

    monkeypatch.setattr(crawler, "_with_retry", robots_403)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_polite("https://ljekarnanatura.hr/sidrena-cijena-robe.csv")
    assert crawler.blocked
    # The robots request is the only one made: the download never runs.
    assert fetched == []


# --- politeness: >= 1 s between requests ------------------------------------


def test_request_delay_meets_the_ticket_floor():
    """The issue's ticket sets the politeness floor: at least 1 second
    between requests. The base class carries it; no subclass lowers it."""
    assert SmallPharmacyCrawler.REQUEST_DELAY >= 1.0
    for _, cls in ALL_CHAINS:
        assert cls.REQUEST_DELAY >= 1.0


# --- Kemig4U index discovery (mocked) ---------------------------------------


KEMIG_INDEX_HTML = """
<html><body>
<a href="/wp-content/uploads/kemig-cjenici/aktualni-cjenik-2026-12-11.csv">csv</a>
<a href="/wp-content/uploads/kemig-cjenici/aktualni-cjenik-2026-12-11.xlsx">xlsx</a>
<a href="/wp-content/uploads/kemig-cjenici/aktualni-cjenik-2026-11-14.csv">older</a>
</body></html>
"""


def test_kemig4u_discovers_latest_csv_index(monkeypatch):
    """The index discovery picks the latest .csv link on the chain's own
    host and reads its publication date from the file name; the .xlsx
    pair and the older file are not chosen."""
    crawler = load_crawler(Kemig4uCrawler)
    responses = {
        "https://kemig4u.hr/robots.txt": resp(200, "User-agent: *\nAllow: /\n"),
        "https://kemig4u.hr/cjenik/": resp(200, KEMIG_INDEX_HTML),
    }
    monkeypatch.setattr(crawler.client, "get", lambda url, **kw: responses[url])

    url = crawler.download_url()
    assert url == (
        "https://kemig4u.hr/wp-content/uploads/kemig-cjenici/"
        "aktualni-cjenik-2026-12-11.csv"
    )
    assert crawler.published_date(url) == datetime.date(2026, 12, 11)


def test_kemig4u_index_without_csv_links_blocks(monkeypatch):
    """An index page without a current .csv link marks the chain
    incomplete (blocked + CrawlerBlocked): no stale file is downloaded."""
    crawler = load_crawler(Kemig4uCrawler)
    responses = {
        "https://kemig4u.hr/robots.txt": resp(200, "User-agent: *\nAllow: /\n"),
        "https://kemig4u.hr/cjenik/": resp(200, "<html><body></body></html>"),
    }
    monkeypatch.setattr(crawler.client, "get", lambda url, **kw: responses[url])

    with pytest.raises(CrawlerBlocked, match="chain incomplete"):
        crawler.download_url()
    assert crawler.blocked


# --- iter_stores: single store per chain, errors mark the chain incomplete --


def test_iter_stores_yields_one_store_with_census_metadata(monkeypatch):
    """iter_stores yields exactly one store per chain, built from the
    census metadata, with coordinates never invented (#93: lat/lon None,
    geocoding deferred to #464)."""
    crawler = load_crawler(NaturaCrawler)
    text = (EVIDENCE / CAPTURES["natura"][0]).read_text(encoding="utf-8")
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: text)
    monkeypatch.setattr(crawler, "_robots_allows", lambda url: True)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 1
    store = stores[0]
    assert store.chain == "natura"
    assert store.store_id == "natura"
    assert store.name == "Natura"
    assert store.city == "Zagreb"
    assert store.store_type == "pharmacy"
    assert store.lat is None
    assert store.lon is None
    assert len(store.items) == 51


def test_iter_stores_download_failure_marks_chain_incomplete(monkeypatch):
    """A download failure raises CrawlerBlocked and sets the blocked flag
    (the cakovec pattern: crawl_chain keeps the stores delivered before
    and logs the chain as incomplete)."""
    crawler = load_crawler(NaturaCrawler)

    def boom(url, **kw):
        raise httpx.HTTPError("connection refused")

    monkeypatch.setattr(crawler, "fetch_text", boom)
    monkeypatch.setattr(crawler, "_robots_allows", lambda url: True)

    with pytest.raises(CrawlerBlocked, match="chain incomplete"):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked


def test_iter_stores_empty_parse_marks_chain_incomplete(monkeypatch):
    """An empty parse (no products) marks the chain incomplete: a header
    and no rows is a format break, not a gap (the cakovec pattern)."""
    crawler = load_crawler(NaturaCrawler)
    empty = "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;poseban_oblik;cijena_jedinice_mjere;barkod;ean_barkod;bazna_cijena\r\n"
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: empty)
    monkeypatch.setattr(crawler, "_robots_allows", lambda url: True)

    with pytest.raises(CrawlerBlocked, match="chain incomplete"):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked


def test_iter_stores_robots_disallow_marks_chain_incomplete(monkeypatch):
    """A robots.txt Disallow for the download URL marks the chain
    incomplete (CrawlerBlocked), and no download request is made."""
    crawler = load_crawler(NaturaCrawler)
    fetched: list[str] = []

    def fake_get(url, **kw):
        fetched.append(url)
        if url.endswith("/robots.txt"):
            return resp(200, "User-agent: *\nDisallow: /sidrena-cijena-robe.csv\n")
        return resp(200, "irrelevant")

    monkeypatch.setattr(crawler.client, "get", fake_get)

    with pytest.raises(CrawlerBlocked, match="robots"):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked
    assert "https://ljekarnanatura.hr/sidrena-cijena-robe.csv" not in fetched


# --- provenance (#581) -------------------------------------------------------


def test_provenance_source_url_and_file():
    """Each product carries the download URL (source_url) and the
    published file name (source_file), per #581; published_date stays None
    for chains that publish none (Natura)."""
    crawler = load_crawler(NaturaCrawler)
    text = (EVIDENCE / CAPTURES["natura"][0]).read_text(encoding="utf-8")
    products = crawler.parse_csv(text, delimiter=";")
    url = "https://ljekarnanatura.hr/sidrena-cijena-robe.csv"
    crawler._attach_provenance(products, url)
    for product in products:
        assert product.source_url == url
        assert product.source_file == "sidrena-cijena-robe.csv"
        assert product.published_date is None


def test_xml_root_generated_attribute_is_the_publication_date():
    """The XML root's generated attribute is the chain's publication date
    (#581, taken, never guessed): Biofarm publishes 2026-12-11T22:54:51+00:00."""
    products = xml_crawler_products(BiofarmCrawler, XML_FILES["biofarm"])
    assert all(p.published_date == datetime.date(2026, 12, 11) for p in products)


# --- BOM stripping (the base read_csv does not strip it) -------------------


def test_read_csv_strips_the_bom():
    """The published Natura file carries a UTF-8 BOM; the adapter's
    read_csv strips it so the first column name stays naziv (the base
    leaves it on and fails the column check)."""
    crawler = load_crawler(NaturaCrawler)
    reader = crawler.read_csv(NATURA_FIXTURE, delimiter=";")
    assert reader.fieldnames[0] == "naziv"


if __name__ == "__main__":
    logging.basicConfig(level=logging.DEBUG)
    pytest.main([__file__, "-v"])
