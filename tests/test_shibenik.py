"""Tests for the Ljekarna Šibenik adapter (necesrazbojnice-crawler#435).

Parser tests run against the real published sample saved as
evidence/shibenik-435/centrala-sample.csv: the Centrala goods file
(https://ljekarna-sibenik.hr/cijene/50335865361_CENTRALA_S-RADICA-4J-
SIBENIK-20000-SIBENIK_001_ROBA_001_20261211_0700.CSV), saved byte for
byte on 2026-12-12 — UTF-8 without BOM, CRLF, ";" delimited, 13,685
data rows. The live index page (https://ljekarna-sibenik.hr/cjenici/,
captured 2026-12-12) is saved as evidence/shibenik-435/index.html and
its robots.txt as evidence/shibenik-435/robots.txt; the network paths
in the iter_stores tests are mocked against fetch_text. No test
touches the network.

The chain publishes eight physical branches (Baldekin, Centrala,
Pirovac, Primošten, Skradin, Tisno, Varoš, Vodice). Only the dated
_ROBA_ goods files are read; the _USLUGA_ service files, the XML
links and the old-format (undated-stamp) files are skipped. Per issue
#435: eight branches only (never fabricate a ninth), the Centrala
postcode is 22000 despite the file name carrying 20000, and
coordinates/geocoding plus the first staging load are deferred to
#464 (rule #93: a coordinate is never invented).
"""

import datetime
import logging
import runpy
import warnings
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.base import BaseCrawler, CrawlerBlocked
from crawler.store.shibenik import SibenikCrawler

FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "evidence"
    / "shibenik-435"
    / "centrala-sample.csv"
)
INDEX_FIXTURE = (
    Path(__file__).resolve().parents[1] / "evidence" / "shibenik-435" / "index.html"
)
ROBOTS_FIXTURE = (
    Path(__file__).resolve().parents[1] / "evidence" / "shibenik-435" / "robots.txt"
)

# A live goods URL of the chain, measured on the index page 2026-12-12.
CENTRALA_URL = (
    "https://ljekarna-sibenik.hr/cijene/50335865361_CENTRALA_S-RADICA-4J-"
    "SIBENIK-20000-SIBENIK_001_ROBA_001_20261211_0700.CSV"
)

# The ticket's required parse fixture, verbatim: the published header
# and one data row of the Centrala file (row C028246, captured
# 2026-12-12). The row carries a brand, an empty quantity and unit,
# empty barkod/ean_barkod (the barcode must fall back to the chain
# SKU), the sale flag empty, and the price equal to the anchor price.
PINNED_CSV = (
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;"
    "bazna_cijena\r\n"
    "ABATIXENT FILM TBL 60 X 2,5 MG;C028246;SANDOZ RX;;;30.86;;;;;30.86\r\n"
)

HEADER = (
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;"
    "bazna_cijena\r\n"
)


@pytest.fixture(scope="module")
def crawler():
    return SibenikCrawler()


def index_html(*hrefs):
    return (
        "<html><body><ul>"
        + "".join(f'<li><a href="{h}">CSV</a></li>' for h in hrefs)
        + "</ul></body></html>"
    )


def robots_ok():
    return "User-agent: *\nDisallow: /wp-admin/\nAllow: /wp-admin/admin-ajax.php\n"


# --- the ticket's required parse test ------------------------------------


def test_centrala_sample():
    """The ticket's verbatim row parses to one product: the name, the
    chain SKU as product_id, the brand, the price as both regular and
    anchor price, the chain-SKU barcode fallback (the row carries no
    barcode), and no special price."""
    products = SibenikCrawler().parse_csv(PINNED_CSV, delimiter=";")
    assert len(products) == 1
    item = products[0]
    assert item.product == "ABATIXENT FILM TBL 60 X 2,5 MG"
    assert item.product_id == "C028246"
    assert item.brand == "SANDOZ RX"
    assert item.price == Decimal("30.86")
    assert item.anchor_price == Decimal("30.86")
    assert item.unit_price == Decimal("30.86")
    # Empty barkod and ean_barkod: the barcode falls back to the chain
    # SKU (synthesize_chain_code), never invented from anything else.
    assert item.barcode == "shibenik:C028246"
    assert item.special_price is None
    assert item.category == ""


