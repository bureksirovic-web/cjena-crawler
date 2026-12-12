"""Tests for the Ljekarne Skupnjak adapter (necesrazbojnice-crawler#445).

Parser tests run against the real published sample saved as
evidence/skupnjak/sample.csv: the header and first rows of the census
2 KB range fetch of 2026-12-11 from
https://ljekarne-skupnjak.hr/cjenici/download/
23839935210_LJEKARNE-SKUPNJAK-PJ-02_VARAZDIN-ZAGREBACKA-13_2_ROBA_001_
20261211_0702.CSV (the first two rows verbatim from the saved sample;
the third row completed from the same fetch's full head recorded in the
census verify.json — real values, nothing invented). The file is
semicolon-delimited with CRLF line endings, like the published CSV.

This rig cannot resolve ljekarne-skupnjak.hr (no DNS), so the live
index page could not be saved; the network paths are mocked against
synthetic index pages whose hrefs use the verified download-URL shape.
No test touches the network.
"""

import datetime
import logging
import runpy
import warnings
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.base import BaseCrawler, CrawlerBlocked
from crawler.store.skupnjak import SkupnjakCrawler

FIXTURE = Path(__file__).resolve().parents[1] / "evidence" / "skupnjak" / "sample.csv"

# The real download URL verified by the census on 2026-12-11.
PJ02_URL = (
    "https://ljekarne-skupnjak.hr/cjenici/download/"
    "23839935210_LJEKARNE-SKUPNJAK-PJ-02_VARAZDIN-ZAGREBACKA-13_2_"
    "ROBA_001_20261211_0702.CSV"
)

# Parser-test scaffolding in the verified filename shape: the census lane
# recorded three daily CSVs on /cjenici (Varaždin, Supila, Šemovec); only
# the PJ-02 name above was verified byte for byte.
PJ01_URL = (
    "https://ljekarne-skupnjak.hr/cjenici/download/"
    "23839935210_LJEKARNE-SKUPNJAK_PJ-01_FRANA-SUPILA-50_2_"
    "ROBA_001_20261211_0702.CSV"
)
PJ03_URL = (
    "https://ljekarne-skupnjak.hr/cjenici/download/"
    "23839935210_LJEKARNE-SKUPNJAK_PJ-03_SEMOVEC_2_"
    "ROBA_001_20261211_0703.CSV"
)


@pytest.fixture(scope="module")
def crawler():
    return SkupnjakCrawler()


def index_html(*hrefs, texts=None):
    """A synthetic /cjenici page listing the given hrefs."""
    texts = texts or {}
    items = "".join(
        f'<li><a href="{href}">{texts.get(href, "Preuzmi")}</a></li>' for href in hrefs
    )
    return f"<html><body><h1>CJENICI ZA PREUZIMANJE</h1><ul>{items}</ul></body></html>"


# --- the guide's required parse test ------------------------------------


def test_real_csv_preserves_prices_and_identifiers(crawler):
    """The real sample rows parse to exactly the guide's expected values:
    publisher sifra identifiers keep their leading zeros, prices and
    anchor prices are the published dot-decimal values, rows without a
    barcode get the synthesized chain code, and the row with a published
    EAN-13 keeps it."""
    text = FIXTURE.read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 3
    assert [(p.product_id, p.price, p.anchor_price, p.barcode) for p in products] == [
        ("0006083", Decimal("22.16"), Decimal("22.16"), "skupnjak:0006083"),
        ("0006084", Decimal("28.80"), Decimal("28.80"), "skupnjak:0006084"),
        ("1106332", Decimal("95.00"), Decimal("95.00"), "3837000155761"),
    ]


def test_real_csv_names_and_published_fields(crawler):
    text = FIXTURE.read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    assert [p.product for p in products] == [
        "ABAN FOT 28X15MG ALPHA MEDICAL",
        "ABAN FOT 28X20MG ALPHA MEDICAL",
        "ABASAGLAR KWIKPEN 100 IU/ML 10 X 3ML LIL",
    ]
    # No unit price, availability or anchor reference date is published;
    # the base fallback sets unit_price = price, and neither availability
    # nor a date is guessed.
    assert all(p.unit_price == p.price for p in products)
    assert all(p.available is None for p in products)
    assert all(p.anchor_price_date is None for p in products)
    assert all(p.special_price is None for p in products)


# --- class constants -----------------------------------------------------


def test_chain_and_urls():
    assert SkupnjakCrawler.CHAIN == "skupnjak"
    assert SkupnjakCrawler.BASE_URL == "https://ljekarne-skupnjak.hr"
    assert SkupnjakCrawler.INDEX_URL == "https://ljekarne-skupnjak.hr/cjenici"


