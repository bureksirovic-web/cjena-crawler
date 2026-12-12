"""Tests for the Ljekarna Marušić adapter (necesrazbojnice-crawler#447).

The parser tests run offline: the network paths are mocked (including a
permissive robots.txt), no test touches the network. This rig resolves DNS
(the usual no-DNS condition does not apply here), so the fixture rows below
were verified against a live capture of the chain's own published files
(evidence/marusic/live-20261211-0616.xml, store 02 / Fallerovo, captured
2026-12-12, HTTP 200), not invented.

Hard data rule: every fixture row is an immutable copy of a real captured
row. The census sample (evidence/marusic/census-sample.txt, 292 bytes) is a
byte-exact prefix of the live store-02 file and corroborates the first row's
published fields verbatim; the remaining fields of that same article, and
the sale / barcode / unit-price rows below, are copied byte for byte from
the live capture. Prices, EANs, barcodes and dates are never invented.

The chain publishes two physical locations under one OIB (55844543736):
store 02 (Fallerovo šetalište 44, Zagreb) and store 01 (IV. Maksimirsko
naselje 21, Zagreb). The census records four pharmacy rows, but two of them
share the Maksimirsko address (a headquarters row and a dispensing-unit row)
and the fourth (Donji Miholjac) publishes no distinct list, so the two
published location files are the two stores crawled here.
"""

import datetime
from decimal import Decimal

import httpx
import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.marusic import MarusicCrawler

WWW_ROBOTS_URL = "https://www.ljekarna-marusic.hr/robots.txt"
S3_ROBOTS_URL = "https://ljekarna-marusic.s3.amazonaws.com/robots.txt"
INDEX_URL = "https://www.ljekarna-marusic.hr/cjenik/"

# Real published file URLs (from the chain's own index page and the census
# provenance header), captured 2026-12-12.
STORE02_URL = (
    "https://ljekarna-marusic.s3.amazonaws.com/media/cjenici/"
    "55844543736_Ljekarna_Fallerovo-%C5%A1etali%C5%A1te-44-Zagreb_"
    "02_Roba_001_20261211_0616.xml"
)
STORE01_URL = (
    "https://ljekarna-marusic.s3.amazonaws.com/media/cjenici/"
    "55844543736_Ljekarna_IV-Maksimirsko-naselje-21-Zagreb_"
    "01_Roba_001_20261211_0622.xml"
)
# Older real URLs of the same two stores, for the discovery tests.
STORE02_PREV_URL = (
    "https://ljekarna-marusic.s3.amazonaws.com/media/cjenici/"
    "55844543736_Ljekarna_Fallerovo-%C5%A1etali%C5%A1te-44-Zagreb_"
    "02_Roba_001_20261210_0620.xml"
)
STORE02_NEXT_URL = (
    "https://ljekarna-marusic.s3.amazonaws.com/media/cjenici/"
    "55844543736_Ljekarna_Fallerovo-%C5%A1etali%C5%A1te-44-Zagreb_"
    "02_Roba_001_20261212_0614.xml"
)
STORE01_PREV_URL = (
    "https://ljekarna-marusic.s3.amazonaws.com/media/cjenici/"
    "55844543736_Ljekarna_IV-Maksimirsko-naselje-21-Zagreb_"
    "01_Roba_001_20261210_0627.xml"
)
# The pre-2026-11-18 file-name form (windows-1250, six-digit time), real URL.
STORE02_OLD_URL = (
    "https://ljekarna-marusic.s3.amazonaws.com/media/cjenici/"
    "Ljekarna_Fallerovo-%C5%A1etali%C5%A1te44_Zagreb_02_001_20261116_154052.xml"
)

# --- fixture rows: verbatim copies of real captured rows --------------------