def test_real_fixture_parses_every_row():
    """The real Centrala file parses end to end: 13,685 data rows of
    which 5 carry a 0.00 price and are skipped (not for sale), leaving
    13,680 products with unique chain SKUs."""
    products = SibenikCrawler().parse_csv(
        FIXTURE.read_text(encoding="utf-8-sig"), delimiter=";"
    )
    assert len(products) == 13_680
    ids = [p.product_id for p in products]
    assert len(set(ids)) == len(ids)
    # The five 0.00 rows are dropped by keep_row, never emitted.
    assert all(p.price > 0 for p in products)


# --- registration ----------------------------------------------------------


def test_registered_everywhere():
    """The chain is registered in every registry (the registry test
    pattern): CRAWLERS, CHAIN_CATEGORIES and CHAIN_DISPLAY_NAMES."""
    from crawler.crawl import CRAWLERS
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert CRAWLERS["shibenik"] is SibenikCrawler
    assert SibenikCrawler.CHAIN == "shibenik"
    assert CHAIN_CATEGORIES["shibenik"] == "pharmacy"
    assert CHAIN_DISPLAY_NAMES["shibenik"] == "Ljekarna Šibenik"


# --- chain constants -------------------------------------------------------


def test_chain_and_urls():
    assert SibenikCrawler.CHAIN == "shibenik"
    assert SibenikCrawler.BASE_URL == "https://ljekarna-sibenik.hr"
    # The index is the /cjenici/ WordPress page; the price files live
    # under /cijene/ (one letter apart). /cijene/ as a directory is 403.
    assert SibenikCrawler.INDEX_URL == "https://ljekarna-sibenik.hr/cjenici/"
    assert SibenikCrawler.ALLOWED_HOSTS == {"ljekarna-sibenik.hr"}


def test_politeness_and_chain_id_settings():
    # The ticket requires at least one second between requests.
    assert SibenikCrawler.REQUEST_DELAY >= 1.0
    # Pharmacy-internal identifiers may land in the barcode column;
    # when there is no valid GTIN there, export the chain SKU (#416).
    assert SibenikCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True


# --- row parsing -----------------------------------------------------------


def test_missing_price_header_is_rejected(crawler):
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv("naziv;sifra\nA;1\n", delimiter=";")


def test_zero_and_negative_price_rows_are_skipped(crawler):
    csv = HEADER + "A;1;;;;1.00;;;;;\nB;2;;;;0.00;;;;;\nC;3;;;;-1.00;;;;;\n"
    products = crawler.parse_csv(csv, delimiter=";")
    assert [p.product_id for p in products] == ["1"]


def test_missing_or_malformed_price_is_rejected(crawler, caplog):
    csv = HEADER + "A;1;;;;abc;;;;;\n"
    with caplog.at_level(logging.WARNING):
        products = crawler.parse_csv(csv, delimiter=";")
    assert products == []
    assert "no valid price" in caplog.text


def test_ean_barkod_preferred_over_barkod(crawler):
    # A row where barkod is an invalid internal code and ean_barkod is
    # a valid GTIN: the EAN wins (measured on the live file: 57 rows
    # differ this way, e.g. barkod "9355A" vs ean "3837000026603").
    csv = HEADER + "A;1;;;;1.00;;;9355A;3837000026603;\n"
    products = crawler.parse_csv(csv, delimiter=";")
    assert products[0].barcode == "3837000026603"


def test_invalid_gtin_barcode_exports_chain_sku(crawler):
    csv = HEADER + "A;SKU9;;;;1.00;;;9355A;;\n"
    products = crawler.parse_csv(csv, delimiter=";")
    assert products[0].barcode == "shibenik:SKU9"