def test_politeness_and_chain_id_settings():
    # Polite to the retailer: at least two seconds between requests.
    assert SkupnjakCrawler.REQUEST_DELAY == 2.0
    # Pharmacy-internal identifiers in the barcode column export as the
    # chain SKU when there is no valid GTIN (base.py support, #416).
    assert SkupnjakCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True


# --- row filters ---------------------------------------------------------


def test_missing_price_header_is_rejected(crawler):
    """A file without the price header is a format break, not a silent
    parse: the required-column check abandons it."""
    text = "naziv;sifra;barkod\nA;1;3837000155761\n"
    with pytest.raises(ValueError, match="Missing required column"):
        crawler.parse_csv(text, delimiter=";")


def test_zero_and_negative_price_rows_are_skipped(crawler):
    assert not crawler.keep_row({"maloprodajna_cijena": "0.00"})
    assert not crawler.keep_row({"maloprodajna_cijena": "0"})
    assert not crawler.keep_row({"maloprodajna_cijena": "-1.50"})
    assert crawler.keep_row({"maloprodajna_cijena": "3.50"})


def test_missing_or_malformed_price_is_rejected(crawler, caplog):
    """A missing or malformed price is rejected with a warning, never
    emitted as a product without a valid price."""
    with caplog.at_level(logging.WARNING, logger="crawler.store.skupnjak"):
        assert not crawler.keep_row({"maloprodajna_cijena": ""})
        assert not crawler.keep_row({"maloprodajna_cijena": None})
        assert not crawler.keep_row({"maloprodajna_cijena": "abc"})
    warned = [
        r.getMessage() for r in caplog.records if "no valid price" in r.getMessage()
    ]
    assert len(warned) == 3


# --- barcode preference --------------------------------------------------


def test_ean_barkod_preferred_over_barkod(crawler):
    """The barcode rule needs values, but the base spec matches on column
    presence: a populated ean_barkod wins over barkod (istarske pattern).
    Here barkod is a 6-digit in-store code (not a valid GTIN), so reading
    it would synthesize; the EAN must be preferred."""
    header = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;"
        "bazna_cijena"
    )
    row = "Sintetika Pref;99901;;;kom;3.50;NE;;123456;3837000155761;2.80"
    products = crawler.parse_csv(header + "\n" + row + "\n", delimiter=";")
    assert len(products) == 1
    assert products[0].barcode == "3837000155761"


def test_invalid_gtin_barcode_exports_chain_sku(crawler):
    """With USE_CHAIN_ID_FOR_INVALID_GTIN, a barcode that is not a valid
    EAN-8/12/13/14 is replaced by the synthesized chain code."""
    header = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;"
        "bazna_cijena"
    )
    row = "Sintetika Internal;99902;;;kom;3.50;NE;;123456;;2.80"
    products = crawler.parse_csv(header + "\n" + row + "\n", delimiter=";")
    assert len(products) == 1
    assert products[0].barcode == "skupnjak:99902"


# --- sale flag -----------------------------------------------------------


def test_sale_flag_maps_exactly(crawler):
    """poseban_oblik_prodaje (the chain's exact spelling) maps to the
    special-price flag: a DA row stores the price as the special price,
    keeping the neutral state unless a reference contradicts it (#37)."""
    header = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;"
        "bazna_cijena"
    )
    sale = "Sintetika Sale;99903;;;kom;3.50;DA;;9900000000523;2.80"
    regular = "Sintetika Regular;99904;;;kom;4.50;NE;;9900000000530;3.80"
    products = crawler.parse_csv(
        header + "\n" + sale + "\n" + regular + "\n", delimiter=";"
    )
    assert len(products) == 2
    assert products[0].special_price == Decimal("3.50")
    assert products[1].special_price is None


# --- index page parsing --------------------------------------------------


def test_index_page_yields_current_branch_file():
    """The verified download link yields one store with the publisher PJ
    identifier as its ID; coordinates are never invented (#93)."""
    crawler = SkupnjakCrawler()
    entries = crawler.get_index_page(index_html(PJ02_URL), datetime.date(2026, 12, 12))
    assert len(entries) == 1
    url, store, published = entries[0]
    assert url == PJ02_URL
    assert published == datetime.date(2026, 12, 11)
    assert store.chain == "skupnjak"
    assert store.store_id == "PJ-02"
    assert store.store_type == "pharmacy"
    assert store.lat is None
    assert store.lon is None