# The census sample's row, completed by the same article's row in the live
# capture (the census sample is a byte-exact prefix of that file). The five
# fields the census sample carries are reproduced byte for byte.
ROW_PHOTODERM = (
    "\t<Artikl>\n"
    "\t\t<NazivArtikla>*PHOTODERM AKN MAT FLU.SPF-30 40mlBDM</NazivArtikla>\n"
    "\t\t<SifraArtikla>0100012729</SifraArtikla>\n"
    "\t\t<Marka>EUCERIN</Marka>\n"
    "\t\t<MaloprodajnaCijena>28.00</MaloprodajnaCijena>\n"
    "\t\t<PosebanOblikProdaje>Ne</PosebanOblikProdaje>\n"
    "\t\t<Barkod></Barkod>\n"
    "\t\t<SidrenaCijena>28.00</SidrenaCijena>\n"
    "\t\t<DatumSidreneCijene>10.09.2026</DatumSidreneCijene>\n"
    "\t</Artikl>"
)

# A row whose Barkod carries a leading zero and EanBarkod the clean GTIN:
# the preference must read EanBarkod. Verbatim from the live capture.
ROW_ABATIXENT = (
    "\t<Artikl>\n"
    "\t\t<NazivArtikla>ABATIXENT 60x2,5mg tbl.film obl.</NazivArtikla>\n"
    "\t\t<SifraArtikla>0100015760</SifraArtikla>\n"
    "\t\t<Marka>Sandoz</Marka>\n"
    "\t\t<MaloprodajnaCijena>30.86</MaloprodajnaCijena>\n"
    "\t\t<PosebanOblikProdaje>Ne</PosebanOblikProdaje>\n"
    "\t\t<Barkod>07622436156705</Barkod>\n"
    "\t\t<EanBarkod>7622436156705</EanBarkod>\n"
    "\t\t<SidrenaCijena></SidrenaCijena>\n"
    "\t\t<DatumSidreneCijene></DatumSidreneCijene>\n"
    "\t</Artikl>"
)

# A sale row (PosebanOblikProdaje Da) with the chain's own sale name and an
# anchor price above the retail price. Verbatim from the live capture.
ROW_CURASEPT = (
    "\t<Artikl>\n"
    "\t\t<NazivArtikla>CURASEPT BIOSMALTO PASTA BABY-KID MENTA 50ml 6MJ-6GOD"
    "</NazivArtikla>\n"
    "\t\t<SifraArtikla>0100014559</SifraArtikla>\n"
    "\t\t<Marka>VIVIT PHARMA</Marka>\n"
    "\t\t<MaloprodajnaCijena>6.22</MaloprodajnaCijena>\n"
    "\t\t<PosebanOblikProdaje>Da</PosebanOblikProdaje>\n"
    "\t\t<PosebanOblikProdajeNaziv>Popust u periodu</PosebanOblikProdajeNaziv>\n"
    "\t\t<Barkod>08056746071202</Barkod>\n"
    "\t\t<EanBarkod>8056746071202</EanBarkod>\n"
    "\t\t<SidrenaCijena>8.88</SidrenaCijena>\n"
    "\t\t<DatumSidreneCijene>13.11.2025</DatumSidreneCijene>\n"
    "\t</Artikl>"
)

# A row with no EanBarkod tag but a valid GTIN in Barkod: the fallback must
# read Barkod. Verbatim from the live capture.
ROW_GAZA = (
    "\t<Artikl>\n"
    "\t\t<NazivArtikla>GAZA VAZELETE LC 10x10 a1/10 1246</NazivArtikla>\n"
    "\t\t<SifraArtikla>0100012625</SifraArtikla>\n"
    "\t\t<Marka>LOLA RIBAR</Marka>\n"
    "\t\t<MaloprodajnaCijena>12.50</MaloprodajnaCijena>\n"
    "\t\t<PosebanOblikProdaje>Ne</PosebanOblikProdaje>\n"
    "\t\t<Barkod>16975069550067</Barkod>\n"
    "\t\t<SidrenaCijena>12.50</SidrenaCijena>\n"
    "\t\t<DatumSidreneCijene>10.09.2026</DatumSidreneCijene>\n"
    "\t</Artikl>"
)

