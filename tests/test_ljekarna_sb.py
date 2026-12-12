"""Tests for the Ljekarna Sl. Brod adapter (necesrazbojnice-crawler#432).

The parser tests run offline: the network paths are mocked (including a
permissive robots.txt), no test touches the network.

Hard data rule: the fixture rows are immutable copies of real captured
values. The census sample (the saved capture at
~/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/verify/samples/
ljekarna-sb.hr.txt) ends midway through the closing PosebanOblikProdaje
tag of the first article; its published fields corroborate FIRST_ROW
verbatim, and the closing tags are completed for the fixture. The
remaining fixture rows are explicitly synthetic optional-field variants of
the captured row (the guide's second fixture), never invented prices.
tests/fixtures/ljekarna_sb/308-artikli-prefix.xml is a byte-exact prefix
of the live capture (2026-12-12, HTTP 200): the first five <Artikl> rows.
"""

import csv
import datetime
import logging
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from lxml import etree  # type: ignore

from crawler.cli.daily import EXPECTED
from crawler.crawl import CRAWLERS, crawl_chain
from crawler.store.base import CrawlerBlocked
from crawler.store.ljekarna_sb import LjekarnaSbCrawler
from service.chain_categories import CHAIN_CATEGORIES
from service.chain_names import CHAIN_DISPLAY_NAMES

WWW_ROBOTS_URL = "https://www.ljekarna-sb.hr/robots.txt"
XML_URL = LjekarnaSbCrawler.XML_URL

# --- fixture rows -----------------------------------------------------------

# The census-corroborated first row, captured verbatim from the live file
# (the census sample is a byte-exact prefix of it); the closing tags are
# completed because the saved capture ends midway through the closing
# PosebanOblikProdaje tag. No barcode tags: the SKU synthesizes.
FIRST_ROW = """<?xml version="1.0" encoding="UTF-8"?>
<Cjenik>
    <Artikl>
        <NazivArtikla>*Čepići za uši protiv buke a 4kom.-PiC-nema više</NazivArtikla>
        <SifraArtikla>0001176047</SifraArtikla>
        <Marka>PiC</Marka>
        <MaloprodajnaCijena>2.35</MaloprodajnaCijena>
        <PosebanOblikProdaje>Ne</PosebanOblikProdaje>
    </Artikl>
</Cjenik>""".encode("utf-8")

# The guide's second fixture: an explicitly synthetic optional-field variant
# of the captured row. The added fields are inserted before </Artikl>, and
# the captured PosebanOblikProdaje value changes from "Ne" to "Da".
FULL_ROW = """<?xml version="1.0" encoding="UTF-8"?>
<Cjenik>
    <Artikl>
        <NazivArtikla>*Čepići za uši protiv buke a 4kom.-PiC-nema više</NazivArtikla>
        <SifraArtikla>0001176047</SifraArtikla>
        <Marka>PiC</Marka>
        <JedinicaMjere>kom</JedinicaMjere>
        <MaloprodajnaCijena>2.35</MaloprodajnaCijena>
        <PosebanOblikProdaje>Da</PosebanOblikProdaje>
        <Barkod>4006381333931</Barkod>
        <EanBarkod>7622436156705</EanBarkod>
        <SidrenaCijena>2.80</SidrenaCijena>
        <DatumSidreneCijene>02.05.2025</DatumSidreneCijene>
    </Artikl>
</Cjenik>""".encode("utf-8")


def article(name: str, sifra: str, price: str, **tags: str) -> str:
    """A synthetic <Artikl> row with the captured name/sifra shape."""
    extra = "".join(f"<{k}>{v}</{k}>" for k, v in tags.items())
    return (
        "<Artikl>"
        f"<NazivArtikla>{name}</NazivArtikla>"
        f"<SifraArtikla>{sifra}</SifraArtikla>"
        f"<Marka>Test</Marka>"
        f"{extra}"
        f"<MaloprodajnaCijena>{price}</MaloprodajnaCijena>"
        "</Artikl>"
    )


