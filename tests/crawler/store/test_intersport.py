"""Tests for the Intersport adapter (issue bureksirovic-web/cjena-hr#543).

Parser tests run against REAL published files under tests/fixtures/
(intersport/), downloaded 2026-12-07 from
https://www.intersport.hr/media/pricelist/hr_hr/2026-12-07/ — one webshop
and one store file, each a verbatim leading excerpt (BOM + header + the
first 10,000 data lines, cut at a verified row boundary) of the full file.
The maps are pinned to what the chain actually publishes: UTF-8 with BOM,
";" delimiter, comma decimal prices, and the NN 101/2026 10-column schema
with an anchor price (SIDRENA CIJENA), a free-text sale name (NAZIV POSEBNOG
OBLIKA, "Akcija" on sale rows) and an availability column (DOSTUPNOST,
dostupno/nedostupno).

The API and network paths are mocked; no test touches the network.
"""

import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from crawler.store import base
from crawler.store.base import CrawlerBlocked
from crawler.store.intersport import IntersportCrawler

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "intersport"
FIXTURE_FILES = [
    "WEBTRGOVINA_11421_WEB_LJUBLJANSKA_AVENIJA_2B_10020_ZAGREB_3183_07122026_0640.csv",
    "PRODAVAONICA_11373_ZAGREB_4_ARENA_VICE_VUKOVA_6_10000_ZAGREB_3179_07122026_0637.csv",
]

API_DAYS: list[dict] = [
    {
        "date": {"year": 2026, "month": 12, "day": 7},
        "files": [
            {
                "label": [],
                "fileName": "WEBTRGOVINA_11421_WEB_LJUBLJANSKA_AVENIJA_2B_10020_ZAGREB_3183_07122026_0640.csv",
                "url": "https://www.intersport.hr/media/pricelist/hr_hr/2026-12-07/WEBTRGOVINA_11421_WEB_LJUBLJANSKA_AVENIJA_2B_10020_ZAGREB_3183_07122026_0640.csv",
                "fileSizeBytes": 4349654,
                "isWebshop": True,
            },
            {
                "label": ["INTERSPORT ARENA ZAGREB, Vice Vukova 6, 10000 Zagreb"],
                "fileName": "PRODAVAONICA_11373_ZAGREB_4_ARENA_VICE_VUKOVA_6_10000_ZAGREB_3179_07122026_0637.csv",
                "url": "https://www.intersport.hr/media/pricelist/hr_hr/2026-12-07/PRODAVAONICA_11373_ZAGREB_4_ARENA_VICE_VUKOVA_6_10000_ZAGREB_3179_07122026_0637.csv",
                "fileSizeBytes": 4525088,
                "isWebshop": False,
            },
        ],
    },
    {
        "date": {"year": 2026, "month": 12, "day": 6},
        "files": [],
    },
]


@pytest.fixture(scope="module")
def crawler():
    return IntersportCrawler()


@pytest.fixture(scope="module")
def fixture_texts():
    """The raw text of both real files, as utf-8-sig (BOM stripped)."""
    return {
        name: (FIXTURES / name).read_text(encoding="utf-8-sig")
        for name in FIXTURE_FILES
    }


def test_chain_and_api_url():
    assert IntersportCrawler.CHAIN == "intersport"
    assert IntersportCrawler.API_URL == (
        "https://www.intersport.hr/api/intersport/shared/Api/fetchPriceLists"
    )


def test_fixtures_are_real_published_bytes():
    """Both fixtures start with the BOM and the NN 101/2026 header."""
    for name in FIXTURE_FILES:
        raw = (FIXTURES / name).read_bytes()
        assert raw[:3] == b"\xef\xbb\xbf", f"{name} must keep the BOM"
        header = raw[3:].split(b"\n", 1)[0].decode("utf-8")
        assert header.split(";") == [
            "NAZIV PROIZVODA",
            "ŠIFRA PROIZVODA",
            "MARKA PROIZVODA",
            "JEDINICA MJERE",
            "CIJENA ZA JEDINICU MJERE",
            "MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE",
            "NAZIV POSEBNOG OBLIKA",
            "SIDRENA CIJENA",
            "BARKOD",
            "DOSTUPNOST",
        ]


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_real_file_parses_every_kept_row(crawler, fixture_texts, name):
    """Every row with a usable price parses; nothing else is dropped."""
    import csv
    import io

    text = fixture_texts[name]
    products = crawler.parse_csv(text, delimiter=";")
    rows = list(csv.DictReader(io.StringIO(text), delimiter=";"))
    kept = [r for r in rows if crawler.keep_row(r)]
    assert len(products) == len(kept)
    assert len(kept) > 9000  # excerpts are 10,000 rows minus a few priceless