# A row with an internal (non-GTIN) Barkod and a per-litre unit price: the
# barcode must synthesize and the unit price must keep its numeric part.
# Verbatim from the live capture.
ROW_ACURAFLEX = (
    "\t<Artikl>\n"
    "\t\t<NazivArtikla>ACURAFLEX KREMA 100ML</NazivArtikla>\n"
    "\t\t<SifraArtikla>0100009710</SifraArtikla>\n"
    "\t\t<Marka>NUTRILAGO</Marka>\n"
    "\t\t<JedinicaMjere>l</JedinicaMjere>\n"
    "\t\t<MaloprodajnaCijena>32.18</MaloprodajnaCijena>\n"
    "\t\t<PosebanOblikProdaje>Ne</PosebanOblikProdaje>\n"
    "\t\t<CijenaZaJedinicuMjere>321.80 €/l</CijenaZaJedinicuMjere>\n"
    "\t\t<Barkod>00000-17423093</Barkod>\n"
    "\t\t<SidrenaCijena>28.44</SidrenaCijena>\n"
    "\t\t<DatumSidreneCijene>02.05.2025</DatumSidreneCijene>\n"
    "\t</Artikl>"
)


def xml_doc(*rows: str) -> bytes:
    """Wrap verbatim <Artikl> rows in a minimal Cjenik document."""
    body = "\n".join(rows)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n<Cjenik>\n' + body + "\n</Cjenik>\n"
    ).encode("utf-8")


def permissive_robots() -> str:
    return "User-agent: *\nDisallow:\n"


def make_crawler() -> MarusicCrawler:
    return MarusicCrawler()