def xml_doc(*rows: str) -> bytes:
    """Wrap <Artikl> rows in a minimal Cjenik document."""
    body = "\n".join(rows)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<Cjenik>\n' + body + "\n</Cjenik>\n"
    ).encode("utf-8")


def permissive_robots() -> str:
    return "User-agent: *\nDisallow:\n"


def make_crawler() -> LjekarnaSbCrawler:
    return LjekarnaSbCrawler()


def parse_one(crawler: LjekarnaSbCrawler, doc: bytes):
    return crawler.parse_xml(doc)[0]


def http_status_error(status: int, url: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError(
        f"HTTP {status}",
        request=request,
        response=httpx.Response(status, request=request),
    )


# --- the census-corroborated row and the parse rules ------------------------


def test_census_corroborated_first_row():
    crawler = make_crawler()
    items = crawler.parse_xml(FIRST_ROW)

    assert len(items) == 1
    item = items[0]
    assert item.product == "*Čepići za uši protiv buke a 4kom.-PiC-nema više"
    assert item.product_id == "0001176047"
    assert item.brand == "PiC"
    assert item.price == Decimal("2.35")
    assert item.unit_price == Decimal("2.35")
    assert item.barcode == "ljekarna_sb:0001176047"
    assert item.unit == ""
    assert item.quantity == ""
    assert item.category == ""
    assert item.special_price is None
    assert item.anchor_price is None
    assert item.anchor_price_date is None
    assert item.available is None


def test_optional_fields_variant():
    """The guide's second fixture: the unit is read, the valid EAN wins over
    the conflicting internal code, the Da flag makes the published price the
    special price, and the anchor price/date are read."""
    crawler = make_crawler()
    item = parse_one(crawler, FULL_ROW)
    assert item.unit == "kom"
    assert item.barcode == "7622436156705"
    assert item.price == item.special_price == Decimal("2.35")
    assert item.anchor_price == Decimal("2.80")
    assert item.anchor_price_date == "2025-05-02"


def test_rows_without_optional_unit_tag_parse_cleanly(caplog):
    """PR #505 Luna FIX (finding 2): the unit tag is row-optional — most goods
    carry none. A file whose rows lack JedinicaMjere must parse cleanly: every
    row parses, the unit stays empty, and the missing-optional-column notice is
    emitted ONCE per file (check_xml_columns inspects only the first element),
    never as a per-row flood, and never breaks the crawl."""
    crawler = make_crawler()
    rows = [
        article("X", "0001176047", "2.35"),
        article("Y", "0001176048", "3.10"),
        article("Z", "0001176049", "1.99"),
    ]
    with caplog.at_level(logging.WARNING):
        items = crawler.parse_xml(xml_doc(*rows))
    assert len(items) == 3
    assert all(item.unit == "" for item in items)
    # The notice is per FILE, not per row: one occurrence for three rows.
    notices = [
        r for r in caplog.records if "expected column(s) missing" in r.getMessage()
    ]
    assert len(notices) == 1
    assert "JedinicaMjere" in notices[0].getMessage()


def test_unit_price_mapped_from_combined_string():
    """A row WITH CijenaZaJedinicuMjere gets the numeric part mapped as
    unit_price (the published value is a combined "price unit" string, e.g.
    "689.40 €/L" — measured shape on 730 of 5,724 live rows); the unit
    itself stays read from JedinicaMjere (the Marušić pattern)."""
    crawler = make_crawler()
    row = article(
        "X",
        "0001176047",
        "34.47",
        JedinicaMjere="L",
        CijenaZaJedinicuMjere="689.40 €/L",
    )
    item = parse_one(crawler, xml_doc(row))
    assert item.unit_price == Decimal("689.40")
    assert item.unit == "L"
    assert item.price == Decimal("34.47")


def test_unit_price_absent_falls_back_to_price():
    """A row WITHOUT the tag keeps the base fallback: unit_price equals the
    retail price (unchanged behavior)."""
    crawler = make_crawler()
    row = article("X", "0001176047", "2.35")
    item = parse_one(crawler, xml_doc(row))
    assert item.unit_price == item.price == Decimal("2.35")

    # An empty tag behaves the same as an absent one.
    row = article("X", "0001176047", "2.35", CijenaZaJedinicuMjere="")
    item = parse_one(crawler, xml_doc(row))
    assert item.unit_price == item.price == Decimal("2.35")


def test_unit_price_embedded_unit_conflict_is_surfaced_not_resolved(caplog):
    """Contract rule 5 (docs/contracts/pack-unit-price.md): when the unit
    token embedded in CijenaZaJedinicuMjere disagrees with the row's
    JedinicaMjere, the conflict is logged — visible, never silently
    resolved — and neither published value is replaced: the number stays
    the chain's own per-unit figure and the unit stays as published.
    (Measured 2026-12-12 on the live file: all 730 rows carrying the tag
    agree with JedinicaMjere, so the check is dormant there.)"""
    crawler = make_crawler()
    row = article(
        "X",
        "0001176047",
        "34.47",
        JedinicaMjere="L",
        CijenaZaJedinicuMjere="28.89 €/kg",
    )
    with caplog.at_level(logging.WARNING):
        item = parse_one(crawler, xml_doc(row))
    # Neither published value is silently resolved.
    assert item.unit_price == Decimal("28.89")
    assert item.unit == "L"
    # The conflict is visible: both published tokens appear in the log.
    assert "kg" in caplog.text
    assert "L" in caplog.text

    # An agreeing row (case-insensitive: the live feed publishes both
    # "L" and "l") logs no conflict.
    caplog.clear()
    row = article(
        "X",
        "0001176047",
        "34.47",
        JedinicaMjere="l",
        CijenaZaJedinicuMjere="28.89 €/L",
    )
    with caplog.at_level(logging.WARNING):
        item = parse_one(crawler, xml_doc(row))
    assert item.unit_price == Decimal("28.89")
    assert item.unit == "l"
    assert "conflict" not in caplog.text.lower()


def test_unit_price_parsed_from_feed_not_retail_fallback():
    """PR #505 Luna FIX: the captured second row publishes the chain's own
    per-unit price "689.40 €/L" beside a 34.47 retail price (byte-exact
    live capture, 2026-12-12; the fixture prefix carries the tag).
    unit_price must be that figure, not the base retail fallback: a
    packaged row must not show its package price as the unit price
    (contract rule 2, docs/contracts/pack-unit-price.md)."""
    prefix = (
        Path(__file__).parent / "fixtures" / "ljekarna_sb" / "308-artikli-prefix.xml"
    ).read_bytes()
    crawler = make_crawler()
    items = crawler.parse_xml(prefix + b"</Cjenik>")
    item = items[1]  # the LERB Camelia row: JedinicaMjere "L", "689.40 €/L"
    assert item.price == Decimal("34.47")
    assert item.unit == "L"
    assert item.unit_price == Decimal("689.40")
    assert item.unit_price != item.price


def test_slash_strip_applies_only_to_unit_price():
    """PR #505 Luna FIX (finding 1): parse_price used to strip everything
    after "/" from EVERY price string, so an ordinary retail price written
    as a fraction ("1/2") was silently truncated to 1. MaloprodajnaCijena
    and SidrenaCijena now pass through to BaseCrawler.parse_price unchanged
    (the base has no fraction handling, so "1/2" parses to None — never the
    truncated 1). Only CijenaZaJedinicuMjere has its embedded unit stripped,
    and that happens in parse_xml_product, so the unit-price field still
    yields its numeric part."""
    crawler = make_crawler()
    # Finding 1: a fraction retail price is not truncated to its numerator.
    assert crawler.parse_price("1/2", required=False) is None
    # The unit-price field still yields the numeric part of its combined
    # "price unit" string (stripped in parse_xml_product, not parse_price).
    row = article(
        "X",
        "0001176047",
        "34.47",
        JedinicaMjere="L",
        CijenaZaJedinicuMjere="689.40 €/L",
    )
    item = parse_one(crawler, xml_doc(row))
    assert item.unit_price == Decimal("689.40")
    assert item.price == Decimal("34.47")


def test_unit_price_rewrite_is_numeric_only():
    """PR #505 Luna BLOCK (defensive hardening): the rewritten
    CijenaZaJedinicuMjere text must be the number ALONE. Today the base's
    €-stripping makes "689.40 €" parse correctly (measured 2026-12-12: all
    730 live "/" rows carry the € symbol, 0 lack it), but relying on the
    base's currency handling is fragile — the rewrite strips the currency
    marker (€ / EUR) itself, so the rewritten text is numeric-only
    regardless of the base's behaviour."""
    crawler = make_crawler()
    for currency in ("€", "EUR"):
        row = article(
            "X",
            "0001176047",
            "34.47",
            JedinicaMjere="L",
            CijenaZaJedinicuMjere=f"689.40 {currency}/L",
        )
        elem = etree.fromstring(xml_doc(row)).find("Artikl")
        item = crawler.parse_xml_product(elem)
        rewritten = elem.findtext("CijenaZaJedinicuMjere")
        assert rewritten == "689.40"
        assert currency not in rewritten
        # The parsed product is unchanged: the numeric part still lands.
        assert item.unit_price == Decimal("689.40")


def test_invalid_ean_falls_back_to_barkod():
    """An invalid/empty EanBarkod falls back to the published Barkod."""
    crawler = make_crawler()
    row = article("X", "0001176047", "2.35", Barkod="4006381333931", EanBarkod="")
    item = parse_one(crawler, xml_doc(row))
    assert item.barcode == "4006381333931"

    row = article("X", "0001176047", "2.35", Barkod="4006381333931", EanBarkod="12")
    item = parse_one(crawler, xml_doc(row))
    assert item.barcode == "4006381333931"


def test_internal_barcode_synthesizes_and_preserves_zeros():
    """A non-GTIN barcode exports the chain-prefixed SKU; leading zeros in
    SifraArtikla survive (issue #23)."""
    crawler = make_crawler()
    row = article("X", "0001176047", "2.35", Barkod="00000-17423093")
    item = parse_one(crawler, xml_doc(row))
    assert item.barcode == "ljekarna_sb:0001176047"

    row = article("X", "007", "1.00", EanBarkod="")
    item = parse_one(crawler, xml_doc(row))
    assert item.product_id == "007"
    assert item.barcode == "ljekarna_sb:007"


def test_missing_sku_rejects_row():
    """A row without SifraArtikla is rejected (no usable product identity),
    while a good row in the same file is kept."""
    crawler = make_crawler()
    good = article("X", "0001176047", "2.35")
    bad = "<Artikl><NazivArtikla>Y</NazivArtikla><MaloprodajnaCijena>2.35</MaloprodajnaCijena></Artikl>"
    items = crawler.parse_xml(xml_doc(good, bad))
    assert len(items) == 1
    assert items[0].product_id == "0001176047"


def test_file_without_any_sifra_is_a_format_break():
    """A file where no row carries SifraArtikla lacks a required tag: the
    document is abandoned, not parsed as one column."""
    crawler = make_crawler()
    row = "<Artikl><NazivArtikla>Y</NazivArtikla><MaloprodajnaCijena>2.35</MaloprodajnaCijena></Artikl>"
    with pytest.raises(ValueError):
        crawler.parse_xml(xml_doc(row))


def test_invalid_prices_rejected():
    """Blank, zero, negative and garbage retail prices reject the row."""
    crawler = make_crawler()
    for price in ("", "0.00", "-1.50", "abc"):
        row = article("X", "0001176047", price)
        assert crawler.parse_xml(xml_doc(row)) == [], price


def test_zero_anchor_clears_date():
    """A zero anchor price clears its date (base rule)."""
    crawler = make_crawler()
    row = article(
        "X", "0001176047", "2.35", SidrenaCijena="0.00", DatumSidreneCijene="02.05.2025"
    )
    item = parse_one(crawler, xml_doc(row))
    assert item.anchor_price is None
    assert item.anchor_price_date is None


def test_invalid_anchor_date_yields_none():
    """An unparsable anchor date yields None, never a guessed date."""
    crawler = make_crawler()
    row = article(
        "X", "0001176047", "2.35", SidrenaCijena="2.80", DatumSidreneCijene="31.02.2025"
    )
    item = parse_one(crawler, xml_doc(row))
    assert item.anchor_price == Decimal("2.80")
    assert item.anchor_price_date is None


def test_sale_flag_ne_leaves_special_unset():
    """A Ne row is not a promotion (the captured row's flag)."""
    crawler = make_crawler()
    item = parse_one(crawler, FIRST_ROW)
    assert item.special_price is None


# --- document-level failures -------------------------------------------------


def test_wrong_root_raises():
    crawler = make_crawler()
    with pytest.raises(ValueError):
        crawler.parse_xml(b"<PriceList><Artikl/></PriceList>")


def test_truncated_xml_raises():
    crawler = make_crawler()
    with pytest.raises((ValueError, etree.XMLSyntaxError)):
        crawler.parse_xml(b"<Cjenik><Artikl><NazivArtikla>x")


def test_html_with_http_200_rejected():
    """A 200 body that is not the catalogue must not yield zero products
    silently."""
    crawler = make_crawler()
    with pytest.raises(ValueError):
        crawler.parse_xml(b"<html><body>no products</body></html>")


def test_empty_cjenik_blocked(monkeypatch):
    crawler = make_crawler()
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: permissive_robots())

    def fake_binary(url, fp, **kwargs):
        fp.write(b"<Cjenik/>")

    monkeypatch.setattr(crawler, "fetch_binary", fake_binary)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_all_invalid_rows_blocked(monkeypatch):
    crawler = make_crawler()
    rows = [article("X", "0001176047", "0.00"), article("Y", "0001176048", "-1")]
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: permissive_robots())

    def fake_binary(url, fp, **kwargs):
        fp.write(xml_doc(*rows))

    monkeypatch.setattr(crawler, "fetch_binary", fake_binary)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_one_bad_row_beside_good_is_skipped():
    crawler = make_crawler()
    good = article("X", "0001176047", "2.35")
    bad = article("Y", "0001176048", "0.00")
    items = crawler.parse_xml(xml_doc(bad, good))
    assert len(items) == 1
    assert items[0].product_id == "0001176047"


