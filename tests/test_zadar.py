"""Tests for the Ljekarna Zadar adapter (necesrazbojnice-crawler#433).

Parser tests run against REAL captures saved under evidence/zadar-433/ on
2026-12-12:

* ``cjenik-live.html`` — the live index page https://ljekarna-zadar.hr/cjenik/
  (HTTP 200, 26,199 bytes, last-modified 2026-12-11), the page the census
  (price_list_sources.csv) records as the chain's machine-readable source.
* ``proizvodi-051-latest.csv`` — the complete Ljekarna Varoš goods file
  (200,499 bytes, 2,801 data rows, matching the page's published "2.801"
  Stavaka count), downloaded byte for byte.

The CSV is the ERP shape shared with the other pharmacy chains, but with
the "_robe"-suffixed product columns (naziv_robe, sifra_robe, marka_robe),
comma decimal prices, ";" delimiter, UTF-8 without BOM, LF line endings.
The barkod column carries pharmacy-internal codes (never a valid GTIN on
the measured file); ean_barkod carries the real EANs and the two columns
never occur together on a row.

The network paths are mocked against the saved captures; no test touches
the network.
"""

import datetime
import runpy
from decimal import Decimal
from pathlib import Path

import pytest

from crawler.store.base import BaseCrawler, CrawlerBlocked
from crawler.store.zadar import ZadarCrawler

FIXTURES = Path(__file__).resolve().parents[1] / "evidence" / "zadar-433"
INDEX_HTML_FILE = FIXTURES / "cjenik-live.html"
VAROS_CSV_FILE = FIXTURES / "proizvodi-051-latest.csv"

# The real feed URLs of the captured index page (2026-12-12).
VAROS_URL = "https://ljekarna-zadar.hr/cjenik/feed/proizvodi-051-latest.csv"

PUBLISHED = datetime.date(2026, 11, 17)  # "17.11.2026. u 13:36" on the capture


def make_crawler():
    return ZadarCrawler()


def row_html(name, address, href, stavaka="1", published="17.11.2026. u 13:36"):
    """One tbody row of the chain's table.lj-cjenik-tablica, as published."""
    return (
        "<tr>"
        f'<th scope="row">{name}<small>{address}</small></th>'
        "<td>Proizvodi</td>"
        f'<td class="lj-cj-broj">{stavaka}</td>'
        f"<td>{published}</td>"
        '<td class="lj-cj-datoteke">'
        f'<a aria-label="XML, {name}, proizvodi" href="/cjenik/feed/proizvodi-000-latest.xml">XML</a>'
        f'<a aria-label="CSV, {name}, proizvodi" href="{href}">CSV</a>'
        "</td>"
        "</tr>"
    )


def table_html(*rows):
    return (
        "<html><body>"
        '<table class="lj-cjenik-tablica"><thead><tr><th>Ljekarna</th></tr></thead>'
        f"<tbody>{''.join(rows)}</tbody></table>"
        "</body></html>"
    )


# --- the real branch CSV ---------------------------------------------------


def test_real_csv_full_file():
    """The full 2,801-row Varoš file parses; spot rows pin the contract."""
    crawler = make_crawler()
    content = VAROS_CSV_FILE.read_text(encoding="utf-8")
    products = crawler.parse_csv(content, delimiter=";")
    # Every published row carries a price, so nothing is dropped today.
    assert len(products) == 2801, f"expected 2801 products, got {len(products)}"
    by_id = {p.product_id: p for p in products}

    # C024672: price + unit price + anchor published; both barcode columns
    # empty -> the synthesized chain code (base contract).
    p = by_id["C024672"]
    assert p.product == "A313 KREMA S RETINIL PALMITATOM 50 g"
    assert p.price == Decimal("28.00")
    assert p.unit_price == Decimal("560.00")
    assert p.anchor_price == Decimal("28.00")
    assert p.barcode == "zadar:C024672"
    assert p.unit == "kg"
    assert p.quantity == "50 g"

    # C003423: a valid EAN in ean_barkod (barkod empty) -> the EAN wins.
    p = by_id["C003423"]
    assert p.barcode == "5021791708482"
    assert p.price == Decimal("0.07")
    # No unit price published -> the base unit_price = price fallback.
    assert p.unit_price == Decimal("0.07")

    # C002692: barkod carries a 7-digit internal code, not a GTIN ->
    # USE_CHAIN_ID_FOR_INVALID_GTIN exports the chain product ID.
    p = by_id["C002692"]
    assert p.barcode == "zadar:C002692"

    # C003867: barkod carries a non-numeric internal code ("UZT26C").
    p = by_id["C003867"]
    assert p.barcode == "zadar:C003867"

    # The chain publishes no availability and no sale flag on any row
    # (posebni_oblik_prodaje is "NE" on every measured row); bazna_cijena
    # is published on every row.
    for p in products:
        assert p.available is None
        assert p.special_price is None
        assert p.anchor_price is not None


