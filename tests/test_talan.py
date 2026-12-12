"""Tests for the Talan adapter (issue #449).

The parser tests run against the REAL price-list file captured from the
chain's Cjenik page (evidence/talan/sample.csv, saved byte-for-byte from
the live capture of 2026-12-11: UTF-8 with BOM, CRLF line endings, ";"
delimiter, dot decimal prices, quoted fields). The capture is truncated
mid-row at the end; the base parser skips a row without a price the same
way it skips any such row (base contract), and the tests count the rows
independently from the raw CSV.

The network paths are mocked; no test touches the network. The captured
index page was truncated to its <head>, so the index parser is tested
against synthetic pages built from the link patterns the capture shows,
and the real file name is used as-is wherever a file name is needed.
"""

import csv
import datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path

import httpx
import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.talan import TalanCrawler

FIXTURE = Path(__file__).resolve().parents[1] / "evidence" / "talan" / "sample.csv"

# The real file name captured from the chain's Cjenik page (2026-12-11):
# <oib>_<outlet>_<street>_Hr-<zip>_<city>_<branch>_ROBA_<seq>_<date>_<time>.csv
REAL_FILE_NAME = (
    "22020665555_prodavaonica_Cvjetna_cesta_9_Hr-10000_Zagreb_"
    "P-6_ROBA_16_20261211_0745.csv"
)

# The exact header the chain publishes (note: mjerna_jedinica and
# jedinicna_cijena spellings, unlike Čakovec's jedinica_mjere /
# cijena_za_jedinicu_mjere).
HEADER = (
    "naziv;sifra;marka;neto_kolicina;mjerna_jedinica;maloprodajna_cijena;"
    "poseban_oblik_prodaje;jedinicna_cijena;barkod;ean_barkod;bazna_cijena"
)

# A valid EAN-13 reused from the Čakovec tests (verified there); synthetic
# test values only, never published data.
VALID_EAN = "9900000000523"


@pytest.fixture(scope="module")
def crawler():
    return TalanCrawler()


def sample_text() -> str:
    return FIXTURE.read_text(encoding="utf-8-sig")


def raw_rows(text: str):
    return list(csv.DictReader(StringIO(text), delimiter=";"))


def test_chain_and_urls():
    assert TalanCrawler.CHAIN == "talan"
    assert TalanCrawler.BASE_URL == "https://ljekarnatalan.hr"
    assert TalanCrawler.INDEX_URL == "https://ljekarnatalan.hr/Cjenik"


def test_real_file_parses_every_priced_row(crawler):
    """The captured file yields one product per priced row. The capture is
    truncated mid-row at the end; that row has no price and is skipped by
    the same rule the chain's zero-price rows use (base contract)."""
    text = sample_text()
    products = crawler.parse_csv(text, delimiter=";")
    rows = raw_rows(text)
    priced = [r for r in rows if (r["maloprodajna_cijena"] or "").strip()]
    assert len(products) == len(priced)
    assert len(priced) == 19  # the capture carries 20 rows, the last truncated


def test_first_row_matches_the_published_values(crawler):
    """Binding expectations from issue #449 for the first row of the
    captured file: trimmed name, chain product ID, brand, synthesized
    barcode (barkod/ean_barkod empty + USE_CHAIN_ID_FOR_INVALID_GTIN),
    price = unit price (empty unit-price column falls back), anchor price
    from bazna_cijena, no special price (poseban_oblik_prodaje = ne)."""
    products = crawler.parse_csv(sample_text(), delimiter=";")
    p = products[0]
    assert p.product == "A-Derma CUTALGAN osvježavajući sprej"
    assert p.product_id == "C021757"
    assert p.brand == "A-DERMA"
    assert p.barcode == "talan:C021757"
    assert p.price == Decimal("17.54")
    assert p.unit_price == Decimal("17.54")
    assert p.anchor_price == Decimal("17.54")
    assert p.special_price is None


