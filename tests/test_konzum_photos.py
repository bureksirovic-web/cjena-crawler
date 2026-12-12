"""Offline tests for scripts/konzum_photos.py (cjena-crawler#307).

Fixture contract from the implementation guide (crawler-307): four cached
HTML/meta pairs created via ``cache_paths()``, rows A/B/C/D with gtin13/sku/
image variants, SKU map ``{"B": "5012345678900"}``, mocked HTTP with valid
JPEG bytes, and the three VALID codes (4006381333931, 5012345678900,
5901234123457) as the eligible EANs. Expected: pages=4, with_image_url=3,
downloaded=2, keyed=2, coverage=2/3 (66.67%); exactly two image GETs; two
indexed rows with source="konzum". A rerun against unchanged storage must
download 0 and make zero additional GETs.

Note on row C: its gtin13 4006381333932 FAILS the GS1 check digit
(4006381333931 is the valid sibling), so per the "reject invalid
checksums" rule row C yields no candidate — this is what makes
downloaded=2 out of with_image_url=3 pages. Row D has a valid EAN but no
image on the page, which is the shortfall below 70% the report must explain.

No test touches the live network (httpx.MockTransport), a real database
(monkeypatched asyncpg.connect) or the repository working tree (tmp_path).
Images are generated at runtime with Pillow — never committed fixtures.
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path

import httpx
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from crawler.store.locator import LocatorHttp  # noqa: E402
from scripts import konzum_facts as kf  # noqa: E402
from scripts import photo_store_dryrun as psdr  # noqa: E402

_SCRIPT = REPO_ROOT / "scripts" / "konzum_photos.py"
_spec = importlib.util.spec_from_file_location("konzum_photos", _SCRIPT)
assert _spec is not None and _spec.loader is not None
kp = importlib.util.module_from_spec(_spec)
# Register BEFORE exec: @dataclass resolves string annotations via
# sys.modules[cls.__module__], which must exist during exec_module.
sys.modules["konzum_photos"] = kp
_spec.loader.exec_module(kp)

# -- fixture constants (guide's table) ---------------------------------------

EAN_A = "4006381333931"  # row A: valid page EAN + JSON-LD image
EAN_B = "5012345678900"  # row B: valid via sku map + og:image only
EAN_C = "4006381333932"  # row C: INVALID check digit (trap) + JSON-LD image
EAN_D = "5901234123457"  # row D: valid page EAN, no image on page
SKU_MAP = {"B": EAN_B}
ELIGIBLE_EANS = {EAN_A, EAN_B, EAN_D}  # "the three valid codes above"

URL_A = "https://www.konzum.hr/web/products/proizvod-a"
URL_B = "https://www.konzum.hr/web/products/proizvod-b"
URL_C = "https://www.konzum.hr/web/products/proizvod-c"
URL_D = "https://www.konzum.hr/web/products/proizvod-d"

IMG_A = "https://img.example/a.jpg"
IMG_B = "https://img.example/b.jpg"
IMG_C = "https://img.example/c.jpg"


# -- helpers ------------------------------------------------------------------


def _jpeg_bytes(color: tuple[int, int, int] = (30, 30, 200)) -> bytes:
    """Runtime-generated JPEG bytes (never a committed fixture)."""
    buf = io.BytesIO()
    Image.new("RGB", (80, 60), color).save(buf, format="JPEG")
    return buf.getvalue()


def _noise_jpeg_bytes(size: tuple[int, int] = (80, 60)) -> bytes:
    """High-entropy JPEG bytes (deterministic pseudo-random pixels).

    A solid-color JPEG compresses to ~700 bytes, so truncating it loses
    even the header. High-entropy scan data leaves the header readable
    after truncation (``Image.open`` + ``.size`` succeed) while a full
    decode fails — the stale-cache state the coverage count must reject
    (Luna FIX, PR #483). Never a committed fixture.
    """
    raw = bytearray(size[0] * size[1] * 3)
    seed = 12345
    for i in range(len(raw)):
        seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
        raw[i] = seed & 0xFF
    buf = io.BytesIO()
    Image.frombytes("RGB", size, bytes(raw)).save(buf, format="JPEG")
    return buf.getvalue()


def _product_jsonld(
    sku: str | None = None, gtin13: str | None = None, image: str | None = None
) -> str:
    d: dict[str, object] = {"@type": "Product", "name": f"Proizvod {sku or '?'}"}
    if sku is not None:
        d["sku"] = sku
    if gtin13 is not None:
        d["gtin13"] = gtin13
    if image is not None:
        d["image"] = image
    return (
        '<script type="application/ld+json">'
        + json.dumps(d, ensure_ascii=False)
        + "</script>"
    )


def _html_a() -> str:
    return _product_jsonld(sku="A", gtin13=EAN_A, image=IMG_A)


def _html_b() -> str:
    return _product_jsonld(sku="B") + f'<meta property="og:image" content="{IMG_B}">'


def _html_c() -> str:
    return _product_jsonld(sku="C", gtin13=EAN_C, image=IMG_C)


def _html_d() -> str:
    return _product_jsonld(sku="D", gtin13=EAN_D)


def _write_cached_page(cache_dir: Path, url: str, html: str) -> None:
    """Create one cached HTML/meta pair via cache_paths(), status=200."""
    html_path, meta_path = kf.cache_paths(cache_dir, url)
    meta_path.write_text(
        json.dumps(
            {
                "url": url,
                "status": 200,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
            }
        ),
        encoding="utf-8",
    )
    html_path.write_text(html, encoding="utf-8")


class _FakeConn:
    """Minimal asyncpg stand-in: records execute() calls, never touches a DB."""

    def __init__(self) -> None:
        self.executes: list[tuple[str, tuple]] = []

    async def execute(self, sql: str, *args: object) -> str:
        self.executes.append((sql, args))
        return "OK"

    async def fetch(self, sql: str, *args: object) -> list[dict]:  # pragma: no cover
        self.executes.append((sql, args))
        return []

    async def close(self) -> None:
        return None


def _mock_transport(
    routes: Mapping[str, bytes | str],
    image_gets: list[str],
    all_gets: list[str] | None = None,
):
    """httpx.MockTransport serving ``routes``; records every image GET."""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if all_gets is not None:
            all_gets.append(url)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        if url.endswith(".jpg"):
            image_gets.append(url)
        payload = routes.get(url)
        if payload is None:
            return httpx.Response(404, text="not found")
        if isinstance(payload, str):
            return httpx.Response(200, text=payload)
        return httpx.Response(200, content=payload)

    return httpx.MockTransport(handler)


# ---------------------------------------------------------------------------
# The guide's contract test.
# ---------------------------------------------------------------------------


def test_cached_konzum_photos_coverage_and_rerun(tmp_path, monkeypatch):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    _write_cached_page(cache_dir, URL_A, _html_a())
    _write_cached_page(cache_dir, URL_B, _html_b())
    _write_cached_page(cache_dir, URL_C, _html_c())
    _write_cached_page(cache_dir, URL_D, _html_d())

    # Sanity: the fixture really has one invalid-checksum EAN (row C).
    assert kf.ean_check_digit_ok(EAN_A)
    assert kf.ean_check_digit_ok(EAN_B)
    assert kf.ean_check_digit_ok(EAN_D)
    assert not kf.ean_check_digit_ok(EAN_C)

    image_gets: list[str] = []
    all_gets: list[str] = []
    routes = {
        IMG_A: _jpeg_bytes((200, 30, 30)),
        IMG_B: _jpeg_bytes(),
        IMG_C: _jpeg_bytes((30, 200, 30)),
    }
    transport = _mock_transport(routes, image_gets, all_gets)
    http = LocatorHttp(log_path=None, transport=transport, min_interval=0)

    photo_root = tmp_path / "photos"
    fake = _FakeConn()

    async def fake_connect(dsn, *args, **kwargs):
        return fake

    monkeypatch.setattr(psdr.asyncpg, "connect", fake_connect)

    stats = asyncio.run(
        kp.run(
            cache_dir=cache_dir,
            photo_root=photo_root,
            staging_dsn="postgresql:///fake-staging",
            eligible_eans=set(ELIGIBLE_EANS),
            sku_map=dict(SKU_MAP),
            staging_image_urls={},
            http=http,
            allow_tmp_root=True,
        )
    )

    # -- guide's expected numbers -------------------------------------------
    assert stats["pages"] == 4
    assert stats["with_image_url"] == 3
    assert stats["downloaded"] == 2
    assert stats["keyed"] == 2
    assert stats["coverage"] == "2/3 (66.67%)"
    assert stats["coverage_numerator"] == 2
    assert stats["coverage_denominator"] == 3

    # Exactly two image GETs: a.jpg (row A) and b.jpg (row B via sku map).
    # c.jpg is never fetched (row C's EAN fails the check digit); row D has
    # no image. robots.txt GETs are not image GETs.
    assert len(image_gets) == 2
    assert set(image_gets) == {IMG_A, IMG_B}

    # Two indexed rows with source="konzum".
    upserts = [args for sql, args in fake.executes if sql == psdr.PHOTO_UPSERT_SQL]
    assert len(upserts) == 2
    assert all(args[1] == "konzum" for args in upserts)
    assert {args[0] for args in upserts} == {EAN_A, EAN_B}

    # -- rerun against unchanged storage ------------------------------------
    fake2 = _FakeConn()

    async def fake_connect2(dsn, *args, **kwargs):
        return fake2

    monkeypatch.setattr(psdr.asyncpg, "connect", fake_connect2)
    gets_before = len(image_gets)
    total_before = len(all_gets)
    stats2 = asyncio.run(
        kp.run(
            cache_dir=cache_dir,
            photo_root=photo_root,
            staging_dsn="postgresql:///fake-staging",
            eligible_eans=set(ELIGIBLE_EANS),
            sku_map=dict(SKU_MAP),
            staging_image_urls={},
            http=http,  # same client: robots already cached, zero extra GETs
            allow_tmp_root=True,
        )
    )
    assert stats2["downloaded"] == 0
    assert len(image_gets) == gets_before  # zero additional image GETs
    assert len(all_gets) == total_before  # zero additional GETs at all
    assert stats2["coverage"] == stats["coverage"]  # unchanged coverage
    upserts2 = [args for sql, args in fake2.executes if sql == psdr.PHOTO_UPSERT_SQL]
    assert len(upserts2) == 2  # idempotent staging upserts
    http.close()


# ---------------------------------------------------------------------------
# Edge cases the reviewer will check.
# ---------------------------------------------------------------------------


def test_image_url_priority_staging_then_jsonld_then_og(tmp_path):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    # Row with JSON-LD image AND og:image: JSON-LD wins (no staging pointer).
    _write_cached_page(
        cache_dir,
        URL_A,
        _html_a() + f'<meta property="og:image" content="{IMG_B}">',
    )
    # Row with only og:image.
    _write_cached_page(cache_dir, URL_B, _html_b())

    coll = kp.collect_candidates(cache_dir, SKU_MAP, {})
    by_ean = {c.ean: c for c in coll.candidates}
    assert by_ean[EAN_A].image_url == IMG_A  # JSON-LD beats og:image
    assert by_ean[EAN_A].image_source == "jsonld"
    assert by_ean[EAN_B].image_url == IMG_B  # og:image fallback
    assert by_ean[EAN_B].image_source == "og_image"

    # A staging pointer for EAN_A wins over the page's JSON-LD image.
    coll2 = kp.collect_candidates(
        cache_dir, SKU_MAP, {EAN_A: "https://staging.example/a2.jpg"}
    )
    by_ean2 = {c.ean: c for c in coll2.candidates}
    assert by_ean2[EAN_A].image_url == "https://staging.example/a2.jpg"
    assert by_ean2[EAN_A].image_source == "staging"


def test_page_ean_wins_over_conflicting_sku_and_invalid_checksum_rejected(tmp_path):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    # Valid page EAN (A) with a sku that the map resolves to a DIFFERENT
    # valid EAN: the page EAN wins (match_ean contract, reused unchanged).
    _write_cached_page(cache_dir, URL_A, _html_a())
    # Invalid-checksum page EAN (C) with sku "C" absent from the map: no
    # candidate (checksum rejected, no sku fallback).
    _write_cached_page(cache_dir, URL_C, _html_c())
    # Invalid-checksum page EAN but a valid sku in the map: sku fallback.
    bad_ean_html = _product_jsonld(sku="B", gtin13=EAN_C, image=IMG_A)
    _write_cached_page(cache_dir, URL_B, bad_ean_html)

    coll = kp.collect_candidates(cache_dir, {"B": EAN_B}, {})
    by_ean = {c.ean: c for c in coll.candidates}
    assert by_ean[EAN_A].match_method == "page_ean"  # page EAN wins over sku
    assert EAN_B in by_ean  # invalid page EAN fell back to the sku map
    assert by_ean[EAN_B].match_method == "chain_sku"
    assert EAN_C not in by_ean  # invalid checksum with no sku -> rejected


def test_duplicate_ean_candidates_store_one_original(tmp_path):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    # Two cached pages that match the SAME valid EAN: one candidate, one
    # stored original.
    _write_cached_page(cache_dir, URL_A, _html_a())
    _write_cached_page(cache_dir, URL_D, _html_a())  # same EAN + image as A

    coll = kp.collect_candidates(cache_dir, {}, {})
    assert [c.ean for c in coll.candidates] == [EAN_A]

    photo_root = tmp_path / "photos"
    image_gets: list[str] = []
    transport = _mock_transport({IMG_A: _jpeg_bytes()}, image_gets)
    http = LocatorHttp(log_path=None, transport=transport, min_interval=0)
    store = kp.PhotoStore(photo_root, http=http, allow_tmp_root=True)
    records, downloaded, _failed = kp.fetch_photos(store, coll.candidates)
    assert downloaded == 1
    originals = list((photo_root / "konzum").glob(f"{EAN_A}.*"))
    assert len(originals) == 1
    store.close()
    http.close()


def test_robots_refusal_skips_host(tmp_path):
    """A host whose robots.txt disallows everything is never content-fetched
    (LocatorBlocked); other hosts keep working."""
    image_gets: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = request.url.host
        if request.url.path == "/robots.txt":
            body = (
                "User-agent: *\nDisallow: /\n"
                if host == "blocked.example"
                else "User-agent: *\nDisallow:\n"
            )
            return httpx.Response(200, text=body)
        image_gets.append(url)
        return httpx.Response(200, content=_jpeg_bytes())

    photo_root = tmp_path / "photos"
    http = LocatorHttp(
        log_path=None, transport=httpx.MockTransport(handler), min_interval=0
    )
    store = kp.PhotoStore(photo_root, http=http, allow_tmp_root=True)
    candidates = [
        kp.Candidate(
            ean=EAN_A,
            image_url="https://blocked.example/a.jpg",
            image_source="jsonld",
            page_url=URL_A,
            match_method="page_ean",
        ),
        kp.Candidate(
            ean=EAN_D,
            image_url="https://ok.example/d.jpg",
            image_source="jsonld",
            page_url=URL_D,
            match_method="page_ean",
        ),
    ]
    records, downloaded, failed = kp.fetch_photos(store, candidates)
    assert downloaded == 1
    assert [r.ean for r in records] == [EAN_D]
    assert image_gets == ["https://ok.example/d.jpg"]  # blocked host: no GET
    assert failed and failed[0][0] == "blocked.example"
    store.close()
    http.close()


def test_corrupt_image_never_counts(tmp_path):
    """Non-image bytes raise PhotoStoreError: no record, no file, not counted."""
    image_gets: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        image_gets.append(url)
        return httpx.Response(200, content=b"this is not an image at all")

    photo_root = tmp_path / "photos"
    http = LocatorHttp(
        log_path=None, transport=httpx.MockTransport(handler), min_interval=0
    )
    store = kp.PhotoStore(photo_root, http=http, allow_tmp_root=True)
    candidates = [
        kp.Candidate(
            ean=EAN_A,
            image_url="https://img.example/a.jpg",
            image_source="jsonld",
            page_url=URL_A,
            match_method="page_ean",
        )
    ]
    records, downloaded, failed = kp.fetch_photos(store, candidates)
    assert records == []
    assert downloaded == 0
    assert len(failed) == 1  # reported, but never counted as a photo
    assert not (photo_root / "konzum" / f"{EAN_A}.jpg").exists()
    store.close()
    http.close()


def test_empty_denominator_reports_na():
    num, den = kp.measure_coverage(set(), {EAN_A})
    assert num is None
    assert den is None
    assert kp.format_coverage(num, den) == "N/A"


def test_missing_staging_pointer_still_extracts_from_cached_html(tmp_path):
    """No staging product_info row for the EAN: the candidate still comes
    from the cached HTML (this is the main test's mode; asserted explicitly)."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    _write_cached_page(cache_dir, URL_A, _html_a())

    coll = kp.collect_candidates(cache_dir, {}, {})
    assert len(coll.candidates) == 1
    assert coll.candidates[0].image_url == IMG_A
    assert coll.candidates[0].image_source == "jsonld"


# ---------------------------------------------------------------------------
# Luna FIX round (PR #483): malformed image URLs must not become failed
# candidates — validate with urlsplit (http/https + hostname) and fall
# through to the next usable source.
# ---------------------------------------------------------------------------


def test_extract_og_image_skips_malformed_and_returns_valid():
    """RED-FIRST proof for PR #483 (Luna finding): the FIRST ``og:image``
    is malformed (``httpx://broken/x.jpg``) and a LATER one is valid
    (``https://ok/y.jpg``). The old ``startswith("http")`` check accepted
    the malformed value and stopped; the urlsplit-based fix must skip it
    and return the first VALID http(s) URL with a hostname. "First match
    wins" among accepted values is preserved."""
    html = (
        '<meta property="og:image" content="httpx://broken/x.jpg">'
        '<meta property="og:image" content="https://ok/y.jpg">'
    )
    assert kp.extract_og_image(html) == "https://ok/y.jpg"
    # A bare "http" (no hostname) is malformed too: skipped the same way.
    html2 = (
        '<meta property="og:image" content="http">'
        '<meta content="ftp://nope/z.jpg" property="og:image">'
        '<meta property="og:image" content="http://ok2/w.jpg">'
    )
    assert kp.extract_og_image(html2) == "http://ok2/w.jpg"
    # Every og:image malformed -> None (caller falls through, no candidate).
    html3 = '<meta property="og:image" content="httpx://broken/x.jpg">'
    assert kp.extract_og_image(html3) is None


def test_is_valid_image_url_rejects_malformed():
    assert not kp.is_valid_image_url("httpx://nope")
    assert not kp.is_valid_image_url("http")
    assert not kp.is_valid_image_url("https:///no-host")
    assert not kp.is_valid_image_url("ftp://img.example/a.jpg")
    assert not kp.is_valid_image_url("//img.example/a.jpg")
    assert not kp.is_valid_image_url("")
    # Review S2: urlsplit parses the port lazily, so an invalid port must
    # be probed explicitly (httpx.InvalidURL escapes the except clauses).
    assert not kp.is_valid_image_url("http://host:notaport/x.jpg")
    assert kp.is_valid_image_url("http://host:8080/x.jpg")
    assert kp.is_valid_image_url("http://img.example/a.jpg")
    assert kp.is_valid_image_url("https://img.example/a.jpg")


def test_invalid_port_url_falls_through_and_is_never_fetched(tmp_path):
    """Review S2 regression: ``http://host:notaport/x.jpg`` is rejected by
    the validator, the candidate falls through to the next usable source
    (or is skipped), and it is never fetched — one such cached URL must not
    kill the run."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    # JSON-LD image has an invalid port -> falls through to og:image.
    bad = _product_jsonld(sku="E", gtin13=EAN_A, image="http://host:notaport/x.jpg")
    _write_cached_page(
        cache_dir, URL_A, bad + f'<meta property="og:image" content="{IMG_B}">'
    )
    # Only source is an invalid port -> no candidate, no crash.
    _write_cached_page(
        cache_dir,
        URL_D,
        _product_jsonld(sku="F", gtin13=EAN_D, image="http://host:x/y.jpg"),
    )

    coll = kp.collect_candidates(cache_dir, {}, {})
    assert [c.ean for c in coll.candidates] == [EAN_A]
    assert coll.candidates[0].image_url == IMG_B
    assert coll.candidates[0].image_source == "og_image"

    # A directly-constructed invalid-port candidate is reported and skipped
    # without any HTTP GET (it never reaches LocatorHttp.fetch).
    gets: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        gets.append(str(request.url))
        return httpx.Response(200, content=_jpeg_bytes())

    photo_root = tmp_path / "photos"
    http = LocatorHttp(
        log_path=None, transport=httpx.MockTransport(handler), min_interval=0
    )
    store = kp.PhotoStore(photo_root, http=http, allow_tmp_root=True)
    records, downloaded, failed = kp.fetch_photos(
        store,
        [
            kp.Candidate(
                ean=EAN_A,
                image_url="http://host:notaport/x.jpg",
                image_source="jsonld",
                page_url=URL_A,
                match_method="page_ean",
            )
        ],
    )
    assert records == []
    assert downloaded == 0
    assert len(failed) == 1
    assert failed[0][3] == "invalid_image_url"
    assert gets == []  # no image GET at all; run survives
    store.close()
    http.close()


def test_malformed_jsonld_image_falls_back_to_og_image(tmp_path):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    # JSON-LD image malformed ("httpx://nope") -> og:image is used instead.
    bad = _product_jsonld(sku="E", gtin13=EAN_A, image="httpx://nope")
    _write_cached_page(
        cache_dir, URL_A, bad + f'<meta property="og:image" content="{IMG_B}">'
    )
    # All page image sources malformed -> no candidate for that EAN.
    _write_cached_page(
        cache_dir, URL_D, _product_jsonld(sku="F", gtin13=EAN_D, image="http")
    )

    coll = kp.collect_candidates(cache_dir, {}, {})
    assert [c.ean for c in coll.candidates] == [EAN_A]
    assert coll.candidates[0].image_url == IMG_B
    assert coll.candidates[0].image_source == "og_image"
    # with_image_url counts only pages with a USABLE page image.
    assert coll.with_image_url == 1


def test_malformed_staging_pointer_falls_back_to_page_image(tmp_path):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    _write_cached_page(cache_dir, URL_A, _html_a())
    # Staging pointer malformed -> the page's JSON-LD image wins instead.
    coll = kp.collect_candidates(cache_dir, {}, {EAN_A: "httpx://nope"})
    assert len(coll.candidates) == 1
    assert coll.candidates[0].image_url == IMG_A
    assert coll.candidates[0].image_source == "jsonld"


def test_staging_only_image_yields_candidate_without_page_image(tmp_path):
    """Regression test for PR #483 (Luna finding): a cached page with a
    valid EAN but NO JSON-LD image and NO og:image must STILL produce a
    candidate when staging holds a valid image_url for that EAN.

    The bug: the staging lookup happened AFTER the ``not page_image``
    skip, so pages whose image existed only in staging were dropped even
    though the documented priority is "staging wins" — the staging pointer
    must be resolved BEFORE the page-image check.
    """
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    # Row D: valid page EAN (via gtin13), but NO image on the page at all:
    # no JSON-LD image key, no og:image meta.
    _write_cached_page(cache_dir, URL_D, _html_d())

    staging_url = "https://staging.example/d-only.jpg"
    coll = kp.collect_candidates(cache_dir, {}, {EAN_D: staging_url})
    assert [c.ean for c in coll.candidates] == [EAN_D]
    cand = coll.candidates[0]
    assert cand.image_url == staging_url
    assert cand.image_source == "staging"
    assert cand.match_method == "page_ean"
    # A staging-only page has NO usable page image URL: with_image_url must
    # NOT increment (documented meaning: pages with a usable PAGE image).
    assert coll.with_image_url == 0


def test_fetch_photos_skips_invalid_url_without_get(tmp_path):
    """A directly-constructed candidate with a malformed URL is reported
    (invalid_image_url) and never requested."""
    gets: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        gets.append(str(request.url))
        return httpx.Response(200, content=_jpeg_bytes())

    photo_root = tmp_path / "photos"
    http = LocatorHttp(
        log_path=None, transport=httpx.MockTransport(handler), min_interval=0
    )
    store = kp.PhotoStore(photo_root, http=http, allow_tmp_root=True)
    candidates = [
        kp.Candidate(
            ean=EAN_A,
            image_url="httpx://nope",
            image_source="jsonld",
            page_url=URL_A,
            match_method="page_ean",
        )
    ]
    records, downloaded, failed = kp.fetch_photos(store, candidates)
    assert records == []
    assert downloaded == 0
    assert len(failed) == 1
    assert failed[0][3] == "invalid_image_url"
    assert gets == []  # no image GET at all
    store.close()
    http.close()


def test_stale_corrupt_cached_original_not_counted_in_coverage(tmp_path, monkeypatch):
    """Regression test for PR #483 (Luna finding): a rerun must not report
    coverage for photos that are no longer stored as valid images.

    PhotoStore's cache hit fires whenever the file exists, WITHOUT
    re-validating the on-disk original. A truncated original passes the
    header-only check inside ``_record_from_file`` (``Image.open`` +
    ``.size``) but fails a full decode. Coverage must count only photos
    CONFIRMED stored — a readable image on disk — AND whose staging upsert
    succeeded (``write_staging_rows`` raises on failure, so reaching the
    count at all means every upsert succeeded).
    """
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    _write_cached_page(cache_dir, URL_A, _html_a())

    image_gets: list[str] = []
    routes = {IMG_A: _noise_jpeg_bytes()}
    transport = _mock_transport(routes, image_gets)
    http = LocatorHttp(log_path=None, transport=transport, min_interval=0)

    photo_root = tmp_path / "photos"
    fake = _FakeConn()

    async def fake_connect(dsn, *args, **kwargs):
        return fake

    monkeypatch.setattr(psdr.asyncpg, "connect", fake_connect)

    # First run: the valid photo downloads and stores normally.
    stats = asyncio.run(
        kp.run(
            cache_dir=cache_dir,
            photo_root=photo_root,
            staging_dsn="postgresql:///fake-staging",
            eligible_eans={EAN_A},
            sku_map={},
            staging_image_urls={},
            http=http,
            allow_tmp_root=True,
        )
    )
    assert stats["downloaded"] == 1
    assert stats["coverage_numerator"] == 1

    # Stale the cached original: truncate the scan data. The header stays
    # readable but a full decode fails — exactly the state a cache hit
    # counts without re-validating.
    (original,) = list((photo_root / "konzum").glob(f"{EAN_A}.*"))
    data = original.read_bytes()
    corrupt = data[: len(data) // 2]
    # Self-check: the corrupted file MUST be the stale state this test
    # claims — header parses, full decode fails. If a future Pillow
    # changes this, the test fails here loudly instead of silently
    # testing nothing.
    with Image.open(io.BytesIO(corrupt)) as img:
        assert img.size == (80, 60), "truncation lost the header; fixture stale"
        try:
            img.load()
        except Exception:
            pass
        else:
            raise AssertionError("truncated file still decodes; not stale")
    original.write_bytes(corrupt)

    # Rerun: the cached original is corrupt; the thumb is still valid, so
    # the cache hit returns a record WITHOUT re-validating the original.
    fake2 = _FakeConn()

    async def fake_connect2(dsn, *args, **kwargs):
        return fake2

    monkeypatch.setattr(psdr.asyncpg, "connect", fake_connect2)
    gets_before = len(image_gets)
    stats2 = asyncio.run(
        kp.run(
            cache_dir=cache_dir,
            photo_root=photo_root,
            staging_dsn="postgresql:///fake-staging",
            eligible_eans={EAN_A},
            sku_map={},
            staging_image_urls={},
            http=http,
            allow_tmp_root=True,
        )
    )

    # The stale cached original must NOT count toward coverage.
    assert stats2["coverage_numerator"] == 0
    assert stats2["coverage"] == "0/1 (0.00%)"
    # Coverage-only fix: no re-download; the cache hit still stands.
    assert len(image_gets) == gets_before
    # The stale record is still upserted (additive, idempotent) but
    # excluded from the reported coverage, with a warning naming the EAN.
    upserts2 = [args for sql, args in fake2.executes if sql == psdr.PHOTO_UPSERT_SQL]
    assert {args[0] for args in upserts2} == {EAN_A}
    assert any(EAN_A in w and "stale" in w.lower() for w in stats2["warnings"])
    # The shortfall explanation must not claim "no_image_on_page" for an
    # EAN whose page DOES have an image: the honest bucket is the stale one.
    assert stats2["shortfall"].get(EAN_A) == "stale_cached_original"
    http.close()