def test_keep_row_drops_unpriced_rows():
    crawler = make_crawler()
    assert crawler.keep_row({"maloprodajna_cijena": "12,00"}) is True
    assert crawler.keep_row({"maloprodajna_cijena": ""}) is False
    assert crawler.keep_row({"maloprodajna_cijena": "x"}) is False
    assert crawler.keep_row({"maloprodajna_cijena": "0,00"}) is False


# --- the real index page ---------------------------------------------------


def test_index_real_capture():
    """The captured live index yields the 9 published branches."""
    crawler = make_crawler()
    html = INDEX_HTML_FILE.read_text(encoding="utf-8")
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 12))
    assert len(entries) == 9
    urls = [url for url, _store, _published in entries]
    store_ids = [store.store_id for _url, store, _published in entries]
    # One feed per branch; the branch codes are kept as published strings
    # with their leading zeros ("011", "019", ...).
    assert len(store_ids) == len(set(store_ids))
    assert set(store_ids) == {
        "019",
        "027",
        "035",
        "051",
        "060",
        "078",
        "094",
        "011",
        "021",
    }
    assert all(
        u.startswith("https://ljekarna-zadar.hr/cjenik/feed/proizvodi-") for u in urls
    )
    assert all(u.endswith("-latest.csv") for u in urls)
    # The XML feeds of the same branches are not downloaded.
    assert not any(u.endswith(".xml") for u in urls)
    # The publication date is the page's own "Objavljeno" cell, per branch.
    assert all(published == PUBLISHED for _url, _store, published in entries)


def test_index_store_metadata():
    """Store identity comes from the page: name, address, city, no invented
    coordinates or postcode."""
    crawler = make_crawler()
    html = INDEX_HTML_FILE.read_text(encoding="utf-8")
    entries = crawler.get_index_page(html, datetime.date(2026, 12, 12))
    by_id = {store.store_id: store for _url, store, _published in entries}
    varos = by_id["051"]
    assert varos.chain == "zadar"
    assert varos.name == "Ljekarna Varoš"
    assert varos.street_address == "Borelli 1"
    assert varos.city == "Zadar"
    # The page publishes no postcode and no coordinates; none are invented
    # (#93). The census addresses belong to the deferred geocoding step.
    assert varos.zipcode == ""
    assert varos.lat is None
    assert varos.lon is None
    prek = by_id["060"]
    assert prek.name == "Ljekarna Preko"
    assert prek.street_address == "Ive Mašine 4"
    assert prek.city == "Preko"


def test_index_link_validation():
    """Only https links on exactly ljekarna-zadar.hr under /cjenik/feed/
    with a -latest.csv name are accepted."""
    crawler = make_crawler()
    rows = (
        # Foreign host: an attacker-controlled page must not supply the CSV.
        row_html(
            "Tuđa", "Ulica 1, Zadar", "https://evil.example/x/proizvodi-099-latest.csv"
        )
        # Plain HTTP on the right host.
        + row_html(
            "HTTP",
            "Ulica 2, Zadar",
            "http://ljekarna-zadar.hr/cjenik/feed/proizvodi-098-latest.csv",
        )
        # Path traversal outside the feed directory.
        + row_html(
            "Traversal",
            "Ulica 3, Zadar",
            "https://ljekarna-zadar.hr/cjenik/feed/../../etc/proizvodi-097-latest.csv",
        )
        # A non-feed path on the right host.
        + row_html(
            "Arhiva",
            "Ulica 4, Zadar",
            "https://ljekarna-zadar.hr/cjenik/arhiva/proizvodi-096-latest.csv",
        )
        # The one valid link.
        + row_html("Varoš", "Borelli 1, Zadar", "/cjenik/feed/proizvodi-051-latest.csv")
    )
    entries = crawler.get_index_page(table_html(rows), datetime.date(2026, 12, 12))
    assert len(entries) == 1
    url, store, _published = entries[0]
    assert url == VAROS_URL
    assert store.store_id == "051"