def test_anchor_price_differs_where_the_chain_repriced(crawler):
    """bazna_cijena is parsed as the anchor independently of the current
    price: on C003129 the chain repriced from 8.69 to 8.81."""
    products = crawler.parse_csv(sample_text(), delimiter=";")
    by_id = {p.product_id: p for p in products}
    p = by_id["C003129"]
    assert p.price == Decimal("8.81")
    assert p.anchor_price == Decimal("8.69")


def test_barcode_synthesized_when_no_gtin_published(crawler):
    """Every row of the captured file leaves barkod/ean_barkod empty; with
    USE_CHAIN_ID_FOR_INVALID_GTIN the barcode is the synthesized chain
    code (base contract, #416)."""
    products = crawler.parse_csv(sample_text(), delimiter=";")
    for p in products:
        assert p.barcode == f"talan:{p.product_id}"


def test_valid_gtin_preserved_and_invalid_one_synthesized(crawler):
    """A published GTIN is kept; a non-GTIN value in the barcode column is
    replaced by the synthesized chain code (#416)."""
    text = (
        HEADER
        + "\n"
        + f'"Sintetika WithEan";"99001";;" ";;"5.00";"ne";;"{VALID_EAN}";;"5.00"\n'
        + '"Sintetika BadBarcode";"99002";;" ";;"6.00";"ne";;"ABC123";;"6.00"\n'
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == VALID_EAN
    assert products[1].barcode == "talan:99002"


def test_keep_row_rejects_zero_and_unparsable_prices(crawler):
    """Rows without a valid price are skipped before parsing (base
    contract, same rule as Čakovec): 0.00, empty, and malformed prices."""
    assert crawler.keep_row({"maloprodajna_cijena": "17.54"}) is True
    assert crawler.keep_row({"maloprodajna_cijena": "0.00"}) is False
    assert crawler.keep_row({"maloprodajna_cijena": ""}) is False
    assert crawler.keep_row({"maloprodajna_cijena": "neca"}) is False
    assert crawler.keep_row({}) is False


def _page(hrefs):
    links = "".join(f'<li><a href="{h}">Cjenik</a></li>' for h in hrefs)
    return f"<html><body><ul>{links}</ul></body></html>"


def file_name(
    branch: str,
    date: str,
    seq: int = 1,
    street: str = "Testna_cesta_1",
    city: str = "Zagreb",
    zipcode: str = "10000",
    goods: str = "ROBA",
    time: str = "0700",
) -> str:
    """A file name following the chain's published pattern (synthetic test
    values; the pattern itself is verified against the real capture)."""
    return (
        f"22020665555_prodavaonica_{street}_Hr-{zipcode}_{city}_"
        f"{branch}_{goods}_{seq}_{date}_{time}.csv"
    )


def test_store_metadata_comes_from_the_file_name(crawler):
    """The file name carries the branch identity: <oib>_<outlet>_<street>_
    Hr-<zip>_<city>_<branch>_ROBA_<seq>_<date>_<time>.csv. The store ID is
    the branch token, the street's underscores become spaces."""
    entries = crawler.get_index_page(
        _page([f"/cjenici/{REAL_FILE_NAME}"]), datetime.date(2026, 12, 11)
    )
    assert len(entries) == 1
    url, store = entries[0]
    assert url == f"https://ljekarnatalan.hr/cjenici/{REAL_FILE_NAME}"
    assert store.chain == "talan"
    assert store.store_id == "P-6"
    assert store.street_address == "Cvjetna cesta 9"
    assert store.zipcode == "10000"
    assert store.city == "Zagreb"
    assert store.store_type == "pharmacy"
    # The chain publishes no coordinates in the file name; never invented (#93).
    assert store.lat is None
    assert store.lon is None


def test_multiword_street_and_city_parse(crawler):
    """Street and city may carry multiple words (underscores); both must
    join into spaced text without disturbing the branch token."""
    name = file_name(
        "P-9",
        "20261209",
        street="Donja_Cesta_12",
        city="Donja_Dubrava",
        zipcode="42000",
    )
    entries = crawler.get_index_page(_page([name]), datetime.date(2026, 12, 11))
    assert len(entries) == 1
    _url, store = entries[0]
    assert store.street_address == "Donja Cesta 12"
    assert store.city == "Donja Dubrava"
    assert store.zipcode == "42000"
    assert store.store_id == "P-9"


def test_malformed_file_names_are_skipped(crawler):
    """A .csv link whose name does not carry the branch pattern is not a
    price list; it is skipped, and a page without any recognized link is a
    format break (ValueError), not an empty crawl."""
    html = _page(
        [
            "/cjenici/not-a-price-list.csv",
            "/kontakt",
            "/cjenici/archive.zip",
        ]
    )
    with pytest.raises(ValueError, match="No .* price list"):
        crawler.get_index_page(html, datetime.date(2026, 12, 11))


def test_latest_list_per_branch_on_or_before_the_date(crawler):
    """Each branch contributes its newest list published on or before the
    requested date; future-dated lists are skipped, and duplicate links to
    the same list collapse to one entry."""
    older = file_name("P-1", "20261209", seq=1)
    newer = file_name("P-1", "20261210", seq=2)
    future = file_name("P-1", "20261212", seq=3)
    other = file_name("P-2", "20261211", street="Druga_cesta_2")
    hrefs = [f"/cjenici/{h}" for h in (older, newer, future, newer, other)]
    entries = crawler.get_index_page(_page(hrefs), datetime.date(2026, 12, 10))
    by_id = {store.store_id: url for url, store in entries}
    assert set(by_id) == {"P-1"}
    assert by_id["P-1"].endswith(f"/cjenici/{newer}")


def test_same_address_stores_are_deduplicated(crawler):
    """The census records the Varaždin HQ and the Varaždin pharmacy at one
    address (Trg slobode 1): files from different branch tokens sharing an
    address collapse to the newest one."""
    hq = file_name(
        "P-10", "20261210", street="Trg_slobode_1", city="Varaždin", zipcode="42000"
    )
    pharmacy = file_name(
        "P-11", "20261209", street="Trg_slobode_1", city="Varaždin", zipcode="42000"
    )
    zagreb = file_name("P-6", "20261211", street="Cvjetna_cesta_9")
    entries = crawler.get_index_page(
        _page([f"/cjenici/{hq}", f"/cjenici/{pharmacy}", f"/cjenici/{zagreb}"]),
        datetime.date(2026, 12, 11),
    )
    assert len(entries) == 2
    by_id = {store.store_id for _url, store in entries}
    assert by_id == {"P-10", "P-6"}


def test_service_lists_are_not_products(crawler):
    """USLUGE (services) files are not goods price lists; ROBA files are."""
    services = file_name("P-1", "20261210", goods="USLUGE")
    goods = file_name("P-1", "20261210", goods="ROBA", seq=2)
    entries = crawler.get_index_page(
        _page([f"/cjenici/{services}", f"/cjenici/{goods}"]),
        datetime.date(2026, 12, 11),
    )
    assert len(entries) == 1
    assert entries[0][0].endswith(f"/cjenici/{goods}")


def test_index_links_must_be_https_on_the_chain_host(crawler):
    """Only links resolving to EXACTLY ljekarnatalan.hr over HTTPS are
    fetched (same rule as Čakovec, Luna PR #213): a compromised or
    attacker-controlled host, plain HTTP, or a subdomain could otherwise
    supply the CSV that gets crawled."""
    good = file_name("P-1", "20261210")
    hrefs = [
        f"https://ljekarnatalan.hr/cjenici/{good}",
        # Plain HTTP on the right host: not HTTPS.
        f"http://ljekarnatalan.hr/cjenici/{file_name('P-2', '20261210')}",
        # Another domain with a matching path.
        f"https://evil.example.org/cjenici/{file_name('P-3', '20261210')}",
        # Hosts that merely end with the domain string.
        f"https://ljekarnatalan.hr.evil.example/cjenici/{file_name('P-4', '20261210')}",
        # Host that merely ENDS with the domain string (notljekarnatalan.hr):
        # an endswith() match would wrongly accept it; exact-host rejects it.
        # A distinct street/city/zip so address-dedup cannot collapse it into
        # the good row (which would mask the mutation).
        f"https://notljekarnatalan.hr/cjenici/"
        f"{file_name('P-7', '20261210', street='Tuz_cesta_9', city='Tuzla', zipcode='10009')}",
        # Subdomains of the chain's domain: rejected (none verified in real data).
        f"https://evil.ljekarnatalan.hr/cjenici/{file_name('P-5', '20261210')}",
        f"https://www.ljekarnatalan.hr/cjenici/{file_name('P-6', '20261210')}",
    ]
    entries = crawler.get_index_page(_page(hrefs), datetime.date(2026, 12, 11))
    assert [url for url, _store in entries] == [
        f"https://ljekarnatalan.hr/cjenici/{good}"
    ]


def test_chain_url_rejects_non_default_ports_and_userinfo(crawler):
    """Luna FIX on PR #466: the host/scheme check alone let a link reach a
    non-default port or carry userinfo (user[:pass]@), so the crawler would
    connect to an unexpected service on the chain's own host. Only the
    default HTTPS port (443, or no port at all) is accepted; explicit :443
    stays accepted."""
    name = file_name("P-1", "20261210")
    good = f"https://ljekarnatalan.hr/cjenici/{name}"
    assert crawler._is_chain_url(good)
    # 443 IS the default HTTPS port: explicitly written, still accepted.
    assert crawler._is_chain_url(f"https://ljekarnatalan.hr:443/cjenici/{name}")
    # A non-default port: a different service, rejected.
    assert not crawler._is_chain_url(f"https://ljekarnatalan.hr:8443/cjenici/{name}")
    # Userinfo: rejected whether a bare user or user:pass.
    assert not crawler._is_chain_url(f"https://user@ljekarnatalan.hr/cjenici/{name}")
    assert not crawler._is_chain_url(
        f"https://user:pass@ljekarnatalan.hr/cjenici/{name}"
    )


def test_relative_links_resolve_against_the_index_url(crawler):
    """A relative href resolves against the index URL and stays on the
    chain's own host, so it is accepted."""
    name = file_name("P-1", "20261210")
    entries = crawler.get_index_page(
        _page([f"cjenici/{name}"]), datetime.date(2026, 12, 11)
    )
    assert len(entries) == 1
    assert entries[0][0] == f"https://ljekarnatalan.hr/cjenici/{name}"


GOOD_CSV = (
    HEADER
    + "\n"
    + f'"Test Proizvod";"T001";"Test marka";;;"9.99";"ne";;"{VALID_EAN}";;"9.99"\n'
)


def test_iter_stores_keeps_stores_yielded_before_a_failed_branch(monkeypatch):
    """A branch download failure is not a silent gap: it raises
    CrawlerBlocked (chain incomplete) after the successful branches have
    been yielded, and sets the blocked flag (Čakovec pattern). The CSV is
    fetched as utf-8-sig: the published files carry a BOM."""
    crawler = TalanCrawler()
    crawler.REQUEST_DELAY = 0.0  # keep the test off the pacing sleeps

    good_name = file_name("P-1", "20261210")
    bad_name = file_name("P-2", "20261210", street="Druga_cesta_2")
    html = _page(
        [
            f"https://ljekarnatalan.hr/cjenici/{good_name}",
            f"https://ljekarnatalan.hr/cjenici/{bad_name}",
        ]
    )
    seen_kwargs: list[dict] = []

    def fake_fetch(url, **kwargs):
        seen_kwargs.append(kwargs)
        if url == TalanCrawler.INDEX_URL:
            return html
        if url.endswith(f"/cjenici/{good_name}"):
            return GOOD_CSV
        raise httpx.ConnectError("boom")

    # The whole fetch_text is mocked (index + branch files); this replaces
    # the robots check too, which the robots tests exercise separately.
    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    stores = []
    with pytest.raises(CrawlerBlocked, match="chain incomplete"):
        for store in crawler.iter_stores(datetime.date(2026, 12, 11)):
            stores.append(store)

    assert len(stores) == 1
    assert stores[0].store_id == "P-1"
    assert len(stores[0].items) == 1
    assert stores[0].items[0].barcode == VALID_EAN
    assert crawler.blocked
    # The branch file was fetched as utf-8-sig (the BOM rule).
    assert any(kw.get("encodings") == ["utf-8-sig"] for kw in seen_kwargs)


def resp(status: int, text: str = "") -> httpx.Response:
    """A mocked response carrying a request, so raise_for_status works."""
    return httpx.Response(
        status, text=text, request=httpx.Request("GET", "https://ljekarnatalan.hr/")
    )


def test_robots_disallow_blocks_the_chain(monkeypatch):
    """robots.txt is fetched once per host before the first request; a
    Disallow rule for the URL stops the chain (CrawlerBlocked)."""
    crawler = TalanCrawler()
    crawler.REQUEST_DELAY = 0.0
    robots = resp(200, "User-agent: *\nDisallow: /Cjenik\n")
    monkeypatch.setattr(crawler.client, "get", lambda url, **kw: robots)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_text(TalanCrawler.INDEX_URL)
    assert crawler.blocked


def test_robots_missing_allows_the_fetch(monkeypatch):
    """A 404 robots.txt means no rules: the fetch proceeds (standard
    interpretation, logged)."""
    crawler = TalanCrawler()
    crawler.REQUEST_DELAY = 0.0
    responses = {
        "https://ljekarnatalan.hr/robots.txt": resp(404),
        TalanCrawler.INDEX_URL: resp(200, "<html></html>"),
    }
    monkeypatch.setattr(crawler.client, "get", lambda url, **kw: responses[url])

    assert crawler.fetch_text(TalanCrawler.INDEX_URL) == "<html></html>"


def test_robots_allow_allows_the_fetch(monkeypatch):
    crawler = TalanCrawler()
    crawler.REQUEST_DELAY = 0.0
    robots = resp(200, "User-agent: *\nAllow: /\n")
    index = resp(200, "<html>ok</html>")
    monkeypatch.setattr(
        crawler.client,
        "get",
        lambda url, **kw: robots if url.endswith("/robots.txt") else index,
    )

    assert crawler.fetch_text(TalanCrawler.INDEX_URL) == "<html>ok</html>"


def test_robots_5xx_fails_closed(monkeypatch):
    """A 5xx (or 429/network) on robots.txt fails closed: everything is
    disallowed, so the fetch raises CrawlerBlocked rather than silently
    allow-all scraping during a transient outage. Pins the fail-closed
    branch of _ensure_robots (review finding S2-2 on PR #466): a mutation
    that makes the 5xx branch fail-open (parser = None) fails this test."""
    crawler = TalanCrawler()
    crawler.REQUEST_DELAY = 0.0
    err = httpx.HTTPStatusError(
        "Service Unavailable",
        request=httpx.Request("GET", "https://ljekarnatalan.hr/robots.txt"),
        response=resp(503),
    )

    def boom(url, send, attempts=None):
        raise err

    monkeypatch.setattr(crawler, "_with_retry", boom)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_text(TalanCrawler.INDEX_URL)
    assert crawler.blocked


def test_robots_403_blocks_the_chain(monkeypatch):
    """A 403 on robots.txt is an upstream refusal (the base block rule,
    BLOCKED_STATUS), not a "no rules" 4xx: it fails closed with
    CrawlerBlocked and the index request is never made. Pins the 403
    branch of _ensure_robots (Luna finding, PR #466): before the fix a
    403 entered the <500 allow-all branch and crawling proceeded
    despite the refusal."""
    crawler = TalanCrawler()
    crawler.REQUEST_DELAY = 0.0
    fetched: list[str] = []

    def fake_get(url, **kw):
        fetched.append(url)
        if url.endswith("/robots.txt"):
            return resp(403)
        return resp(200, "<html>ok</html>")

    monkeypatch.setattr(crawler.client, "get", fake_get)

    # The base lifts the 403 status error up to _ensure_robots' handler
    # (the same simulation the 5xx test above uses): the handler must
    # treat it as blocked, not allow-all.
    err = httpx.HTTPStatusError(
        "Forbidden",
        request=httpx.Request("GET", "https://ljekarnatalan.hr/robots.txt"),
        response=resp(403),
    )
    real_with_retry = crawler._with_retry

    def robots_403(url, send, attempts=None):
        if url.endswith("/robots.txt"):
            raise err
        return real_with_retry(url, send, attempts)

    monkeypatch.setattr(crawler, "_with_retry", robots_403)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_text(TalanCrawler.INDEX_URL)
    assert crawler.blocked
    # The index was never fetched: the 403 failed closed before it.
    assert TalanCrawler.INDEX_URL not in fetched


def test_talan_registered_everywhere():
    """The chain is registered in every registry the completeness tests
    check: CRAWLERS, daily EXPECTED, display names, categories."""
    from crawler.cli.daily import EXPECTED
    from crawler.crawl import CRAWLERS
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert CRAWLERS["talan"] is TalanCrawler
    assert "talan" in EXPECTED
    assert CHAIN_DISPLAY_NAMES["talan"] == "Ljekarne Talan"
    assert CHAIN_CATEGORIES["talan"] == "pharmacy"


def test_keep_row_price_lookup_survives_header_case_change(crawler):
    """parse_csv calls keep_row on the raw DictReader row, before
    parse_csv_row lowercases, while check_columns compares case-folded:
    a header change in casing must not silently drop every row."""
    assert crawler.keep_row({"Maloprodajna_cijena": "17.54"}) is True
    assert crawler.keep_row({"MALOPRODAJNA_CIJENA": "0.00"}) is False


def test_keep_row_rejects_non_positive_prices(crawler):
    """A negative price is bad data, not for sale (the Skupnjak pattern):
    parse_price accepts it, so the keep_row guard must reject <= 0."""
    assert crawler.keep_row({"maloprodajna_cijena": "-5.00"}) is False


def test_percent_encoded_file_names_are_decoded(crawler):
    """Servers commonly percent-encode the non-ASCII street/city
    characters (Vara%C5%BEdin); the encoded form must not reach the
    store metadata or the address-dedup key."""
    href = (
        "/cjenici/22020665555_prodavaonica_Testna_cesta_1_Hr-42000_"
        "Vara%C5%BEdin_P-9_ROBA_1_20261209_0700.csv"
    )
    entries = crawler.get_index_page(_page([href]), datetime.date(2026, 12, 11))
    assert len(entries) == 1
    _url, store = entries[0]
    assert store.city == "Varaždin"


def test_uppercase_csv_extension_is_accepted(crawler):
    """The extension check lowercases before comparing, so a ".CSV" link
    must parse too (Skupnjak publishes ".CSV" feeds)."""
    name = REAL_FILE_NAME.replace(".csv", ".CSV")
    entries = crawler.get_index_page(
        _page([f"/cjenici/{name}"]), datetime.date(2026, 12, 11)
    )
    assert len(entries) == 1
    _url, store = entries[0]
    assert store.store_id == "P-6"


def test_populated_ean_barkod_wins_over_blank_barkod(crawler):
    """The base matches barcode columns on presence, not value: a blank
    barkod with a populated ean_barkod must still read the EAN (the
    Istarske/Skupnjak/Zadar pattern)."""
    text = (
        HEADER
        + "\n"
        + f'"Sintetika EanFallback";"99003";;" ";;"7.00";"ne";;"";"{VALID_EAN}";"7.00"\n'
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    assert products[0].barcode == VALID_EAN