# --- robots.txt -------------------------------------------------------------


def test_robots_failure_is_retried_on_next_run(monkeypatch):
    """A transient robots failure blocks this run but stays retryable: the
    loaded flag is set only after a successful fetch, so the next run
    re-attempts (the Vuković/Luna pattern, made strict)."""
    crawler = make_crawler()
    calls = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise OSError("simulated robots fetch failure")
        return "User-agent: *\nAllow: /\n"

    def fake_binary(url, fp, **kwargs):
        calls.append(url)
        fp.write(FIRST_ROW)

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    monkeypatch.setattr(crawler, "fetch_binary", fake_binary)
    robots_url = f"{crawler.SITE_URL}/robots.txt"

    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True
    assert crawler._robots_loaded is False
    assert calls == [robots_url]

    # Second run on the same instance: robots.txt is re-attempted.
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is False
    assert crawler._robots_loaded is True
    assert calls == [robots_url, robots_url, crawler.XML_URL]
    assert len(stores) == 10


def test_robots_disallow_prevents_xml_fetch(monkeypatch):
    """An explicit Disallow on the catalogue path blocks before the binary
    request."""
    crawler = make_crawler()
    calls = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        return "User-agent: *\nDisallow: /cjenici/\n"

    def fake_binary(url, fp, **kwargs):
        calls.append(url)
        fp.write(FIRST_ROW)

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    monkeypatch.setattr(crawler, "fetch_binary", fake_binary)

    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True
    assert calls == [WWW_ROBOTS_URL]


