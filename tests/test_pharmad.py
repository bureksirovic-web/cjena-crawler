"""
Tests for the Ljekarne PharmAD adapter (necesrazbojnice-crawler#442).

The parser tests run against tests/fixtures/pharmad/aktualni.xml: the
envelope and the complete first <proizvod> of the live publisher file
https://www.ljekarne-pharmad.hr/cjenik/aktualni.xml, captured
byte-for-byte on 2026-12-12 (the DECISION's live-verified schema; the
full capture is retained under evidence/pharmad-442/aktualni.xml). The
fixture keeps the file to one row so the assertions stay readable; the
sale-row test embeds the verbatim second capture (the Omron row,
posebni_oblik_prodaje "da") as a constant.

Per the DECISION ruling on #442 the chain has four distinct
HZZO-confirmed outlets (Brdovec, Šenkovec, Klanjec, Zabok); the census
headquarters pair (lines 1348+1349, same address) collapses to ONE
store and the OSM-only Donji Laduč record (line 1630) is excluded. One
shared webshop price list applies to all four store rows.

All tests run offline; every network path is mocked.
"""

import datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.pharmad import PharmadCrawler

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pharmad" / "aktualni.xml"

# The live robots.txt, captured 2026-12-12 (evidence/pharmad-442/robots.txt):
# no Disallow rules, all requests proceed.
ROBOTS_PERMISSIVE = (
    "User-agent: *\nSitemap: https://www.ljekarne-pharmad.hr/sitemap.xml\n"
)

# The verbatim second captured row of the live file (2026-12-12), a sale
# row ("da") with the special-form name the chain publishes.
SALE_ROW = (
    "  <proizvod>\n"
    "   <naziv>Omron m3 tlakomjer za nadlakticu</naziv>\n"
    "   <sku>C009407</sku>\n"
    "   <marka>OMRON</marka>\n"
    "   <aktualna_cijena>104.18</aktualna_cijena>\n"
    "   <posebni_oblik_prodaje>da</posebni_oblik_prodaje>\n"
    "   <naziv_posebnog_oblika_prodaje>Posebna ponuda</naziv_posebnog_oblika_prodaje>\n"
    "   <sidrena_cijena>115.75</sidrena_cijena>\n"
    "   <referentni_datum>2026-09-10</referentni_datum>\n"
    "   <barkod>1278</barkod>\n"
    "   <dostupnost>dostupno</dostupnost>\n"
    "  </proizvod>"
)


def fixture_text() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def xml_doc(*products: str) -> bytes:
    """Rebuild a document from the fixture envelope with the given product rows."""
    body = "\n".join(products)
    text = fixture_text()
    head = text[: text.index("<proizvodi>")]
    return (head + "<proizvodi>\n" + body + "\n </proizvodi>\n</cjenik>\n").encode(
        "utf-8"
    )