def test_valid_gtin_barcode_passes_through(crawler):
    csv = HEADER + "A;1;;;;1.00;;;3837000026603;;\n"
    products = crawler.parse_csv(csv, delimiter=";")
    assert products[0].barcode == "3837000026603"


def test_sale_flag_maps_exactly(crawler):
    # "poseban_oblik_prodaje" is the chain's spelling (the Čakovec
    # files spell it "posebni_oblik_prodaje"); "da" arms the sale
    # branch, "ne" and empty stay neutral.
    csv = HEADER + "A;1;;;;1.00;da;;;;;\nB;2;;;;2.00;ne;;;;;\nC;3;;;;3.00;;;;;\n"
    products = crawler.parse_csv(csv, delimiter=";")
    by_id = {p.product_id: p for p in products}
    assert by_id["1"].special_price == Decimal("1.00")
    assert by_id["2"].special_price is None
    assert by_id["3"].special_price is None


# --- index page ------------------------------------------------------------


def test_index_page_yields_current_branch_file(crawler):
    entries = crawler.get_index_page(
        index_html(CENTRALA_URL), datetime.date(2026, 12, 12)
    )
    assert len(entries) == 1
    url, store, published = entries[0]
    assert url == CENTRALA_URL
    assert published == datetime.date(2026, 12, 11)
    assert store.chain == "shibenik"
    assert store.store_id == "001"


def test_index_page_rejects_foreign_hosts(crawler):
    hrefs = [
        "https://evil.example.org/cijene/50335865361_CENTRALA_x-SIBENIK_001_ROBA_001_20261211_0700.CSV",
        "https://ljekarna-sibenik.hr.evil.example.org/cijene/50335865361_CENTRALA_x-SIBENIK_001_ROBA_001_20261211_0700.CSV",
        "http://ljekarna-sibenik.hr/cijene/50335865361_CENTRALA_x-SIBENIK_001_ROBA_001_20261211_0700.CSV",
    ]
    with pytest.raises(ValueError, match="No Ljekarna Šibenik goods file"):
        crawler.get_index_page(index_html(*hrefs), datetime.date(2026, 12, 12))


def test_index_page_rejects_userinfo_and_nondefault_port(crawler):
    # Luna FIX round 2 (PR #493): the host and scheme checks alone let a
    # link like https://ljekarna-sibenik.hr:8443/... through, so the
    # crawler would connect to an unexpected service on the chain's own
    # host. Userinfo and any port other than the default HTTPS port
    # (443/None) are rejected; :443 stays accepted.
    bad = [
        "https://ljekarna-sibenik.hr:8443/cijene/50335865361_CENTRALA_x-SIBENIK_001_ROBA_001_20261211_0700.CSV",
        "https://user@ljekarna-sibenik.hr/cijene/50335865361_CENTRALA_x-SIBENIK_001_ROBA_001_20261211_0700.CSV",
        "https://user:pass@ljekarna-sibenik.hr:8443/cijene/50335865361_CENTRALA_x-SIBENIK_001_ROBA_001_20261211_0700.CSV",
        "https://ljekarna-sibenik.hr:abc/cijene/50335865361_CENTRALA_x-SIBENIK_001_ROBA_001_20261211_0700.CSV",
    ]
    with pytest.raises(ValueError, match="No Ljekarna Šibenik goods file"):
        crawler.get_index_page(index_html(*bad), datetime.date(2026, 12, 12))
    # The default HTTPS port and no port at all stay accepted (distinct
    # stems so per-branch dedup keeps both).
    good = [
        "https://ljekarna-sibenik.hr:443/cijene/50335865361_CENTRALA_x-SIBENIK_001_ROBA_001_20261211_0700.CSV",
        "https://ljekarna-sibenik.hr/cijene/50335865361_BALDEKIN_y-SIBENIK_008_ROBA_002_20261211_0700.CSV",
    ]
    rows = crawler.get_index_page(index_html(*good), datetime.date(2026, 12, 12))
    assert len(rows) == 2