def http_status_error(status: int, url: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", url)
    return httpx.HTTPStatusError(
        f"HTTP {status}",
        request=request,
        response=httpx.Response(status, request=request),
    )


def blocked_403(url: str) -> CrawlerBlocked:
    """The CrawlerBlocked the base raises on a 403 (BLOCKED_STATUS)."""
    err = http_status_error(403, url)
    blocked = CrawlerBlocked(f"blocked with HTTP 403 by {url}")
    blocked.__cause__ = err
    return blocked


# --- the census-corroborated row and the parse rules ------------------------


def parse_one(crawler: MarusicCrawler, row: str):
    """Parse a single captured row into a Product."""
    return crawler.parse_xml(xml_doc(row))[0]


def test_census_corroborated_first_row():
    """The census sample's article parses to the published values; its empty
    barcode synthesizes as marusic:<sifra> (#416), and the per-row anchor date
    is read."""
    crawler = make_crawler()
    item = parse_one(crawler, ROW_PHOTODERM)
    assert item.product == "*PHOTODERM AKN MAT FLU.SPF-30 40mlBDM"
    assert item.product_id == "0100012729"
    assert item.brand == "EUCERIN"
    assert item.price == Decimal("28.00")
    assert item.barcode == "marusic:0100012729"
    assert item.anchor_price == Decimal("28.00")
    assert item.anchor_price_date == "2026-09-10"
    # A Ne row is not a promotion: no special price is set.
    assert item.special_price is None
    assert item.unit == ""
    assert item.category == ""


def test_barcode_prefers_ean_barkod():
    """A present EanBarkod wins over a different (leading-zero) Barkod."""
    crawler = make_crawler()
    item = parse_one(crawler, ROW_ABATIXENT)
    assert item.barcode == "7622436156705"
    # The row publishes no anchor price or date.
    assert item.anchor_price is None
    assert item.anchor_price_date is None


def test_barcode_falls_back_to_barkod():
    """With no EanBarkod tag, a valid GTIN in Barkod is read."""
    crawler = make_crawler()
    item = parse_one(crawler, ROW_GAZA)
    assert item.barcode == "16975069550067"


def test_invalid_barkod_synthesizes_and_unit_price_keeps_number():
    """An internal (non-GTIN) Barkod exports the chain product ID, and a
    per-litre unit price keeps its numeric part (gljz pattern)."""
    crawler = make_crawler()
    item = parse_one(crawler, ROW_ACURAFLEX)
    assert item.barcode == "marusic:0100009710"
    assert item.unit == "l"
    assert item.unit_price == Decimal("321.80")
    assert item.price == Decimal("32.18")


def test_sale_flag_sets_special_price():
    """A Da row keeps the published price as the special price and records
    the chain's own sale name (the Čakovec #973 pattern)."""
    crawler = make_crawler()
    item = parse_one(crawler, ROW_CURASEPT)
    # A Da row keeps the published price as the special price and records
    # the chain's own sale name (the Čakovec #973 pattern).
    assert item.special_price == Decimal("6.22")
    assert item.special_sale_type == "Popust u periodu"
    assert item.price == Decimal("6.22")
    assert item.anchor_price == Decimal("8.88")
    assert item.anchor_price_date == "2025-11-13"
    assert item.barcode == "8056746071202"


# --- discovery: parse_index -------------------------------------------------


def test_newest_file_per_store_on_or_before_date():
    """Per store location the newest file published on or before the wanted
    date wins; later files are skipped."""
    crawler = make_crawler()
    html = f'<html><body><a href="{STORE02_PREV_URL}">a</a>'
    html += f'<a href="{STORE02_URL}">b</a><a href="{STORE02_NEXT_URL}">c</a>'
    html += f'<a href="{STORE01_PREV_URL}">d</a><a href="{STORE01_URL}">e</a>'
    html += "</body></html>"
    entries = crawler.parse_index(html, datetime.date(2026, 12, 11))
    urls = {store_id: url for url, store_id, _ in entries}
    assert urls == {"02": STORE02_URL, "01": STORE01_URL}


def test_future_dated_files_skipped():
    """A file published after the wanted date is not selected; when nothing
    remains for the date, parse_index raises (the chain is incomplete)."""
    crawler = make_crawler()
    html = f'<html><body><a href="{STORE02_NEXT_URL}">c</a></body></html>'
    with pytest.raises(ValueError):
        crawler.parse_index(html, datetime.date(2026, 12, 11))


def test_foreign_host_links_skipped():
    """Only the chain's own S3 bucket host is fetched; a look-alike host is
    rejected. The look-alike link uses the real file-name shape (a different
    store number), so only the host guard keeps it out."""
    crawler = make_crawler()
    evil = (
        "https://ljekarna-marusic.example.net/media/cjenici/"
        "55844543736_Ljekarna_Fallerovo-%C5%A1etali%C5%A1te-44-Zagreb_"
        "09_Roba_001_20261211_0616.xml"
    )
    html = (
        f'<html><body><a href="{evil}">e</a><a href="{STORE02_URL}">b</a></body></html>'
    )
    entries = crawler.parse_index(html, datetime.date(2026, 12, 11))
    assert [url for url, _, _ in entries] == [STORE02_URL]


def test_path_traversal_links_skipped():
    """A link whose path climbs out of the published directory is rejected,
    even though its file name matches the price-list shape."""
    crawler = make_crawler()
    traversal = (
        "https://ljekarna-marusic.s3.amazonaws.com/media/cjenici/../../"
        "55844543736_Ljekarna_Fallerovo-%C5%A1etali%C5%A1te-44-Zagreb_"
        "09_Roba_001_20261211_0616.xml"
    )
    html = f'<html><body><a href="{traversal}">t</a><a href="{STORE02_URL}">b</a></body></html>'
    entries = crawler.parse_index(html, datetime.date(2026, 12, 11))
    assert [url for url, _, _ in entries] == [STORE02_URL]


def test_usluge_files_skipped():
    """Services (Usluga) lists are not goods prices and are skipped; the
    services link uses the real file-name shape (a different store number),
    so only the type guard keeps it out."""
    crawler = make_crawler()
    usluge = (
        "https://ljekarna-marusic.s3.amazonaws.com/media/cjenici/"
        "55844543736_Ljekarna_Fallerovo-%C5%A1etali%C5%A1te-44-Zagreb_"
        "08_Usluga_001_20261211_0616.xml"
    )
    html = f'<html><body><a href="{usluge}">s</a><a href="{STORE02_URL}">b</a></body></html>'
    entries = crawler.parse_index(html, datetime.date(2026, 12, 11))
    assert [url for url, _, _ in entries] == [STORE02_URL]


def test_old_format_file_accepted():
    """The pre-2026-11-18 file-name form (no OIB prefix, no Roba segment,
    six-digit time) is still a valid price list."""
    crawler = make_crawler()
    html = f'<html><body><a href="{STORE02_OLD_URL}">o</a></body></html>'
    entries = crawler.parse_index(html, datetime.date(2026, 12, 11))
    assert [(url, store_id) for url, store_id, _ in entries] == [
        (STORE02_OLD_URL, "02")
    ]


def test_no_price_list_links_marks_incomplete():
    """An index with no recognized price-list links raises ValueError, which
    iter_stores turns into the blocked flag plus CrawlerBlocked."""
    crawler = make_crawler()
    with pytest.raises(ValueError):
        crawler.parse_index(
            "<html><body>nothing here</body></html>", datetime.date(2026, 12, 11)
        )


# --- robots.txt and politeness ----------------------------------------------


def test_www_robots_404_allows_all(monkeypatch):
    """The live index host answers robots.txt with 404 (measured 2026-12-12):
    no rules are published and all requests proceed."""
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url == WWW_ROBOTS_URL:
            raise http_status_error(404, url)
        if url == INDEX_URL:
            return (
                f'<html><body><a href="{STORE01_URL}">e</a>'
                f'<a href="{STORE02_URL}">b</a></body></html>'
            )
        if url == S3_ROBOTS_URL:
            return permissive_robots()
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    monkeypatch.setattr(
        crawler, "fetch_binary", lambda url, fp, **kw: fp.write(xml_doc(ROW_PHOTODERM))
    )
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert len(stores) == 2
    assert crawler.blocked is False


def test_www_robots_403_fails_closed(monkeypatch):
    """A 403 on the index host's robots.txt is an upstream refusal: the chain
    is blocked before any price list is fetched."""
    crawler = make_crawler()
    fetched: list[str] = []

    def fake_fetch(url, **kwargs):
        fetched.append(url)
        if url == WWW_ROBOTS_URL:
            raise blocked_403(url)
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked is True
    # The robots refusal must stop the run before the index is fetched; if
    # the 403 were read as "no rules" the index would be requested here.
    assert fetched == [WWW_ROBOTS_URL]


def test_s3_robots_403_treated_as_no_rules(monkeypatch):
    """The S3 bucket publishes no robots.txt object; its 403 is the bucket's
    default response for a missing object (measured 2026-12-12: bucket root
    and prefix listing also 403, every real file object 200). The 403 is
    therefore treated as "no rules" and the files still download."""
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url == WWW_ROBOTS_URL:
            return permissive_robots()
        if url == S3_ROBOTS_URL:
            # The base sets the blocked flag on a 403 (BLOCKED_STATUS)
            # before raising; the live run of 2026-12-12 caught the adapter
            # leaving that flag set, which then refused the first file
            # download as "already blocked". The mock reproduces it.
            crawler.blocked = True
            raise blocked_403(url)
        if url == INDEX_URL:
            return (
                f'<html><body><a href="{STORE01_URL}">e</a>'
                f'<a href="{STORE02_URL}">b</a></body></html>'
            )
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    monkeypatch.setattr(
        crawler, "fetch_binary", lambda url, fp, **kw: fp.write(xml_doc(ROW_PHOTODERM))
    )
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert len(stores) == 2
    assert crawler.blocked is False


def test_s3_robots_disallow_enforced(monkeypatch):
    """If the bucket ever publishes a robots.txt that disallows the price-list
    path, the rule is enforced (fail closed on the disallowed fetch)."""
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url == WWW_ROBOTS_URL:
            return permissive_robots()
        if url == S3_ROBOTS_URL:
            return "User-agent: *\nDisallow: /media/cjenici/\n"
        if url == INDEX_URL:
            return (
                f'<html><body><a href="{STORE01_URL}">e</a>'
                f'<a href="{STORE02_URL}">b</a></body></html>'
            )
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked is True


def test_robots_unavailable_fails_closed(monkeypatch):
    """A network failure reading robots.txt fails closed (CrawlerBlocked)."""
    crawler = make_crawler()
    fetched: list[str] = []

    def fake_fetch(url, **kwargs):
        fetched.append(url)
        if url == WWW_ROBOTS_URL:
            raise OSError("connection refused")
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked is True
    # An unreachable robots.txt must stop the run before the index is
    # fetched; if the failure were read as "no rules" the index would be
    # requested here.
    assert fetched == [WWW_ROBOTS_URL]


def test_robots_failure_is_retried_on_next_run(monkeypatch):
    """A failed robots.txt fetch leaves the loaded flag unset: a later run on
    the same instance re-attempts robots.txt instead of proceeding on the
    cached failure (the retryable-state invariant, the Vuković/Luna pattern
    made strict)."""
    crawler = make_crawler()
    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(url)
        if url == WWW_ROBOTS_URL:
            if calls.count(WWW_ROBOTS_URL) == 1:
                raise OSError("connection refused")
            return permissive_robots()
        if url == S3_ROBOTS_URL:
            return permissive_robots()
        if url == INDEX_URL:
            return f'<html><body><a href="{STORE02_URL}">b</a></body></html>'
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    monkeypatch.setattr(
        crawler, "fetch_binary", lambda url, fp, **kw: fp.write(xml_doc(ROW_PHOTODERM))
    )

    # First run: robots.txt unreachable -> the chain is incomplete.
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))

    # Second run on the SAME instance: robots.txt is re-attempted (the
    # failure was not cached as "loaded") and the crawl proceeds.
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert len(stores) == 1
    assert crawler.blocked is False
    assert calls.count(WWW_ROBOTS_URL) == 2