def test_index_page_rejects_foreign_hosts():
    """Only links resolving to EXACTLY ljekarne-skupnjak.hr over HTTPS
    are accepted: a foreign host, a subdomain, or plain HTTP on the right
    host are all skipped (cakovec Luna pattern)."""
    crawler = SkupnjakCrawler()
    foreign = PJ02_URL.replace("https://ljekarne-skupnjak.hr", "https://evil.example")
    subdomain = PJ02_URL.replace(
        "https://ljekarne-skupnjak.hr", "https://www.ljekarne-skupnjak.hr"
    )
    insecure = PJ02_URL.replace("https://", "http://")
    with pytest.raises(ValueError):
        crawler.get_index_page(
            index_html(foreign, subdomain, insecure), datetime.date(2026, 12, 12)
        )


def test_index_page_rejects_stale_dates():
    """A file dated more than MAX_STALE_DAYS before the requested date
    is a leftover link, not the current list. The boundary: 2 days after
    publication is accepted, 3 days is rejected."""
    crawler = SkupnjakCrawler()
    stale = PJ02_URL.replace("20261211_0702", "20261201_0702")
    # 11 days after publication: stale, nothing left -> ValueError.
    with pytest.raises(ValueError):
        crawler.get_index_page(index_html(stale), datetime.date(2026, 12, 12))
    # 2 days after publication: within MAX_STALE_DAYS, accepted.
    entries = crawler.get_index_page(index_html(stale), datetime.date(2026, 12, 3))
    assert len(entries) == 1
    # 3 days after: stale, the index has nothing left -> ValueError.
    with pytest.raises(ValueError):
        crawler.get_index_page(index_html(stale), datetime.date(2026, 12, 4))


def test_index_page_deduplicates_branch_files():
    """Two files for the same PJ branch: the newest timestamp wins."""
    crawler = SkupnjakCrawler()
    older = PJ02_URL.replace("20261211_0702", "20261210_0702")
    entries = crawler.get_index_page(
        index_html(older, PJ02_URL), datetime.date(2026, 12, 12)
    )
    assert len(entries) == 1
    assert entries[0][0] == PJ02_URL


def test_index_page_rejects_non_roba_and_undated_links():
    """Only dated ROBA goods files are read: the services list ("Usluge")
    and links without a date stamp are skipped."""
    crawler = SkupnjakCrawler()
    usluge = (
        "https://ljekarne-skupnjak.hr/cjenici/download/"
        "23839935210_LJEKARNE-SKUPNJAK-PJ-02_USLUGE_20261211_0702.CSV"
    )
    undated = (
        "https://ljekarne-skupnjak.hr/cjenici/download/"
        "23839935210_LJEKARNE-SKUPNJAK-PJ-02_ROBA.CSV"
    )
    with pytest.raises(ValueError):
        crawler.get_index_page(index_html(usluge, undated), datetime.date(2026, 12, 12))
    entries = crawler.get_index_page(
        index_html(usluge, undated, PJ02_URL), datetime.date(2026, 12, 12)
    )
    assert len(entries) == 1


def test_index_page_store_name_from_link_text():
    """The branch name comes from the link text when the page carries
    one; without text the store falls back to the PJ identifier."""
    crawler = SkupnjakCrawler()
    entries = crawler.get_index_page(
        index_html(PJ02_URL, texts={PJ02_URL: "Ljekarna Varaždin"}),
        datetime.date(2026, 12, 12),
    )
    assert entries[0][1].name == "Ljekarna Varaždin"
    # An anchor with no text falls back to the chain name + PJ identifier.
    entries = crawler.get_index_page(
        index_html(PJ02_URL, texts={PJ02_URL: ""}), datetime.date(2026, 12, 12)
    )
    assert entries[0][1].name == "Ljekarne Skupnjak PJ-02"


# --- iter_stores (network mocked at fetch_text) --------------------------


def robots_ok():
    return "User-agent: *\nDisallow: /private\n"