def test_index_no_table_raises():
    crawler = make_crawler()
    with pytest.raises(ValueError):
        crawler.get_index_page(
            "<html><body><p>nema tablice</p></body></html>",
            datetime.date(2026, 12, 12),
        )


def test_index_row_without_csv_link_is_skipped():
    """A branch row whose date cell carries no CSV link is a temporary
    gap: skipped with a warning, the other branches still crawl."""
    crawler = make_crawler()
    no_link = (
        "<tr>"
        '<th scope="row">Napola<small>Ulica 1, Zadar</small></th>'
        "<td>Proizvodi</td>"
        '<td class="lj-cj-broj">5</td>'
        "<td>17.11.2026. u 13:36</td>"
        '<td class="lj-cj-datoteke"><a href="/cjenik/feed/proizvodi-099-latest.xml">XML</a></td>'
        "</tr>"
    )
    rows = no_link + row_html(
        "Varoš", "Borelli 1, Zadar", "/cjenik/feed/proizvodi-051-latest.csv"
    )
    entries = crawler.get_index_page(table_html(rows), datetime.date(2026, 12, 12))
    assert len(entries) == 1
    assert entries[0][1].store_id == "051"


def test_index_all_rows_without_links_raises():
    crawler = make_crawler()
    no_link = (
        "<tr>"
        '<th scope="row">Napola<small>Ulica 1, Zadar</small></th>'
        "<td>Proizvodi</td>"
        '<td class="lj-cj-broj">5</td>'
        "<td>17.11.2026. u 13:36</td>"
        '<td class="lj-cj-datoteke"></td>'
        "</tr>"
    )
    with pytest.raises(ValueError):
        crawler.get_index_page(table_html(no_link), datetime.date(2026, 12, 12))


def test_index_missing_date_cell_fails_closed():
    """A row without a parsable "Objavljeno" cell is an unexpected shape:
    the branch's prices would lose their provenance silently, so the page
    is a format break (fail closed), not a normal gap."""
    crawler = make_crawler()
    no_date = (
        "<tr>"
        '<th scope="row">Varoš<small>Borelli 1, Zadar</small></th>'
        "<td>Proizvodi</td>"
        '<td class="lj-cj-broj">5</td>'
        "<td></td>"
        '<td class="lj-cj-datoteke"><a href="/cjenik/feed/proizvodi-051-latest.csv">CSV</a></td>'
        "</tr>"
    )
    with pytest.raises(ValueError):
        crawler.get_index_page(table_html(no_date), datetime.date(2026, 12, 12))


def test_index_duplicate_branch_code_keeps_first():
    crawler = make_crawler()
    rows = row_html(
        "Varoš", "Borelli 1, Zadar", "/cjenik/feed/proizvodi-051-latest.csv"
    ) + row_html(
        "Varoš again", "Borelli 1, Zadar", "/cjenik/feed/proizvodi-051-latest.csv"
    )
    entries = crawler.get_index_page(table_html(rows), datetime.date(2026, 12, 12))
    assert len(entries) == 1
    assert entries[0][1].name == "Varoš"


# --- iter_stores (network mocked at fetch_text) ----------------------------


def robots_ok():
    return "User-agent: *\nDisallow: /private\n"