def test_request_spacing_constant():
    """Politeness: at least one second between requests (ticket)."""
    assert MarusicCrawler.REQUEST_DELAY >= 1.0
    assert MarusicCrawler.CHAIN == "marusic"
    assert MarusicCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True


# --- failure handling (the Čakovec rule) ------------------------------------


def test_download_failure_marks_incomplete_keeping_prior(monkeypatch):
    """A store file that fails to download marks the chain incomplete; the
    stores yielded before it are kept."""
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url in (WWW_ROBOTS_URL, S3_ROBOTS_URL):
            return permissive_robots()
        if url == INDEX_URL:
            return (
                f'<html><body><a href="{STORE01_URL}">e</a>'
                f'<a href="{STORE02_URL}">b</a></body></html>'
            )
        raise OSError("connection reset")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    def fake_binary(url, fp, **kw):
        if url == STORE02_URL:
            raise OSError("connection reset")
        fp.write(xml_doc(ROW_PHOTODERM))

    monkeypatch.setattr(crawler, "fetch_binary", fake_binary)

    stores = crawler.iter_stores(datetime.date(2026, 12, 11))
    first = next(stores)
    assert first.store_id == "01"
    with pytest.raises(CrawlerBlocked):
        next(stores)
    assert crawler.blocked is True