def test_robots_403_fails_closed(monkeypatch):
    """A 403 on robots.txt is a refusal: the run fails closed, the flag
    stays unset."""
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        raise http_status_error(403, url)

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True
    assert crawler._robots_loaded is False


def test_robots_404_no_rules_proceeds(monkeypatch):
    """A definitive 404 means no published rules: the run proceeds."""
    crawler = make_crawler()
    calls = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        raise http_status_error(404, url)

    def fake_binary(url, fp, **kwargs):
        calls.append(url)
        fp.write(FIRST_ROW)

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    monkeypatch.setattr(crawler, "fetch_binary", fake_binary)

    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is False
    assert crawler._robots_loaded is True
    assert calls == [WWW_ROBOTS_URL, XML_URL]
    assert len(stores) == 10


def test_robots_crawl_delay_respected(monkeypatch):
    """A published Crawl-delay longer than the base pacing is respected."""
    crawler = make_crawler()
    monkeypatch.setattr(
        crawler,
        "fetch_text",
        lambda url, **kw: "User-agent: *\nDisallow:\nCrawl-delay: 5\n",
    )
    crawler._ensure_robots()
    assert crawler.REQUEST_DELAY == 5
    # The class constant stays the floor for other instances.
    assert LjekarnaSbCrawler.REQUEST_DELAY == 1.0