@pytest.mark.parametrize("name", FIXTURE_FILES)
def test_price_matches_the_published_value(crawler, fixture_texts, name):
    """Comma decimals parse to the published value."""
    import csv
    import io

    text = fixture_texts[name]
    rows = list(csv.DictReader(io.StringIO(text), delimiter=";"))
    products = crawler.parse_csv(text, delimiter=";")
    kept = [r for r in rows if crawler.keep_row(r)]
    for row, product in zip(kept, products):
        assert product.price == Decimal(
            row["MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE"].replace(",", ".")
        )


def test_unit_price_falls_back_to_price(crawler):
    """The unit price column is empty on nearly all rows; price is the fallback."""
    text = (FIXTURES / FIXTURE_FILES[0]).read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    # Every parsed row has a unit price (fallback included).
    assert all(p.unit_price is not None for p in products)
    # And on non-sale rows it equals the price.
    regular = [p for p in products if p.special_sale_type is None]
    assert regular
    assert all(p.unit_price == p.price for p in regular)


def test_anchor_price_is_mapped(crawler):
    """SIDRENA CIJENA maps to anchor_price (#507 depends on it)."""
    text = (FIXTURES / FIXTURE_FILES[0]).read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    # The anchor date is not published anywhere: never guessed.
    assert IntersportCrawler.ANCHOR_PRICE_DATE is None
    assert all(p.anchor_price_date is None for p in products)
    anchored = [p for p in products if p.anchor_price is not None]
    assert anchored


def test_sale_flag_and_special_price(crawler):
    """Sale rows carry "Akcija" and the published price becomes special_price."""
    text = (FIXTURES / FIXTURE_FILES[1]).read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    sale = [p for p in products if p.special_sale_type]
    assert sale
    assert {p.special_sale_type for p in sale} == {"Akcija"}
    for p in sale:
        # On sale rows the published price is the sale price (issue #37
        # neutral state), and the anchor price is above it.
        assert p.special_price == p.price
        assert p.anchor_price is None or p.anchor_price > p.price
    non_sale = [p for p in products if p.special_sale_type is None]
    assert non_sale
    assert all(p.special_price is None for p in non_sale)


def test_availability_is_mapped(crawler):
    """DOSTUPNOST maps to available: dostupno True, nedostupno False (#507/#509)."""
    webshop = crawler.parse_csv(
        (FIXTURES / FIXTURE_FILES[0]).read_text(encoding="utf-8-sig"),
        delimiter=";",
    )
    store = crawler.parse_csv(
        (FIXTURES / FIXTURE_FILES[1]).read_text(encoding="utf-8-sig"),
        delimiter=";",
    )
    # Webshop file: every row dostupno.
    assert webshop
    assert all(p.available is True for p in webshop)
    # Store file: both values appear.
    assert any(p.available is True for p in store)
    assert any(p.available is False for p in store)
    assert all(p.available is not None for p in store)


def test_priceless_rows_are_dropped(crawler):
    """Rows without any price are filtered, not parse errors."""
    assert (
        crawler.keep_row(
            {
                "MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE": "",
                "CIJENA ZA JEDINICU MJERE": "",
                "SIDRENA CIJENA": "",
            }
        )
        is False
    )
    assert (
        crawler.keep_row(
            {
                "MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE": "0",
                "CIJENA ZA JEDINICU MJERE": "",
                "SIDRENA CIJENA": "",
            }
        )
        is False
    )
    assert crawler.keep_row({"MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE": "9,99"}) is True


def test_barcode_preserved_and_not_scientific(crawler):
    text = (FIXTURES / FIXTURE_FILES[1]).read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    barcodes = [p.barcode for p in products]
    assert all(b and not b.startswith("intersport:") for b in barcodes)
    assert all(len(b) <= 50 for b in barcodes)