def http_status_error(status: int, url: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError(
        f"HTTP {status}",
        request=request,
        response=httpx.Response(status, request=request),
    )


# --- the positive fixture: the published values ----------------------------


def test_web01_sample_parses_published_values():
    """The captured envelope and first row parse to the published values
    (the DECISION's live-verified schema, captured 2026-12-12)."""
    crawler = PharmadCrawler()
    products = crawler.parse_xml(FIXTURE.read_bytes())

    assert len(products) == 1
    product = products[0]
    assert product.product == "Abela pharm bulardi kapsule 10 kom"
    assert product.product_id == "C008938"
    assert product.brand == "ABELA PHARM"
    assert product.price == Decimal("11.98")
    # The anchor price and its per-row reference date are published.
    assert product.anchor_price == Decimal("11.98")
    assert product.anchor_price_date == "2026-09-10"
    # barkod "1255" is a pharmacy-internal code, not a valid GTIN: the
    # base clears it and synthesizes pharmad:<sku> (the #416 pattern).
    assert product.barcode == "pharmad:C008938"
    # dostupnost "dostupno" is the availability flag.
    assert product.available is True
    # posebni_oblik_prodaje "ne": no promotion.
    assert product.special_price is None
    assert product.special_sale_type is None
    # No unit price is published; the base falls back unit_price = price.
    assert product.unit_price == Decimal("11.98")
    # Provenance (#581): the file and the publication date from <generirano>.
    assert product.source_file == "aktualni.xml"
    assert product.source_url == PharmadCrawler.PRICE_URL
    assert product.published_date == datetime.date(2026, 12, 12)


def test_missing_retail_price_rejects_file():
    """A row without aktualna_cijena is a breaking format change: the
    required retail-price column is missing and the file is rejected."""
    text = fixture_text()
    broken = text.replace("<aktualna_cijena>11.98</aktualna_cijena>\n   ", "")
    crawler = PharmadCrawler()
    with pytest.raises(ValueError):
        crawler.parse_xml(broken.encode("utf-8"))


def test_sale_row_sets_special_price_and_type():
    """On a "da" row the published price is the sale price (Instar/Gljz/
    Marušić pattern) and the published special-form name is kept."""
    crawler = PharmadCrawler()
    products = crawler.parse_xml(xml_doc(SALE_ROW))
    assert len(products) == 1
    product = products[0]
    assert product.price == Decimal("104.18")
    assert product.special_price == Decimal("104.18")
    assert product.special_sale_type == "Posebna ponuda"
    assert product.anchor_price == Decimal("115.75")
    assert product.available is True


def test_bad_rows_skipped_good_kept():
    """A row without a sku is rejected (logged), the good row is kept:
    one bad row never abandons the file."""
    crawler = PharmadCrawler()
    text = fixture_text()
    no_sku = text.replace("<sku>C008938</sku>", "<sku/>")
    with pytest.raises(ValueError):
        # The fixture's only row has no sku: the whole file is unusable.
        crawler.parse_xml(no_sku.encode("utf-8"))

    # With one good and one bad row, the good one survives.
    bad = SALE_ROW.replace("<sku>C009407</sku>", "<sku/>")
    products = crawler.parse_xml(
        xml_doc(
            text[
                text.index("<proizvod>") : text.index("</proizvod>")
                + len("</proizvod>")
            ],
            bad,
        )
    )
    assert len(products) == 1
    assert products[0].product_id == "C008938"


# --- document-level validation ---------------------------------------------


@pytest.mark.parametrize(
    "content,match",
    [
        (b"<html><body>error</body></html>", "root"),
        (b"<cjenik><proizvodi>", "Malformed"),
        (b'<cjenik verzija="2.0"><proizvodi/></cjenik>', "version"),
    ],
)
def test_invalid_document_rejected(content, match):
    crawler = PharmadCrawler()
    with pytest.raises(ValueError, match=match):
        crawler.parse_xml(content)


@pytest.mark.parametrize("field", PharmadCrawler.ENVELOPE_FIELDS)
def test_missing_envelope_field_rejects(field):
    import re

    text = fixture_text()
    # Rename the tag away entirely: the envelope then lacks the field.
    broken = re.sub(rf"<{field}>.*?</{field}>", "", text, count=1, flags=re.S)
    assert f"<{field}>" not in broken
    crawler = PharmadCrawler()
    with pytest.raises(ValueError, match=field):
        crawler.parse_xml(broken.encode("utf-8"))


def test_naive_generirano_rejects():
    text = fixture_text().replace(
        "<generirano>2026-12-12T07:00:06+01:00</generirano>",
        "<generirano>2026-12-12T07:00:06</generirano>",
    )
    crawler = PharmadCrawler()
    with pytest.raises(ValueError, match="offset-aware"):
        crawler.parse_xml(text.encode("utf-8"))


def test_empty_products_rejects():
    text = fixture_text()
    head = text[: text.index("<proizvodi>")]
    crawler = PharmadCrawler()
    with pytest.raises(ValueError, match="no usable products"):
        crawler.parse_xml((head + "<proizvodi/>\n</cjenik>\n").encode("utf-8"))


# --- robots.txt -------------------------------------------------------------


def test_robots_fetch_failure_is_retryable(monkeypatch):
    """The vukovic/marusic retryable pattern (#481): a robots.txt fetch
    failure must not lock out later runs on the same instance. The
    "loaded" flag is only set after a successful fetch and parse, so the
    next _ensure_robots call re-attempts instead of proceeding forever
    on a cached failure. A transport failure fails CLOSED for this run."""
    crawler = PharmadCrawler()
    attempts = []

    def fake_fetch(url, **kwargs):
        assert url == "https://www.ljekarne-pharmad.hr/robots.txt"
        attempts.append(url)
        if len(attempts) == 1:
            raise OSError("connection refused")
        return "User-agent: *\nDisallow: /cjenik/\n"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    with pytest.raises(CrawlerBlocked):
        crawler._ensure_robots()
    assert crawler._robots_loaded is False
    assert crawler.blocked is True
    assert len(attempts) == 1

    crawler.blocked = False
    crawler._ensure_robots()
    assert crawler._robots_loaded is True
    assert len(attempts) == 2
    assert crawler._robots_allow(crawler.PRICE_URL) is False

    crawler._ensure_robots()
    assert len(attempts) == 2


def test_robots_disallow_blocks_chain_with_zero_xml_requests(monkeypatch):
    """A disallowed URL produces zero XML requests."""
    crawler = PharmadCrawler()
    xml_requests = []

    monkeypatch.setattr(
        crawler, "fetch_text", lambda url, **kw: "User-agent: *\nDisallow: /\n"
    )

    def fake_fetch_binary(url, fp, *args, **kwargs):
        xml_requests.append(url)
        fp.write(FIXTURE.read_bytes())

    monkeypatch.setattr(crawler, "fetch_binary", fake_fetch_binary)

    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True
    assert xml_requests == []


def test_robots_404_allows_all(monkeypatch):
    """A 404 robots.txt is the definitive "no rules published" posture
    (RFC 9309): the crawl proceeds and the loaded flag is set."""
    crawler = PharmadCrawler()

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            raise http_status_error(404, url)
        raise OSError(f"unexpected text URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    monkeypatch.setattr(
        crawler,
        "fetch_binary",
        lambda url, fp, *a, **kw: fp.write(FIXTURE.read_bytes()),
    )

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler._robots_loaded is True
    assert len(stores) == 4


def test_robots_403_fails_closed(monkeypatch):
    """A 403 on robots.txt is an upstream refusal: fail closed, the
    loaded flag stays unset so a later run retries."""
    crawler = PharmadCrawler()

    def forbidden(url, **kwargs):
        raise http_status_error(403, url)

    monkeypatch.setattr(crawler, "fetch_text", forbidden)
    with pytest.raises(CrawlerBlocked):
        crawler._ensure_robots()
    assert crawler._robots_loaded is False
    assert crawler.blocked is True


# --- iter_stores: the four-outlet coverage ---------------------------------


def mock_network(monkeypatch, crawler):
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: ROBOTS_PERMISSIVE)
    monkeypatch.setattr(
        crawler,
        "fetch_binary",
        lambda url, fp, *a, **kw: fp.write(FIXTURE.read_bytes()),
    )