def test_request_spacing_constant():
    assert LjekarnaSbCrawler.REQUEST_DELAY >= 1.0
    assert LjekarnaSbCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True
    assert LjekarnaSbCrawler.ANCHOR_PRICE_DATE is None
    assert LjekarnaSbCrawler.BRANCH_ORDER == tuple(f"{i:02d}" for i in range(1, 11))
    # The WAF 403s httpx's default UA; the client must send the browser UA.
    assert make_crawler().client.headers["user-agent"] == LjekarnaSbCrawler.USER_AGENT


# --- streaming: one shared download, ten outlets ----------------------------


def mock_all(monkeypatch, xml_bytes: bytes, robots_text: str | None = None):
    """Class-level HTTP mocks: permissive robots + the given XML body."""
    calls = []
    robots_text = robots_text if robots_text is not None else permissive_robots()

    def fake_fetch_text(self, url, **kwargs):
        calls.append(url)
        if url == WWW_ROBOTS_URL:
            return robots_text
        raise AssertionError(f"unexpected text fetch: {url}")

    def fake_fetch_binary(self, url, fp, **kwargs):
        calls.append(url)
        fp.write(xml_bytes)

    monkeypatch.setattr(LjekarnaSbCrawler, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(LjekarnaSbCrawler, "fetch_binary", fake_fetch_binary)
    return calls


def test_single_download_ten_stores(monkeypatch):
    """One robots fetch + one shared XML fetch; ten stores carry the same
    validated catalogue with provenance and no guessed publication date."""
    calls = mock_all(monkeypatch, FIRST_ROW)
    crawler = make_crawler()
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))

    assert calls == [WWW_ROBOTS_URL, XML_URL]
    assert len(stores) == 10
    assert [s.store_id for s in stores] == list(LjekarnaSbCrawler.BRANCH_ORDER)
    assert all(len(s.items) == 1 for s in stores)
    # The same shared products, not ten copies of the parse.
    assert all(s.items[0] is stores[0].items[0] for s in stores)
    assert all(s.store_type == "pharmacy" for s in stores)
    for s in stores:
        p = s.items[0]
        assert p.source_file == "308-artikli.xml"
        assert p.source_url == XML_URL
        assert p.published_date is None