def test_get_pricelists_filters_by_date():
    crawler = IntersportCrawler()
    crawler.post_json = MagicMock(return_value=API_DAYS)
    files = crawler.get_pricelists(datetime.date(2026, 12, 7))
    assert len(files) == 2
    crawler.post_json = MagicMock(
        return_value=[{"date": {"year": 2026, "month": 12, "day": 6}, "files": []}]
    )
    with pytest.raises(ValueError, match="No Intersport price list for 2026-12-05"):
        crawler.get_pricelists(datetime.date(2026, 12, 5))


def test_parse_store_webshop_from_filename():
    crawler = IntersportCrawler()
    entry = API_DAYS[0]["files"][0]
    store = crawler.parse_store(entry, datetime.date(2026, 12, 7))
    assert store is not None
    assert store.chain == "intersport"
    assert store.store_id == "11421"
    assert store.store_type == "webshop"
    assert store.zipcode == "10020"
    assert store.city  # normalized, non-empty
    assert "LJUBLJANSKA" in store.street_address.upper()


def test_parse_store_from_label():
    crawler = IntersportCrawler()
    entry = API_DAYS[0]["files"][1]
    store = crawler.parse_store(entry, datetime.date(2026, 12, 7))
    assert store is not None
    assert store.store_id == "11373"
    assert store.store_type == "store"
    assert store.name == "INTERSPORT ARENA ZAGREB"
    assert store.street_address == "Vice Vukova 6"
    assert store.zipcode == "10000"
    assert store.city == "Zagreb"


def test_parse_store_rejects_wrong_date():
    crawler = IntersportCrawler()
    entry = API_DAYS[0]["files"][1]
    assert crawler.parse_store(entry, datetime.date(2026, 12, 6)) is None


def test_parse_store_rejects_unknown_kind():
    crawler = IntersportCrawler()
    entry = {
        "url": "https://www.intersport.hr/media/pricelist/hr_hr/2026-12-07/OUTLET_1_X_2_07122026_0637.csv",
        "label": [],
    }
    assert crawler.parse_store(entry, datetime.date(2026, 12, 7)) is None


def test_iter_stores_yields_stores_with_products(crawler, monkeypatch):
    """The full pipeline: API listing -> parse store -> download -> parse CSV."""
    crawler.post_json = MagicMock(return_value=API_DAYS)

    def fake_fetch_text(url, encodings=None, **kwargs):
        name = url.rsplit("/", 1)[-1]
        return (FIXTURES / name).read_text(encoding="utf-8-sig")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch_text)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 7)))
    assert len(stores) == 2
    assert all(store.items for store in stores)
    assert {store.store_type for store in stores} == {"webshop", "store"}


def test_403_is_a_challenge_not_a_ban():
    """Issue #92: Cloudflare intermittently challenges the API with a 403
    (measured 2026-12-08: CI runner 403, rig 200 minutes apart), so the
    adapter follows the Pevex precedent — no status is a ban, and 403 is
    retried like any other rate limit."""
    assert IntersportCrawler.BLOCKED_STATUS == frozenset()
    assert 403 in IntersportCrawler.RETRY_STATUS


def test_api_403_challenge_is_retried_then_succeeds(monkeypatch):
    """A challenge-403 on the API is retried, not treated as a ban."""
    slept: list[float] = []
    monkeypatch.setattr(base, "sleep", lambda s: slept.append(s))
    monkeypatch.setattr(base, "uniform", lambda _lo, _hi: 1.0)

    responses = [
        httpx.Response(403, headers={"server": "cloudflare"}),
        httpx.Response(200, json=API_DAYS),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    crawler = IntersportCrawler()
    crawler.client = httpx.Client(transport=httpx.MockTransport(handler))

    assert crawler.post_json(IntersportCrawler.API_URL, {}) == API_DAYS
    assert crawler.blocked is False
    assert len(slept) >= 1  # backed off between the two attempts


def test_sustained_403_exhausts_retries_and_fails_without_banning(monkeypatch):
    """A persistent 403 still ends the chain — with the last status, not a
    CrawlerBlocked — so the ban machinery stays available for real bans."""
    monkeypatch.setattr(base, "sleep", lambda _s: None)
    monkeypatch.setattr(base, "uniform", lambda _lo, _hi: 1.0)

    crawler = IntersportCrawler()
    crawler.client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(403, headers={"server": "cloudflare"})
        )
    )

    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        crawler.post_json(IntersportCrawler.API_URL, {}, attempts=2)

    assert exc_info.value.response.status_code == 403
    assert crawler.blocked is False
    assert not isinstance(exc_info.value, CrawlerBlocked)