def test_index_page_rejects_stale_dates(crawler):
    stale = (
        "https://ljekarna-sibenik.hr/cijene/50335865361_CENTRALA_x-SIBENIK_001_"
        "ROBA_001_20261201_0700.CSV"
    )
    with pytest.raises(ValueError, match="No Ljekarna Šibenik goods file"):
        crawler.get_index_page(index_html(stale), datetime.date(2026, 12, 12))


def test_index_page_rejects_future_dates(crawler):
    future = (
        "https://ljekarna-sibenik.hr/cijene/50335865361_CENTRALA_x-SIBENIK_001_"
        "ROBA_001_20261220_0700.CSV"
    )
    with pytest.raises(ValueError, match="No Ljekarna Šibenik goods file"):
        crawler.get_index_page(index_html(future), datetime.date(2026, 12, 12))


def test_index_page_deduplicates_branch_files(crawler):
    newer = CENTRALA_URL.replace("_ROBA_001_", "_ROBA_002_")
    entries = crawler.get_index_page(
        index_html(CENTRALA_URL, newer), datetime.date(2026, 12, 12)
    )
    assert len(entries) == 1
    assert entries[0][0] == newer


def test_index_page_skips_usluga_old_format_and_xml(crawler):
    hrefs = [
        # _USLUGA_ service file: not a goods price list.
        "https://ljekarna-sibenik.hr/cijene/50335865361_CENTRALA_x-SIBENIK_001_USLUGA_001_20261211_0700.CSV",
        # Old-format file: no _ROBA_ stamp.
        "https://ljekarna-sibenik.hr/cijene/50335865361_CENTRALA_x-SIBENIK_001_20261211T070000.CSV",
        # XML link.
        "https://ljekarna-sibenik.hr/cijene/50335865361_CENTRALA_x-SIBENIK_001_ROBA_001_20261211_0700.XML",
        # Cookie-consent host seen on the live page.
        "https://cookiedatabase.org/cijene/50335865361_CENTRALA_x-SIBENIK_001_ROBA_001_20261211_0700.CSV",
    ]
    with pytest.raises(ValueError, match="No Ljekarna Šibenik goods file"):
        crawler.get_index_page(index_html(*hrefs), datetime.date(2026, 12, 12))


def test_index_page_accepts_uppercase_csv_extension(crawler):
    # The live links carry an uppercase ".CSV" extension.
    entries = crawler.get_index_page(
        index_html(CENTRALA_URL), datetime.date(2026, 12, 12)
    )
    assert len(entries) == 1


def test_real_index_page_fixture(crawler):
    """The captured live index page yields exactly the eight branch
    goods files of the newest date, one per branch."""
    entries = crawler.get_index_page(
        INDEX_FIXTURE.read_text(encoding="utf-8"), datetime.date(2026, 12, 12)
    )
    assert len(entries) == 8
    store_ids = sorted(store.store_id for _url, store, _d in entries)
    assert store_ids == ["001", "002", "003", "004", "006", "008", "009", "012"]
    # Every entry is a ROBA goods file on the verified host.
    for url, store, published in entries:
        assert url.startswith("https://ljekarna-sibenik.hr/cijene/")
        assert "_ROBA_" in url
        assert published == datetime.date(2026, 12, 11)


# --- store construction ----------------------------------------------------