def test_crawl_chain_dedupe_one_sku(monkeypatch, tmp_path):
    """The real crawl_chain with mocked HTTP: one SKU across ten outlets is
    10 store rows, 1 product, 10 price rows."""
    mock_all(monkeypatch, FIRST_ROW)
    result = crawl_chain("ljekarna_sb", datetime.date(2026, 12, 12), tmp_path)
    assert (result.n_stores, result.n_products, result.n_prices) == (10, 1, 10)


def test_crawl_chain_dedupe_two_skus(monkeypatch, tmp_path):
    """Two SKUs across ten outlets: 10 store rows, 2 products, 20 price
    rows."""
    rows = [article("X", "0001176047", "2.35"), article("Y", "0001176048", "3.10")]
    mock_all(monkeypatch, xml_doc(*rows))
    result = crawl_chain("ljekarna_sb", datetime.date(2026, 12, 12), tmp_path)
    assert (result.n_stores, result.n_products, result.n_prices) == (10, 2, 20)


def test_crawl_chain_blocked_writes_nothing(monkeypatch, tmp_path):
    """A robots failure during crawl_chain fails the chain with no stores."""
    mock_all(monkeypatch, FIRST_ROW)

    def fail_robots(self, url, **kwargs):
        raise OSError("simulated robots failure")

    monkeypatch.setattr(LjekarnaSbCrawler, "fetch_text", fail_robots)
    result = crawl_chain("ljekarna_sb", datetime.date(2026, 12, 12), tmp_path)
    assert result.n_stores == 0