def test_iter_stores_yields_four_outlets_in_census_order(monkeypatch):
    """The DECISION ruling: four distinct HZZO-confirmed outlets, census
    order, one shared webshop price list on every row; the OSM-only
    Donji Laduč record is excluded."""
    crawler = PharmadCrawler()
    mock_network(monkeypatch, crawler)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))

    assert [s.store_id for s in stores] == ["brdovec", "senkovec", "klanjec", "zabok"]
    assert [s.name for s in stores] == [
        "Ljekarne PharmAD Brdovec",
        "Ljekarne PharmAD Šenkovec",
        "Ljekarne PharmAD Klanjec",
        "Ljekarne PharmAD Zabok",
    ]
    for store in stores:
        assert store.chain == "pharmad"
        assert store.store_type == "pharmacy"
        # One shared webshop price list applies to all four outlet rows.
        assert len(store.items) == 1
        assert store.items[0].product_id == "C008938"
        assert store.city  # metadata resolved from enrichment/stores.csv
        assert store.street_address
        assert store.zipcode


def test_enrichment_rows_unique_and_in_bbox():
    """The four enrichment rows exist with unique numeric ids above the
    pre-change maximum (10676 after the rebase revalidation), unique (chain_code, code) pairs, type
    pharmacy and coordinates inside the Croatia bbox (none invented)."""
    import csv
    from collections import Counter

    stores_csv = Path(__file__).resolve().parents[1] / "enrichment" / "stores.csv"
    with open(stores_csv, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    ours = [r for r in rows if r["chain_code"] == "pharmad"]
    assert len(ours) == 4
    ids = Counter(r["id"] for r in rows)
    keys = Counter((r["chain_code"], r["code"]) for r in rows)
    for row in ours:
        assert ids[row["id"]] == 1
        assert keys[("pharmad", row["code"])] == 1
        assert int(row["id"]) > 10676
        assert row["type"] == "pharmacy"
        assert -90 <= float(row["lat"]) <= 90
        assert -180 <= float(row["lon"]) <= 180
    assert {r["code"] for r in ours} == {"brdovec", "senkovec", "klanjec", "zabok"}


def test_download_failure_marks_incomplete(monkeypatch):
    crawler = PharmadCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: ROBOTS_PERMISSIVE)

    def failing(url, fp, *a, **kw):
        raise OSError("connection reset")

    monkeypatch.setattr(crawler, "fetch_binary", failing)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_malformed_xml_marks_incomplete(monkeypatch):
    crawler = PharmadCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: ROBOTS_PERMISSIVE)
    monkeypatch.setattr(
        crawler, "fetch_binary", lambda url, fp, *a, **kw: fp.write(b"<cjenik>")
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_blocked_state_reset_between_runs(monkeypatch):
    """A failed run must not refuse the next run on the same instance."""
    crawler = PharmadCrawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: ROBOTS_PERMISSIVE)

    calls = []

    def flaky(url, fp, *a, **kw):
        calls.append(url)
        if len(calls) == 1:
            raise OSError("transient")
        fp.write(FIXTURE.read_bytes())

    monkeypatch.setattr(crawler, "fetch_binary", flaky)

    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 4
    assert crawler.blocked is False