def test_make_store_branches(crawler):
    """All eight published stems parse to the correct street, postcode
    and city; coordinates stay None (#93, geocoding deferred to
    #464); the Centrala postcode is 22000 despite the file name
    carrying 20000 (issue #435 decision)."""
    expected = {
        "BALDEKIN_S-RADICA-56A-SIBENIK-22000-SIBENIK_008": (
            "Ljekarna Baldekin",
            "008",
            "S-RADICA-56A",
            "22000",
            "SIBENIK",
        ),
        "CENTRALA_S-RADICA-4J-SIBENIK-20000-SIBENIK_001": (
            "Ljekarna Centrala",
            "001",
            "S-RADICA-4J",
            "22000",
            "SIBENIK",
        ),
        "PIROVAC_TRG-DOMOVINSKOG-RATA-17-PIROVAC_009": (
            "Ljekarna Pirovac",
            "009",
            "TRG-DOMOVINSKOG-RATA-17",
            "",
            "PIROVAC",
        ),
        "PRIMOSTEN_GRGURA-NINSKOG-22-PRIMOSTEN_006": (
            "Ljekarna Primošten",
            "006",
            "GRGURA-NINSKOG-22",
            "",
            "PRIMOSTEN",
        ),
        "SKRADIN_OBALA-BANA-SUBICA-2-SKRADIN_003": (
            "Ljekarna Skradin",
            "003",
            "OBALA-BANA-SUBICA-2",
            "",
            "SKRADIN",
        ),
        "TISNO_ISTOCNA-GOMILICA-3A-TISNO_004": (
            "Ljekarna Tisno",
            "004",
            "ISTOCNA-GOMILICA-3A",
            "",
            "TISNO",
        ),
        "VAROS_K-ZVONIMIRA-40-22000-SIBENIK_002": (
            "Ljekarna Varoš",
            "002",
            "K-ZVONIMIRA-40",
            "22000",
            "SIBENIK",
        ),
        "VODICE_ULICA-ROCA-PAVE-6-VODICE_012": (
            "Ljekarna Vodice",
            "012",
            "ULICA-ROCA-PAVE-6",
            "",
            "VODICE",
        ),
    }
    for stem, (name, store_id, street, zipcode, city) in expected.items():
        store = crawler._make_store(stem)
        assert store is not None, stem
        assert store.name == name
        assert store.store_id == store_id
        assert store.street_address == street
        assert store.zipcode == zipcode
        assert store.city == city
        assert store.chain == "shibenik"
        assert store.store_type == "pharmacy"
        # No coordinate is ever invented (#93).
        assert store.lat is None
        assert store.lon is None


def test_make_store_rejects_stem_without_branch_code(crawler):
    assert crawler._make_store("SIBENIK") is None


# --- robots ---------------------------------------------------------------


def test_real_robots_fixture_rules(monkeypatch):
    """The captured robots.txt disallows /wp-admin/ only; the goods
    paths are allowed."""
    crawler = SibenikCrawler()
    monkeypatch.setattr(
        crawler,
        "fetch_text",
        lambda url, **kw: ROBOTS_FIXTURE.read_text(encoding="utf-8"),
    )
    crawler._ensure_robots()
    assert crawler._robots_allow("https://ljekarna-sibenik.hr/cijene/") is True
    assert (
        crawler._robots_allow("https://ljekarna-sibenik.hr/wp-admin/admin.php") is False
    )
    assert (
        crawler._robots_allow("https://ljekarna-sibenik.hr/imunify-bot-check") is False
    )