# --- the fixture capture ----------------------------------------------------


def test_fixture_capture_matches_census_row():
    """The byte-exact capture prefix parses; its first row is the
    census-corroborated row. The prefix is a truncated document (no closing
    root tag), so the test appends it."""
    prefix = (
        Path(__file__).parent / "fixtures" / "ljekarna_sb" / "308-artikli-prefix.xml"
    ).read_bytes()
    crawler = make_crawler()
    items = crawler.parse_xml(prefix + b"</Cjenik>")
    assert len(items) == 5
    assert items[0].product_id == "0001176047"
    assert items[0].price == Decimal("2.35")
    # The census sample's published fields are corroborated verbatim.
    assert items[0].product == "*Čepići za uši protiv buke a 4kom.-PiC-nema više"
    assert items[0].brand == "PiC"
    # The captured second row carries the combined unit-price string
    # "689.40 €/L" and the unit tag "L" (verbatim capture, 2026-12-12).
    assert items[1].product_id == "0001182332"
    assert items[1].unit_price == Decimal("689.40")
    assert items[1].unit == "L"


# --- registrations and enrichment -------------------------------------------


def test_registered_everywhere():
    assert CRAWLERS["ljekarna_sb"] is LjekarnaSbCrawler
    assert CHAIN_DISPLAY_NAMES["ljekarna_sb"] == "Ljekarna Sl. Brod"
    assert CHAIN_CATEGORIES["ljekarna_sb"] == "pharmacy"
    stores, products, prices = EXPECTED["ljekarna_sb"]
    assert stores == 10
    assert products > 0
    assert prices > 0


def test_stores_csv_rows():
    """The ten outlets are in enrichment/stores.csv with unique ids above
    the previous maximum, census-collapsible addresses and geocoded
    coordinates (the two Vukovarska 10 records collapse to ONE row)."""
    rows = list(
        csv.DictReader(
            (Path(__file__).parents[1] / "enrichment" / "stores.csv").open(
                encoding="utf-8"
            )
        )
    )
    ljsb = [r for r in rows if r["chain_code"] == "ljekarna_sb"]
    assert len(ljsb) == 10
    assert [r["code"] for r in ljsb] == [f"{i:02d}" for i in range(1, 11)]
    # Numeric ids unique across the file, above the pre-change maximum.
    numeric = [r["id"] for r in rows if r["id"].strip().isdigit()]
    assert len(numeric) == len(set(numeric))
    assert all(int(r["id"]) > 10680 for r in ljsb)
    # Ten distinct (address, city) pairs; no duplicated Vukovarska row.
    assert len({(r["address"], r["city"]) for r in ljsb}) == 10
    assert sum(1 for r in ljsb if "Vukovarska 10" in r["address"]) == 1
    assert all(r["type"] == "pharmacy" for r in ljsb)
    # Every outlet geocoded; store 01 is the census sjedište row.
    assert all(r["lat"] and r["lon"] for r in ljsb)
    s01 = ljsb[0]
    assert (s01["lat"], s01["lon"], s01["zipcode"], s01["city"]) == (
        "45.160418",
        "18.011252",
        "35000",
        "Slavonski Brod",
    )