def test_iter_stores_yields_parsed_stores(monkeypatch):
    crawler = SkupnjakCrawler()
    csv_text = FIXTURE.read_text(encoding="utf-8-sig")
    pages = {
        "https://ljekarne-skupnjak.hr/robots.txt": robots_ok(),
        SkupnjakCrawler.INDEX_URL: index_html(PJ02_URL),
        PJ02_URL: csv_text,
    }

    def fake_fetch(url, **kwargs):
        if url not in pages:
            raise OSError(f"unexpected URL requested: {url}")
        return pages[url]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 1
    store = stores[0]
    assert store.store_id == "PJ-02"
    assert len(store.items) == 3
    # Per-price provenance: the file's publication date and URL, and the
    # file name, are recorded — never guessed (#581).
    assert all(p.published_date == datetime.date(2026, 12, 11) for p in store.items)
    assert all(p.source_url == PJ02_URL for p in store.items)
    assert all(
        p.source_file
        == "23839935210_LJEKARNE-SKUPNJAK-PJ-02_VARAZDIN-ZAGREBACKA-13_2_ROBA_001_20261211_0702.CSV"
        for p in store.items
    )


def test_robots_disallow_blocks_chain(monkeypatch):
    crawler = SkupnjakCrawler()
    pages = {
        "https://ljekarne-skupnjak.hr/robots.txt": "User-agent: *\nDisallow: /\n",
        SkupnjakCrawler.INDEX_URL: index_html(PJ02_URL),
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_robots_missing_allows_all(monkeypatch):
    """A robots.txt that cannot be fetched publishes no rules: the crawl
    proceeds (the files are public downloads)."""
    crawler = SkupnjakCrawler()
    csv_text = FIXTURE.read_text(encoding="utf-8-sig")

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            raise OSError("no robots.txt")
        if url == SkupnjakCrawler.INDEX_URL:
            return index_html(PJ02_URL)
        if url == PJ02_URL:
            return csv_text
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 1


def test_robots_fetch_failure_is_retryable(monkeypatch):
    """Issue #481 (S2 robustness): a failed robots.txt fetch must not lock
    out later runs. The first run proceeds without rules (the site was
    unreachable) and leaves the loaded flag unset; the second run on the
    same instance re-attempts robots.txt and must honour a Disallow rule
    that appeared in the meantime — not proceed unchecked (the vukovic
    pattern from PR #477, "Luna r1")."""
    crawler = SkupnjakCrawler()
    robots_url = "https://ljekarne-skupnjak.hr/robots.txt"
    pages = {
        SkupnjakCrawler.INDEX_URL: index_html(PJ02_URL),
        PJ02_URL: FIXTURE.read_text(encoding="utf-8-sig"),
    }

    attempts = []

    def fake_fetch(url, **kwargs):
        if url == robots_url:
            attempts.append(url)
            if len(attempts) == 1:
                raise OSError("connection refused")
            return "User-agent: *\nDisallow: /\n"
        return pages[url]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    day = datetime.date(2026, 12, 12)

    stores = list(crawler.iter_stores(day))
    assert len(stores) == 1
    assert crawler.blocked is False
    assert crawler._robots_loaded is False
    assert crawler._robots is None
    assert attempts == [robots_url]

    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(day))

    assert crawler.blocked is True
    assert crawler._robots_loaded is True
    assert crawler._robots is not None
    assert attempts == [robots_url, robots_url]


def test_failed_branch_download_marks_chain_incomplete(monkeypatch):
    crawler = SkupnjakCrawler()
    pages = {
        "https://ljekarne-skupnjak.hr/robots.txt": robots_ok(),
        SkupnjakCrawler.INDEX_URL: index_html(PJ02_URL),
    }

    def fake_fetch(url, **kwargs):
        if url == PJ02_URL:
            raise OSError("download failed")
        return pages[url]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_malformed_branch_csv_marks_chain_incomplete(monkeypatch):
    crawler = SkupnjakCrawler()
    pages = {
        "https://ljekarne-skupnjak.hr/robots.txt": robots_ok(),
        SkupnjakCrawler.INDEX_URL: index_html(PJ02_URL),
        PJ02_URL: "naziv;sifra\nA;1\n",  # missing required columns
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_index_without_recognized_links_marks_chain_incomplete(monkeypatch):
    crawler = SkupnjakCrawler()
    pages = {
        "https://ljekarne-skupnjak.hr/robots.txt": robots_ok(),
        SkupnjakCrawler.INDEX_URL: "<html><body></body></html>",
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_get_all_products_returns_list(monkeypatch):
    crawler = SkupnjakCrawler()
    csv_text = FIXTURE.read_text(encoding="utf-8-sig")
    pages = {
        "https://ljekarne-skupnjak.hr/robots.txt": robots_ok(),
        SkupnjakCrawler.INDEX_URL: index_html(PJ02_URL),
        PJ02_URL: csv_text,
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
        runpy.run_module("crawler.store.skupnjak", run_name="__main__")
    captured = capsys.readouterr()
    assert "Chain incomplete" in captured.out
    assert "No products" not in captured.out