def test_robots_disallow_blocks_chain(monkeypatch):
    crawler = SibenikCrawler()
    pages = {
        "https://ljekarna-sibenik.hr/robots.txt": "User-agent: *\nDisallow: /\n",
        SibenikCrawler.INDEX_URL: index_html(CENTRALA_URL),
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_robots_missing_allows_all(monkeypatch):
    """A robots.txt that cannot be fetched publishes no rules: the
    crawl proceeds (the files are public downloads)."""
    crawler = SibenikCrawler()

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            raise OSError("no robots.txt")
        if url == SibenikCrawler.INDEX_URL:
            return index_html(CENTRALA_URL)
        if url == CENTRALA_URL:
            return PINNED_CSV
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 1


def test_robots_fetch_failure_is_retryable(monkeypatch):
    """Luna r1 for #435 (the vukovic pattern, PR #477): a transient
    robots.txt fetch failure must not lock out later runs on the same
    instance. The "loaded" flag is only set after a successful fetch and
    parse, so the next _ensure_robots call re-attempts the fetch instead
    of proceeding fail-open forever on a cached failure."""
    crawler = SibenikCrawler()
    attempts = []

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            attempts.append(url)
            if len(attempts) == 1:
                raise OSError("connection refused")  # transient failure
            return robots_ok()  # the retry succeeds
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    # First call: transient failure -> fail-open (no exception raised,
    # all requests proceed), but the flag stays False.
    crawler._ensure_robots()
    assert crawler._robots_loaded is False
    assert len(attempts) == 1

    # Second call: re-attempts the fetch; now it succeeds and loads.
    crawler._ensure_robots()
    assert len(attempts) == 2
    assert crawler._robots_loaded is True


# --- iter_stores -----------------------------------------------------------


def test_iter_stores_yields_parsed_stores(monkeypatch):
    crawler = SibenikCrawler()
    pages = {
        "https://ljekarna-sibenik.hr/robots.txt": robots_ok(),
        SibenikCrawler.INDEX_URL: index_html(CENTRALA_URL),
        CENTRALA_URL: PINNED_CSV,
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 1
    store = stores[0]
    assert store.chain == "shibenik"
    assert store.store_id == "001"
    assert len(store.items) == 1
    # Per-price provenance (#581): stated by the index/file name.
    item = store.items[0]
    assert item.published_date == datetime.date(2026, 12, 11)
    assert item.source_url == CENTRALA_URL
    assert (
        item.source_file
        == "50335865361_CENTRALA_S-RADICA-4J-SIBENIK-20000-SIBENIK_001_ROBA_001_20261211_0700.CSV"
    )


def test_failed_branch_download_marks_chain_incomplete(monkeypatch):
    crawler = SibenikCrawler()
    pages = {
        "https://ljekarna-sibenik.hr/robots.txt": robots_ok(),
        SibenikCrawler.INDEX_URL: index_html(CENTRALA_URL),
    }

    def fake_fetch(url, **kwargs):
        if url == CENTRALA_URL:
            raise OSError("download failed")
        return pages[url]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_malformed_branch_csv_marks_chain_incomplete(monkeypatch):
    crawler = SibenikCrawler()
    pages = {
        "https://ljekarna-sibenik.hr/robots.txt": robots_ok(),
        SibenikCrawler.INDEX_URL: index_html(CENTRALA_URL),
        CENTRALA_URL: "naziv;sifra\nA;1\n",  # missing required columns
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_empty_branch_csv_marks_chain_incomplete(monkeypatch):
    """A file that parses to zero products is a format break, not a
    normal gap: the chain is marked incomplete (issue #435)."""
    crawler = SibenikCrawler()
    pages = {
        "https://ljekarna-sibenik.hr/robots.txt": robots_ok(),
        SibenikCrawler.INDEX_URL: index_html(CENTRALA_URL),
        CENTRALA_URL: HEADER,  # header only
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_index_without_recognized_links_marks_chain_incomplete(monkeypatch):
    crawler = SibenikCrawler()
    pages = {
        "https://ljekarna-sibenik.hr/robots.txt": robots_ok(),
        SibenikCrawler.INDEX_URL: "<html><body></body></html>",
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_get_all_products_returns_list(monkeypatch):
    crawler = SibenikCrawler()
    pages = {
        "https://ljekarna-sibenik.hr/robots.txt": robots_ok(),
        SibenikCrawler.INDEX_URL: index_html(CENTRALA_URL),
        CENTRALA_URL: PINNED_CSV,
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    stores = crawler.get_all_products(datetime.date(2026, 12, 12))
    assert isinstance(stores, list)
    assert len(stores) == 1


def test_example_runner_reports_incomplete_chain_without_crashing(monkeypatch, capsys):
    """The __main__ block reports an incomplete chain instead of
    crashing or claiming success (cakovec pattern)."""
    monkeypatch.setattr(
        BaseCrawler,
        "fetch_text",
        lambda self, url, **kw: "<html><body></body></html>",
    )
    # runpy warns that the module is already imported (this test module
    # imports it); re-executing it is exactly what we want here.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        runpy.run_module("crawler.store.shibenik", run_name="__main__")
    captured = capsys.readouterr()
    assert "Chain incomplete" in captured.out
    assert "No products" not in captured.out