def test_malformed_file_marks_incomplete(monkeypatch):
    """A store file missing a required tag marks the chain incomplete."""
    crawler = make_crawler()
    broken = xml_doc(
        "\t<Artikl>\n\t\t<NazivArtikla>BEZ CIJENE</NazivArtikla>\n"
        "\t\t<SifraArtikla>999</SifraArtikla>\n\t</Artikl>"
    )

    def fake_fetch(url, **kwargs):
        if url in (WWW_ROBOTS_URL, S3_ROBOTS_URL):
            return permissive_robots()
        if url == INDEX_URL:
            return f'<html><body><a href="{STORE01_URL}">e</a></body></html>'
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    monkeypatch.setattr(crawler, "fetch_binary", lambda url, fp, **kw: fp.write(broken))
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked is True


def test_empty_file_marks_incomplete(monkeypatch):
    """A store file with zero articles marks the chain incomplete."""
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url in (WWW_ROBOTS_URL, S3_ROBOTS_URL):
            return permissive_robots()
        if url == INDEX_URL:
            return f'<html><body><a href="{STORE01_URL}">e</a></body></html>'
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    monkeypatch.setattr(
        crawler, "fetch_binary", lambda url, fp, **kw: fp.write(xml_doc())
    )
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked is True


def test_two_stores_yielded_with_distinct_ids(monkeypatch):
    """Both published locations are yielded as distinct stores, each parsed
    from its own file (prices are never copied across locations)."""
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url in (WWW_ROBOTS_URL, S3_ROBOTS_URL):
            return permissive_robots()
        if url == INDEX_URL:
            return (
                f'<html><body><a href="{STORE01_URL}">e</a>'
                f'<a href="{STORE02_URL}">b</a></body></html>'
            )
        raise OSError(f"unexpected URL requested: {url}")

    files = {STORE01_URL: xml_doc(ROW_PHOTODERM), STORE02_URL: xml_doc(ROW_GAZA)}
    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    monkeypatch.setattr(
        crawler, "fetch_binary", lambda url, fp, **kw: fp.write(files[url])
    )

    stores = {s.store_id: s for s in crawler.iter_stores(datetime.date(2026, 12, 11))}
    assert set(stores) == {"01", "02"}
    assert [p.product for p in stores["01"].items] == [
        "*PHOTODERM AKN MAT FLU.SPF-30 40mlBDM"
    ]
    assert [p.product for p in stores["02"].items] == [
        "GAZA VAZELETE LC 10x10 a1/10 1246"
    ]