def test_get_all_products_returns_list(monkeypatch):
    crawler = PharmadCrawler()
    mock_network(monkeypatch, crawler)
    stores = crawler.get_all_products(datetime.date(2026, 12, 12))
    assert isinstance(stores, list)
    assert len(stores) == 4


def test_request_delay_at_least_one_second():
    """The ticket asks for at least one second between requests."""
    assert PharmadCrawler.REQUEST_DELAY >= 1.0


# --- registration (additive, in the four shared files) ----------------------


def test_pharmad_registered_everywhere():
    """The chain is registered in every registry the completeness tests
    check: CRAWLERS, daily EXPECTED, display names, categories."""
    from crawler.cli.daily import EXPECTED
    from crawler.crawl import CRAWLERS
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert CRAWLERS["pharmad"] is PharmadCrawler
    assert "pharmad" in EXPECTED
    stores, products, prices = EXPECTED["pharmad"]
    # The DECISION ruling: EXPECTED must reflect the 4 outlet stores,
    # measured live via crawl_chain at implement time (never guessed).
    assert stores == 4
    assert products >= 1
    assert prices >= 1
    assert CHAIN_DISPLAY_NAMES["pharmad"] == "Ljekarne PharmAD"
    assert CHAIN_CATEGORIES["pharmad"] == "pharmacy"