def test_iter_stores_yields_parsed_stores(monkeypatch):
    crawler = make_crawler()
    csv_text = VAROS_CSV_FILE.read_text(encoding="utf-8")
    pages = {
        "https://ljekarna-zadar.hr/robots.txt": robots_ok(),
        ZadarCrawler.INDEX_URL: table_html(
            row_html(
                "Ljekarna Varoš",
                "Borelli 1, Zadar",
                "/cjenik/feed/proizvodi-051-latest.csv",
            )
        ),
        VAROS_URL: csv_text,
    }

    def fake_fetch(url, **kwargs):
        if url not in pages:
            raise OSError(f"unexpected URL requested: {url}")
        return pages[url]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert len(stores) == 1
    store = stores[0]
    assert store.store_id == "051"
    assert store.name == "Ljekarna Varoš"
    assert len(store.items) == 2801
    # Per-price provenance (#581): the page's publication date and the
    # file URL are recorded — never guessed.
    assert all(p.published_date == PUBLISHED for p in store.items)
    assert all(p.source_url == VAROS_URL for p in store.items)
    assert all(p.source_file == "proizvodi-051-latest.csv" for p in store.items)


def test_iter_stores_keeps_stores_yielded_before_a_block(monkeypatch):
    """The cakovec/skupnjak rule: a branch that fails to download marks the
    chain incomplete, but the stores yielded before it are kept."""
    crawler = make_crawler()
    # A small valid CSV for the first branch, then a failing second branch.
    small_csv = VAROS_CSV_FILE.read_text(encoding="utf-8").splitlines()
    small_csv = "\n".join(small_csv[:4]) + "\n"  # header + 3 rows
    pages = {
        "https://ljekarna-zadar.hr/robots.txt": robots_ok(),
        ZadarCrawler.INDEX_URL: table_html(
            row_html("Prva", "Ulica 1, Zadar", "/cjenik/feed/proizvodi-051-latest.csv"),
            row_html(
                "Druga", "Ulica 2, Zadar", "/cjenik/feed/proizvodi-060-latest.csv"
            ),
        ),
        "https://ljekarna-zadar.hr/cjenik/feed/proizvodi-051-latest.csv": small_csv,
    }
    second_url = "https://ljekarna-zadar.hr/cjenik/feed/proizvodi-060-latest.csv"

    def fake_fetch(url, **kwargs):
        if url == second_url:
            raise OSError("download failed")
        if url not in pages:
            raise OSError(f"unexpected URL requested: {url}")
        return pages[url]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = crawler.iter_stores(datetime.date(2026, 12, 12))
    first = next(stores)  # the first branch is yielded complete
    assert first.name == "Prva"
    assert len(first.items) == 3
    with pytest.raises(CrawlerBlocked):
        next(stores)  # the second branch fails -> chain incomplete
    assert crawler.blocked is True