def test_provenance_fields_recorded(monkeypatch):
    """The file name and publication date are recorded per price (#581),
    never the wanted date and never guessed."""
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url in (WWW_ROBOTS_URL, S3_ROBOTS_URL):
            return permissive_robots()
        if url == INDEX_URL:
            return (
                f'<html><body><a href="{STORE01_URL}">e</a>'
                f'<a href="{STORE02_URL}">b</a></body></html>'
            )
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    monkeypatch.setattr(
        crawler, "fetch_binary", lambda url, fp, **kw: fp.write(xml_doc(ROW_PHOTODERM))
    )
    stores = {s.store_id: s for s in crawler.iter_stores(datetime.date(2026, 12, 11))}
    item = stores["02"].items[0]
    assert item.source_url == STORE02_URL
    assert item.source_file is not None
    assert item.source_file.endswith("02_Roba_001_20261211_0616.xml")
    assert item.published_date == datetime.date(2026, 12, 11)


def test_store_metadata_from_enrichment_map(monkeypatch):
    """Store metadata comes from enrichment/stores.csv (#447): the type is
    the chain-level pharmacy fact, and the coordinates are the census's
    OSM-matched values for the two locations — never invented (#93)."""
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url in (WWW_ROBOTS_URL, S3_ROBOTS_URL):
            return permissive_robots()
        if url == INDEX_URL:
            return f'<html><body><a href="{STORE02_URL}">b</a></body></html>'
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    monkeypatch.setattr(
        crawler, "fetch_binary", lambda url, fp, **kw: fp.write(xml_doc(ROW_PHOTODERM))
    )
    store = next(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert store.chain == "marusic"
    assert store.store_id == "02"
    assert store.store_type == "pharmacy"
    assert store.city == "Zagreb"
    # The census's OSM-matched coordinates for Fallerovo šetalište 44.
    assert store.lat == pytest.approx(45.797384)
    assert store.lon == pytest.approx(15.936143)


def test_get_all_products_returns_list(monkeypatch):
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url in (WWW_ROBOTS_URL, S3_ROBOTS_URL):
            return permissive_robots()
        if url == INDEX_URL:
            return f'<html><body><a href="{STORE02_URL}">b</a></body></html>'
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    monkeypatch.setattr(
        crawler, "fetch_binary", lambda url, fp, **kw: fp.write(xml_doc(ROW_PHOTODERM))
    )
    stores = crawler.get_all_products(datetime.date(2026, 12, 11))
    assert isinstance(stores, list)
    assert len(stores) == 1


# --- registration -----------------------------------------------------------


def test_registered_everywhere():
    """The chain is registered in the crawl registry, the display-name and
    category maps, and the daily EXPECTED table."""
    from crawler.cli.daily import EXPECTED
    from crawler.crawl import CRAWLERS
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert CRAWLERS["marusic"] is MarusicCrawler
    assert CHAIN_DISPLAY_NAMES["marusic"] == "Ljekarna Marušić"
    assert CHAIN_CATEGORIES["marusic"] == "pharmacy"
    stores, products, prices = EXPECTED["marusic"]
    assert stores == 2
    assert products > 0
    assert prices > 0