def test_robots_disallow_blocks_chain(monkeypatch):
    crawler = make_crawler()
    pages = {
        "https://ljekarna-zadar.hr/robots.txt": "User-agent: *\nDisallow: /\n",
        ZadarCrawler.INDEX_URL: table_html(
            row_html(
                "Varoš", "Borelli 1, Zadar", "/cjenik/feed/proizvodi-051-latest.csv"
            )
        ),
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_robots_403_blocks_chain(monkeypatch):
    """Regression (Luna review round 1 on PR #468): a robots.txt that the
    host refuses with 403 is an upstream ban, not a missing file. The
    fetch must go through the base client (shared request handling,
    politeness delay, 403-to-CrawlerBlocked) and propagate as
    CrawlerBlocked instead of silently allowing the crawl to proceed."""
    crawler = make_crawler()

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            # What BaseCrawler.fetch_text raises on a 403 (BLOCKED_STATUS).
            crawler.blocked = True
            raise CrawlerBlocked(f"zadar: blocked with HTTP 403 on {url}")
        raise OSError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_robots_missing_allows_all(monkeypatch):
    """A robots.txt that cannot be fetched publishes no rules: the crawl
    proceeds (the price lists are public downloads, NN 132/2026)."""
    crawler = make_crawler()
    csv_text = VAROS_CSV_FILE.read_text(encoding="utf-8").splitlines()
    csv_text = "\n".join(csv_text[:4]) + "\n"

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            raise OSError("no robots.txt")
        if url == ZadarCrawler.INDEX_URL:
            return table_html(
                row_html(
                    "Varoš", "Borelli 1, Zadar", "/cjenik/feed/proizvodi-051-latest.csv"
                )
            )
        if url == VAROS_URL:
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
    crawler = make_crawler()
    robots_url = "https://ljekarna-zadar.hr/robots.txt"
    csv_text = VAROS_CSV_FILE.read_text(encoding="utf-8").splitlines()
    csv_text = "\n".join(csv_text[:4]) + "\n"
    pages = {
        ZadarCrawler.INDEX_URL: table_html(
            row_html(
                "Varoš", "Borelli 1, Zadar", "/cjenik/feed/proizvodi-051-latest.csv"
            )
        ),
        VAROS_URL: csv_text,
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
    crawler = make_crawler()
    pages = {
        "https://ljekarna-zadar.hr/robots.txt": robots_ok(),
        ZadarCrawler.INDEX_URL: table_html(
            row_html(
                "Varoš", "Borelli 1, Zadar", "/cjenik/feed/proizvodi-051-latest.csv"
            )
        ),
    }

    def fake_fetch(url, **kwargs):
        if url == VAROS_URL:
            raise OSError("download failed")
        return pages[url]

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_malformed_branch_csv_marks_chain_incomplete(monkeypatch):
    crawler = make_crawler()
    pages = {
        "https://ljekarna-zadar.hr/robots.txt": robots_ok(),
        ZadarCrawler.INDEX_URL: table_html(
            row_html(
                "Varoš", "Borelli 1, Zadar", "/cjenik/feed/proizvodi-051-latest.csv"
            )
        ),
        VAROS_URL: "naziv_robe;sifra_robe\nA;1\n",  # missing required columns
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_index_without_recognized_links_marks_chain_incomplete(monkeypatch):
    crawler = make_crawler()
    pages = {
        "https://ljekarna-zadar.hr/robots.txt": robots_ok(),
        ZadarCrawler.INDEX_URL: "<html><body></body></html>",
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    with pytest.raises(CrawlerBlocked):
        list(crawler.iter_stores(datetime.date(2026, 12, 12)))
    assert crawler.blocked is True


def test_get_all_products_returns_list(monkeypatch):
    crawler = make_crawler()
    csv_text = VAROS_CSV_FILE.read_text(encoding="utf-8").splitlines()
    csv_text = "\n".join(csv_text[:4]) + "\n"
    pages = {
        "https://ljekarna-zadar.hr/robots.txt": robots_ok(),
        ZadarCrawler.INDEX_URL: table_html(
            row_html(
                "Varoš", "Borelli 1, Zadar", "/cjenik/feed/proizvodi-051-latest.csv"
            )
        ),
        VAROS_URL: csv_text,
    }
    monkeypatch.setattr(crawler, "fetch_text", lambda url, **kw: pages[url])
    stores = crawler.get_all_products(datetime.date(2026, 12, 12))
    assert isinstance(stores, list)
    assert len(stores) == 1


def test_main_block_runs(monkeypatch, capsys):
    """The __main__ block runs end to end on mocked fetches (the same
    pattern as the sibling adapters): it must not crash on stores[0]."""
    csv_text = VAROS_CSV_FILE.read_text(encoding="utf-8").splitlines()
    csv_text = "\n".join(csv_text[:4]) + "\n"
    pages = {
        "https://ljekarna-zadar.hr/robots.txt": robots_ok(),
        ZadarCrawler.INDEX_URL: table_html(
            row_html(
                "Varoš", "Borelli 1, Zadar", "/cjenik/feed/proizvodi-051-latest.csv"
            )
        ),
        VAROS_URL: csv_text,
    }

    def fake_fetch(self, url, **kwargs):
        return pages[url]

    # Patch the shared BaseCrawler.fetch_text (the same pattern as the
    # sibling adapters' main-block tests).
    monkeypatch.setattr(BaseCrawler, "fetch_text", fake_fetch)
    runpy.run_module("crawler.store.zadar", run_name="__main__")
    out = capsys.readouterr().out
    assert "Chain incomplete" not in out
    assert "No products" not in out
