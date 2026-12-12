"""Tests for the photo-store foundation (issue #388, epic #306 items 1–5).

Coverage map (ticket acceptance criterion 1):

* robots refusal skips the host          -> test_robots_disallow_skips_host
* rate limiter <= 1 req/s per host       -> test_rate_limiter_at_most_one_req_per_second
* same sha256 not rewritten              -> test_same_sha256_not_rewritten /
                                            test_changed_bytes_are_rewritten
* OFF wins over chain                    -> test_off_wins_over_chain /
                                            test_off_blocked_falls_back_to_chain
* store layout / thumbnails / progress   -> test_original_and_thumb_paths /
                                            test_thumb_constraints /
                                            test_progress_jsonl_records_fetches /
                                            test_store_is_resumable_across_instances
* product_photo table                    -> test_product_photo_migration_applies /
                                            test_ddl_in_psql_module_and_migration_agree
* photo API (thin route)                 -> test_photo_api_* (TestClient)

No test touches the live network (httpx.MockTransport) or the repository
working tree (tmp_path roots). The DB-backed tests provision a scratch
database via tests/_db_provision.py (scratch naming cjena_scratchdb_<pid>_
<rand>; never DB ``cjena``, never the rig's 5432 cluster) and SKIP with a
visible count when no local postgres is reachable.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path

import pytest
from PIL import Image

from crawler.store.locator import LocatorBlocked, LocatorHttp
from crawler.store.photo_store import (
    OFF_IMAGE_LICENSE,
    OFF_IMAGE_LICENSE_UNCONFIRMED,
    OFF_SOURCE,
    PhotoStore,
    PhotoStoreError,
    find_stored_photo,
)

EAN = "9008700124195"
OTHER_EAN = "9008700145268"

REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_FILE = (
    REPO_ROOT / "service" / "db" / "migrations" / "2026-12-11_product_photo.sql"
)
PSQL_FILE = REPO_ROOT / "service" / "db" / "psql.sql"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _png_bytes(width: int = 80, height: int = 60) -> bytes:
    """Runtime-generated image bytes (never a committed fixture — AC3)."""
    import io

    buf = io.BytesIO()
    Image.new("RGB", (width, height), (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _jpeg_bytes(width: int = 80, height: int = 60) -> bytes:
    import io

    buf = io.BytesIO()
    Image.new("RGB", (width, height), (30, 30, 200)).save(buf, format="JPEG")
    return buf.getvalue()


def _mock_transport(
    routes: Mapping[str, bytes | str], *, robots: Mapping[str, str] | None = None
):
    """Build an httpx.MockTransport serving ``routes`` (path -> bytes/text).

    ``robots`` maps host -> robots.txt body; a host without an entry serves
    an allow-all robots.txt. Every served response is 200; unknown paths 404.
    """
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        host = request.url.host
        if request.url.path == "/robots.txt":
            body = (robots or {}).get(host, "User-agent: *\nDisallow:\n")
            return httpx.Response(200, text=body)
        payload = routes.get(url)
        if payload is None:
            return httpx.Response(404, text="not found")
        if isinstance(payload, str):
            return httpx.Response(200, text=payload)
        return httpx.Response(200, content=payload)

    return httpx.MockTransport(handler)


def _store(tmp_path: Path, transport, **kwargs) -> PhotoStore:
    http = LocatorHttp(log_path=None, transport=transport, **kwargs)
    # tmp_path lives under /tmp on CI (no TMPDIR there), so the test suites
    # opt in explicitly; production roots stay outside /tmp (Luna round 6).
    return PhotoStore(root=tmp_path, http=http, allow_tmp_root=True)


# ---------------------------------------------------------------------------
# AC1: robots refusal skips the host
# ---------------------------------------------------------------------------


def test_robots_disallow_skips_host(tmp_path):
    """A host whose robots.txt disallows everything is never fetched for
    content: the image URL is registered in the transport but must not be
    requested, and the fetch raises LocatorBlocked."""
    image_url = "https://blocked.example/img/photo.jpg"
    seen: list[str] = []

    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        return httpx.Response(200, content=_png_bytes())

    store = _store(tmp_path, httpx.MockTransport(handler))
    with pytest.raises(LocatorBlocked):
        store.fetch(EAN, OFF_SOURCE, image_url)
    # Only robots.txt was requested; the image itself was skipped.
    assert seen == ["https://blocked.example/robots.txt"], seen
    assert not (tmp_path / OFF_SOURCE / f"{EAN}.jpg").exists()


def test_robots_fetch_failure_fails_closed(tmp_path):
    """Per RFC 9309 (locator convention): a 5xx robots.txt disallows all
    for that host — the photo fetch fails instead of scraping."""
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, content=_png_bytes())

    store = _store(tmp_path, httpx.MockTransport(handler), retry_backoff=0)
    with pytest.raises(LocatorBlocked):
        store.fetch(EAN, OFF_SOURCE, "https://flaky.example/img/photo.jpg")
    assert not (tmp_path / OFF_SOURCE / f"{EAN}.jpg").exists()


# ---------------------------------------------------------------------------
# AC1: rate limiter <= 1 req/s per host
# ---------------------------------------------------------------------------


def test_rate_limiter_at_most_one_req_per_second(tmp_path):
    """Two content fetches to the SAME host are spaced by at least
    LocatorHttp.MIN_INTERVAL (1 s) of real time — measured, not assumed."""
    routes = {
        f"https://slow.example/img/{EAN}.jpg": _png_bytes(),
        f"https://slow.example/img/{OTHER_EAN}.jpg": _jpeg_bytes(),
    }
    stamps: list[float] = []

    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        stamps.append(time.monotonic())
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        payload = routes.get(str(request.url))
        if payload is None:
            return httpx.Response(404, text="no")
        return httpx.Response(200, content=payload)

    store = _store(tmp_path, httpx.MockTransport(handler))
    assert LocatorHttp.MIN_INTERVAL == 1.0
    store.fetch(EAN, OFF_SOURCE, f"https://slow.example/img/{EAN}.jpg")
    store.fetch(OTHER_EAN, OFF_SOURCE, f"https://slow.example/img/{OTHER_EAN}.jpg")
    # stamps: [robots, img1, img2]; the two content requests must be >= 1 s
    # apart. The throttle guarantees >= MIN_INTERVAL between its own release
    # instants; the handler timestamp is taken AFTER dispatch, so under load
    # dispatch jitter can make the observed gap a few ms short of 1.0 (the
    # first request's dispatch latency is subtracted from the wait). 10 ms
    # slack covers that measurement noise without weakening the invariant.
    content_stamps = stamps[1:]
    assert len(content_stamps) == 2
    assert content_stamps[1] - content_stamps[0] >= 1.0 - 0.01, content_stamps


# ---------------------------------------------------------------------------
# AC1: same sha256 not rewritten
# ---------------------------------------------------------------------------


def test_same_sha256_not_rewritten(tmp_path):
    """First fetch stores the bytes; a second fetch for the same EAN is a
    cache hit: no download, file untouched (mtime unchanged), record flags
    the cached state. A forced re-fetch that yields the SAME bytes also does
    not rewrite the file."""
    data = _png_bytes()
    routes = {f"https://cache.example/img/{EAN}.jpg": data}
    store = _store(tmp_path, _mock_transport(routes))

    rec1 = store.fetch(EAN, OFF_SOURCE, f"https://cache.example/img/{EAN}.jpg")
    assert rec1.sha256 == hashlib.sha256(data).hexdigest()
    assert not rec1.cached
    original = tmp_path / OFF_SOURCE / f"{EAN}.jpg"
    assert original.read_bytes() == data
    mtime_after_first = original.stat().st_mtime_ns

    # Second fetch: cache hit — download skipped, file untouched.
    rec2 = store.fetch(EAN, OFF_SOURCE, f"https://cache.example/img/{EAN}.jpg")
    assert rec2.cached
    assert rec2.sha256 == rec1.sha256
    assert original.stat().st_mtime_ns == mtime_after_first

    # Forced re-fetch with identical bytes: downloaded again but NOT rewritten.
    rec3 = store.fetch(
        EAN, OFF_SOURCE, f"https://cache.example/img/{EAN}.jpg", force=True
    )
    assert rec3.cached
    assert rec3.sha256 == rec1.sha256
    assert original.stat().st_mtime_ns == mtime_after_first


def test_changed_bytes_are_rewritten(tmp_path):
    """A forced re-fetch whose sha256 DIFFERS replaces the stored file."""
    import httpx

    state = {"data": _png_bytes()}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        return httpx.Response(200, content=state["data"])

    store = _store(tmp_path, httpx.MockTransport(handler))
    url = f"https://change.example/img/{EAN}.jpg"
    rec1 = store.fetch(EAN, OFF_SOURCE, url)
    original = tmp_path / OFF_SOURCE / f"{EAN}.jpg"
    inode_before = original.stat().st_ino

    state["data"] = _jpeg_bytes(100, 100)
    rec2 = store.fetch(EAN, OFF_SOURCE, url, force=True)
    assert rec2.sha256 != rec1.sha256
    assert not rec2.cached
    # Rewritten: the atomic replace swaps in a new file (new inode).
    assert original.stat().st_ino != inode_before
    assert rec2.width == 100 and rec2.height == 100


# ---------------------------------------------------------------------------
# AC1: OFF wins over chain
# ---------------------------------------------------------------------------


def test_off_wins_over_chain(tmp_path):
    """When an EAN has candidates from several sources, the stored photo is
    the OFF one (CC-BY-SA, attribution kept) regardless of candidate order."""
    routes = {
        "https://chain.example/img/photo.jpg": _jpeg_bytes(),
        "https://off.example/img/photo.jpg": _png_bytes(),
    }
    store = _store(tmp_path, _mock_transport(routes))
    rec = store.fetch_best(
        EAN,
        {  # chain listed FIRST on purpose: priority must not be insertion order
            "konzum": "https://chain.example/img/photo.jpg",
            OFF_SOURCE: "https://off.example/img/photo.jpg",
        },
    )
    assert rec is not None
    assert rec.source == OFF_SOURCE
    # No per-image metadata licence supplied -> the unconfirmed base, never
    # a CC-BY-SA claim (Luna FIX round 9, PR #395).
    assert rec.licence == OFF_IMAGE_LICENSE_UNCONFIRMED
    assert (tmp_path / OFF_SOURCE / f"{EAN}.jpg").is_file()
    assert not (tmp_path / "konzum" / f"{EAN}.jpg").exists()


def test_off_blocked_falls_back_to_chain(tmp_path):
    """OFF refused (robots disallow) -> the chain candidate is used instead."""
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if request.url.path == "/robots.txt":
            if host == "off.example":
                return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        return httpx.Response(200, content=_jpeg_bytes())

    store = _store(tmp_path, httpx.MockTransport(handler))
    rec = store.fetch_best(
        EAN,
        {
            "konzum": "https://chain.example/img/photo.jpg",
            OFF_SOURCE: "https://off.example/img/photo.jpg",
        },
    )
    assert rec is not None
    assert rec.source == "konzum"
    assert (tmp_path / "konzum" / f"{EAN}.jpg").is_file()


def test_fetch_best_returns_none_without_candidates(tmp_path):
    store = _store(tmp_path, _mock_transport({}))
    assert store.fetch_best(EAN, {}) is None


# ---------------------------------------------------------------------------
# store layout, thumbnails, progress (AC items 1 + 3)
# ---------------------------------------------------------------------------


def test_original_and_thumb_paths(tmp_path):
    """Layout: /<root>/<source>/<ean>.<ext> and /<root>/thumb/<source>/<ean>.webp.

    Thumbs are PER SOURCE (Luna FIX round 3, PR #395 finding 1) so a later
    chain fetch cannot replace the OFF thumbnail."""
    store = _store(tmp_path, _mock_transport({}))
    assert (
        store.original_path("konzum", EAN, ".jpg") == tmp_path / "konzum" / f"{EAN}.jpg"
    )
    assert store.thumb_path(EAN, OFF_SOURCE) == (
        tmp_path / "thumb" / OFF_SOURCE / f"{EAN}.webp"
    )
    assert store.thumb_path(EAN, "konzum") == (
        tmp_path / "thumb" / "konzum" / f"{EAN}.webp"
    )


def test_extension_from_url(tmp_path):
    routes = {
        "https://ext.example/a.png": _png_bytes(),
        "https://ext.example/b.jpeg": _png_bytes(),
        "https://ext.example/noext": _png_bytes(),
    }
    store = _store(tmp_path, _mock_transport(routes))
    r1 = store.fetch(EAN, OFF_SOURCE, "https://ext.example/a.png")
    assert r1.path.name == f"{EAN}.png"
    r2 = store.fetch(OTHER_EAN, OFF_SOURCE, "https://ext.example/b.jpeg")
    assert r2.path.name == f"{OTHER_EAN}.jpeg"
    r3 = store.fetch("3859571190220", OFF_SOURCE, "https://ext.example/noext")
    assert r3.path.name == "3859571190220.jpg"  # default extension


def test_thumb_constraints(tmp_path):
    """Thumb is WebP, max dimension <= 320 px, aspect ratio preserved."""
    routes = {"https://thumb.example/big.png": _png_bytes(800, 600)}
    store = _store(tmp_path, _mock_transport(routes))
    rec = store.fetch(EAN, OFF_SOURCE, "https://thumb.example/big.png")
    assert rec.width == 800 and rec.height == 600
    thumb = Image.open(rec.thumb_path)
    assert thumb.format == "WEBP"
    assert max(thumb.size) <= 320
    # aspect ratio 4:3 preserved
    assert abs(thumb.size[0] / thumb.size[1] - 4 / 3) < 0.02
    # non-square worst case: tall image is capped at 320 px height
    routes2 = {"https://thumb.example/tall.png": _png_bytes(100, 2000)}
    store2 = _store(tmp_path, _mock_transport(routes2))
    rec2 = store2.fetch(OTHER_EAN, OFF_SOURCE, "https://thumb.example/tall.png")
    thumb2 = Image.open(rec2.thumb_path)
    assert max(thumb2.size) <= 320


def test_progress_jsonl_records_fetches(tmp_path):
    routes = {f"https://prog.example/{EAN}.jpg": _png_bytes()}
    store = _store(tmp_path, _mock_transport(routes))
    store.fetch(EAN, OFF_SOURCE, f"https://prog.example/{EAN}.jpg")
    progress = tmp_path / "progress.jsonl"
    assert progress.is_file()
    lines = [
        json.loads(line) for line in progress.read_text().splitlines() if line.strip()
    ]
    assert len(lines) == 1
    rec = lines[0]
    for key in ("ean", "source", "url", "sha256", "path", "thumb", "ts"):
        assert key in rec, rec
    assert rec["ean"] == EAN
    assert rec["source"] == OFF_SOURCE


def test_store_is_resumable_across_instances(tmp_path):
    """A NEW PhotoStore instance over the same root does not re-download a
    photo the previous instance stored (progress survives on disk)."""
    routes = {f"https://resume.example/{EAN}.jpg": _png_bytes()}
    transport = _mock_transport(routes)
    store1 = _store(tmp_path, transport)
    store1.fetch(EAN, OFF_SOURCE, f"https://resume.example/{EAN}.jpg")
    store2 = _store(tmp_path, transport)
    rec = store2.fetch(EAN, OFF_SOURCE, f"https://resume.example/{EAN}.jpg")
    assert rec.cached  # skipped: already on disk


def test_ean_shape_validated(tmp_path):
    store = _store(tmp_path, _mock_transport({}))
    for bad in ("", "123", "abcdefgh", "900870012419500000"):  # 8..14 digits only
        with pytest.raises(PhotoStoreError):
            store.fetch(bad, OFF_SOURCE, "https://x.example/a.jpg")


def test_unparsable_image_raises(tmp_path):
    """Bytes that are not an image are a PhotoStoreError, not a silent write."""
    routes = {"https://bad.example/notimage.jpg": b"definitely not an image"}
    store = _store(tmp_path, _mock_transport(routes))
    with pytest.raises(PhotoStoreError):
        store.fetch(EAN, OFF_SOURCE, "https://bad.example/notimage.jpg")


# ---------------------------------------------------------------------------
# AC item 2: product_photo table (scratch DB only; migration file applies)
# ---------------------------------------------------------------------------


def _require_scratch_db():
    from tests._db_provision import local_postgres_available

    if not local_postgres_available():
        pytest.skip("no local postgres reachable (CJENA_CI_DSN unset / rig sudo)")


def _admin_psql(sql: str, database: str) -> str:
    """Run SQL as the scratch server's admin (CI mode: TCP psql; rig mode:
    sudo -u postgres). Mirrors tests/_db_provision's mode detection."""
    from tests._db_provision import ci_admin_dsn

    admin = ci_admin_dsn()
    if admin is not None:
        cmd = ["psql", admin, "-v", "ON_ERROR_STOP=1", "-tAc", sql]
    else:
        cmd = [
            "sudo",
            "-n",
            "-u",
            "postgres",
            "psql",
            "-v",
            "ON_ERROR_STOP=1",
            "-tAc",
            sql,
        ]
    r = subprocess.run(cmd + [database], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"psql failed: {r.stderr.strip()}")
    return r.stdout.strip()


def test_product_photo_migration_applies(tmp_path):
    """The migration file applies to a bare scratch database, creates the
    table with the ticket's columns, is idempotent, and upserts on
    (ean, source). Scratch naming comes from tests/_db_provision.py — never
    DB cjena, never the 5432 cluster."""
    _require_scratch_db()
    from tests._db_provision import deprovision, provision_scratch

    prov = provision_scratch(with_schema=False)
    try:
        migration = MIGRATION_FILE.read_text()
        _admin_psql(migration, prov.database)
        # Idempotent re-apply.
        _admin_psql(migration, prov.database)
        cols = _admin_psql(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name='product_photo' ORDER BY column_name",
            prov.database,
        )
        assert set(cols.split()) == {
            "ean",
            "source",
            "source_url",
            "fetched_at",
            "sha256",
            "width",
            "height",
            "licence",
        }, cols
        # Upsert on conflict (ean, source): same key twice -> one row, updated.
        upsert = (
            "INSERT INTO product_photo (ean, source, source_url, sha256, width, height, licence) "
            f"VALUES ('{EAN}', 'off', 'https://x/a.jpg', 'aaa', 1, 2, 'CC-BY-SA') "
            "ON CONFLICT (ean, source) DO UPDATE SET sha256 = EXCLUDED.sha256, width = 3;"
        )
        _admin_psql(upsert, prov.database)
        _admin_psql(upsert, prov.database)
        row = _admin_psql(
            "SELECT sha256 || '/' || width || '/' || count(*) OVER () "
            f"FROM product_photo WHERE ean = '{EAN}'",
            prov.database,
        )
        assert row == "aaa/3/1", row
    finally:
        deprovision(prov)


def test_ddl_in_psql_module_and_migration_agree():
    """The product_photo DDL exists in all three places a fresh/prod/staging
    database can get it from, with the same column set (drift guard):
    service/db/psql.sql (fresh bootstrap), the migration file (normal
    release), and the module constant the staging writer uses."""
    from crawler.store import photo_store

    def columns_in(sql: str) -> set[str]:
        m = re.search(
            r"CREATE TABLE IF NOT EXISTS product_photo\s*\((.*?)\);",
            sql,
            re.DOTALL,
        )
        assert m, "product_photo CREATE TABLE not found"
        cols = set()
        for line in m.group(1).splitlines():
            line = line.strip().rstrip(",")
            if not line or line.startswith("--"):
                continue
            first = line.split()[0].upper()
            if first in {"CONSTRAINT", "PRIMARY", "UNIQUE", "FOREIGN", "CHECK"}:
                continue
            cols.add(line.split()[0].lower())
        return cols

    psql_cols = columns_in(PSQL_FILE.read_text())
    migration_cols = columns_in(MIGRATION_FILE.read_text())
    module_cols = columns_in(photo_store.PRODUCT_PHOTO_DDL)
    expected = {
        "ean",
        "source",
        "source_url",
        "fetched_at",
        "sha256",
        "width",
        "height",
        "licence",
    }
    assert psql_cols == expected, psql_cols
    assert migration_cols == expected, migration_cols
    assert module_cols == expected, module_cols


# ---------------------------------------------------------------------------
# AC item 5: photo API (thin route)
# ---------------------------------------------------------------------------


class _StubPhotoDB:
    """Minimal async stand-in for the v2 pool used by the photo route's
    product_photo lookup. ``licence`` is what a product_photo row would
    return; None means "no row" (Luna round 8: the route 404s), "" means a
    row with no licence (the route falls back to license_for(source))."""

    def __init__(self, licence: str | None = None):
        self.licence = licence

    async def fetchrow(self, query: str, *args: object) -> dict | None:
        if self.licence is None:
            return None
        return {"licence": self.licence}


@pytest.fixture
def api_client(monkeypatch, tmp_path):
    """TestClient for the v2 router with PHOTO_ROOT pointed at tmp_path.

    Follows tests/test_api_basket_plan.py: the limiter is patched for
    headroom and settings are patched before the router is mounted. The
    photo route streams files from PHOTO_ROOT but serves them only with an
    indexed product_photo row (Luna round 8), so the v2 pool is stubbed
    with a default row (no real DB needed).
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import service.routers.v2 as v2mod
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))
    monkeypatch.setattr(settings, "photo_root", str(tmp_path))
    monkeypatch.setattr(v2mod, "_v2db", lambda: _StubPhotoDB(OFF_IMAGE_LICENSE))
    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")
    return TestClient(app)


def _seed_thumb(tmp_path: Path, ean: str = EAN, data: bytes = _png_bytes()) -> Path:
    # Per-source layout (Luna FIX round 3): seed the OFF thumb dir, which
    # find_stored_thumb prefers.
    thumb_dir = tmp_path / "thumb" / OFF_SOURCE
    thumb_dir.mkdir(parents=True, exist_ok=True)
    p = thumb_dir / f"{ean}.webp"
    p.write_bytes(data)
    return p


def test_photo_api_streams_thumb(api_client, tmp_path):
    data = _png_bytes()
    _seed_thumb(tmp_path, EAN, data)
    r = api_client.get(f"/v2/products/{EAN}/photo", params={"size": "thumb"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/webp"
    assert r.content == data


def test_photo_api_404_when_no_photo(api_client):
    r = api_client.get(f"/v2/products/{EAN}/photo", params={"size": "thumb"})
    assert r.status_code == 404


def test_photo_api_default_size_is_thumb(api_client, tmp_path):
    _seed_thumb(tmp_path, EAN)
    r = api_client.get(f"/v2/products/{EAN}/photo")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/webp"


def test_photo_api_rejects_bad_size(api_client):
    r = api_client.get(f"/v2/products/{EAN}/photo", params={"size": "huge"})
    assert r.status_code == 422


def test_photo_api_full_streams_original(api_client, tmp_path):
    data = _jpeg_bytes()
    src_dir = tmp_path / OFF_SOURCE
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / f"{EAN}.jpg").write_bytes(data)
    r = api_client.get(f"/v2/products/{EAN}/photo", params={"size": "full"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "image/jpeg"
    assert r.content == data


def test_photo_api_full_prefers_off(api_client, tmp_path):
    """With several source dirs holding a file for the EAN, OFF wins."""
    (tmp_path / "konzum").mkdir(parents=True)
    (tmp_path / OFF_SOURCE).mkdir(parents=True)
    (tmp_path / "konzum" / f"{EAN}.jpg").write_bytes(_jpeg_bytes())
    (tmp_path / OFF_SOURCE / f"{EAN}.png").write_bytes(_png_bytes())
    r = api_client.get(f"/v2/products/{EAN}/photo", params={"size": "full"})
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"


def test_photo_api_normalizes_leading_zero(api_client, tmp_path):
    """GET with a leading-zero EAN finds the normalized file (same rule as
    /v2/products/{ean}/)."""
    _seed_thumb(tmp_path, "9008700124195")
    r = api_client.get("/v2/products/09008700124195/photo", params={"size": "thumb"})
    assert r.status_code == 200


def test_photo_route_is_get_only(api_client):
    """The new route is non-mutating (the write-route guards in
    test_v2_public / test_threat_controls introspect main.app.routes)."""
    import service.routers.v2 as v2mod

    routes = [
        r
        for r in v2mod.router.routes
        if getattr(r, "path", None) == "/products/{ean}/photo"
    ]
    assert routes, "photo route not registered"
    # Narrow BaseRoute -> Route: only Route/APIRoute carry ``methods``
    # (ty: BaseRoute has no attribute 'methods').
    from starlette.routing import Route

    assert isinstance(routes[0], Route)
    assert routes[0].methods == {"GET"}


# ---------------------------------------------------------------------------
# Luna FIX (PR #395 review) — finding 1: wildcard EAN must not glob-match
# other products; finding 2: a cache hit must regenerate a missing thumb.
# ---------------------------------------------------------------------------


def test_find_stored_photo_rejects_wildcard_ean(tmp_path):
    """Luna finding 1: ``find_stored_photo`` interpolates the request EAN
    into a glob. Without validating it, a wildcard EAN (``*``, ``?``,
    ``[...]``) makes the PUBLIC full-size route return ANOTHER product's
    photo. Only real EANs (8-14 digits) may match; anything else is no
    match."""
    off = tmp_path / OFF_SOURCE
    off.mkdir(parents=True)
    (off / f"{EAN}.jpg").write_bytes(_png_bytes())

    # Sanity: a real EAN matches.
    assert find_stored_photo(tmp_path, EAN) is not None
    # Wildcard EANs must NOT match other products.
    assert find_stored_photo(tmp_path, "*") is None
    assert find_stored_photo(tmp_path, "12?4") is None
    assert find_stored_photo(tmp_path, "900870012419*") is None
    assert find_stored_photo(tmp_path, "[9]") is None


def test_photo_api_wildcard_ean_is_404(api_client, tmp_path):
    """Luna finding 1 at the public API level: ``GET /v2/products/*/photo``
    must not return another product's photo (404), even when some other
    product IS stored. Covers BOTH sizes — the thumb branch builds a path
    from the request EAN too."""
    src = tmp_path / OFF_SOURCE
    src.mkdir(parents=True)
    (src / f"{OTHER_EAN}.jpg").write_bytes(_jpeg_bytes())
    _seed_thumb(tmp_path, OTHER_EAN)
    # "?" is the URL query delimiter, so it is percent-encoded (%3F) to
    # reach the route as a path segment; "*" and "[...]" need no encoding.
    for wildcard in ("*", "12%3F4", "[9]"):
        for size in ("full", "thumb"):
            r = api_client.get(f"/v2/products/{wildcard}/photo", params={"size": size})
            assert r.status_code == 404, f"{wildcard} size={size}: {r.text}"


def test_cache_hit_regenerates_missing_thumb(tmp_path):
    """Luna finding 2: a cache hit must not leave the thumbnail missing. An
    interrupted prior write (original stored, thumb absent) would otherwise
    404 ``size=thumb`` forever. The cached original regenerates the thumb —
    WITHOUT re-downloading."""
    import httpx

    content_requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        content_requests.append(str(request.url))
        return httpx.Response(200, content=_png_bytes())

    store = _store(tmp_path, httpx.MockTransport(handler))
    url = f"https://cache.example/img/{EAN}.jpg"
    rec1 = store.fetch(EAN, OFF_SOURCE, url)
    assert not rec1.cached
    downloads_after_first = len(content_requests)

    # Simulate an interrupted write: the thumb is gone, the original remains.
    thumb = rec1.thumb_path  # per-source path (Luna FIX round 3)
    assert thumb.is_file()
    thumb.unlink()

    # Cache hit: no re-download, but the thumb is regenerated (not 404).
    rec2 = store.fetch(EAN, OFF_SOURCE, url)
    assert rec2.cached
    assert len(content_requests) == downloads_after_first  # no re-download
    assert thumb.is_file()  # regenerated
    assert rec2.thumb_path == thumb
    # The regenerated thumb is a valid, correctly-sized WebP.
    from PIL import Image

    with Image.open(thumb) as img:
        assert img.format == "WEBP"
        assert max(img.size) <= 320


def test_thumb_failure_does_not_commit_unusable_original(tmp_path):
    """Luna FIX (PR #395, head a4da849) finding 1a: if thumbnail generation
    FAILS, fetch must not leave the original behind as a cache hit. A fresh
    store whose thumb writer raises must leave the store EMPTY — the next
    fetch re-downloads and succeeds — rather than serving a record with a
    missing thumb forever."""
    import httpx

    content_requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        content_requests.append(str(request.url))
        return httpx.Response(200, content=_png_bytes())

    url = f"https://thumbfail.example/img/{EAN}.jpg"
    original = tmp_path / OFF_SOURCE / f"{EAN}.jpg"

    # Broken writer: thumb generation always fails.
    class BrokenThumbStore(PhotoStore):
        def _write_thumb(self, data: bytes, thumb: Path) -> tuple[int, int]:
            raise PhotoStoreError("simulated thumb failure")

    broken_http = LocatorHttp(log_path=None, transport=httpx.MockTransport(handler))
    store = BrokenThumbStore(root=tmp_path, http=broken_http, allow_tmp_root=True)
    with pytest.raises(PhotoStoreError):
        store.fetch(EAN, OFF_SOURCE, url)
    assert not original.exists(), "original committed despite thumb failure"
    assert len(content_requests) == 1

    # Fixed writer on the SAME root: re-downloads (no stale original) and
    # succeeds end-to-end.
    store2 = _store(tmp_path, httpx.MockTransport(handler))
    rec = store2.fetch(EAN, OFF_SOURCE, url)
    assert len(content_requests) == 2  # re-downloaded, not a cache hit
    assert original.exists()
    assert rec.thumb_path.is_file()


def test_corrupt_thumb_is_regenerated_on_cache_hit(tmp_path):
    """Luna FIX (PR #395, head a4da849) finding 1b: a CORRUPT (present but
    unreadable) thumbnail is never regenerated by the current code — the
    cache-hit path only checks ``thumb.is_file()``. It must be validated
    and regenerated from the cached original, with no network request."""
    import httpx

    content_requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow:\n")
        content_requests.append(str(request.url))
        return httpx.Response(200, content=_png_bytes())

    store = _store(tmp_path, httpx.MockTransport(handler))
    url = f"https://corruptthumb.example/img/{EAN}.jpg"
    rec1 = store.fetch(EAN, OFF_SOURCE, url)
    downloads_after_first = len(content_requests)

    # Corrupt the thumb: present, but not a valid image.
    thumb = rec1.thumb_path  # per-source path (Luna FIX round 3)
    thumb.write_bytes(b"not-an-image")

    # Cache hit: no re-download, corrupt thumb regenerated and valid.
    rec = store.fetch(EAN, OFF_SOURCE, url)
    assert rec.cached
    assert len(content_requests) == downloads_after_first  # no re-download
    from PIL import Image

    with Image.open(thumb) as img:
        img.load()  # raises if still corrupt
        assert img.format == "WEBP"
        assert max(img.size) <= 320


# ---------------------------------------------------------------------------
# Luna FIX round 3 (PR #395) — finding 1: per-source thumbnails (a later
# chain fetch must not replace the OFF thumb); finding 2: Pillow decode
# errors (incl. DecompressionBombError) become PhotoStoreError and an
# explicit pixel cap is enforced.
# ---------------------------------------------------------------------------


def test_photo_api_thumb_stays_off_after_later_chain_fetch(api_client, tmp_path):
    """Luna round-3 finding 1: every source wrote to the SAME
    ``thumb/<ean>.webp``, so a later chain fetch REPLACED the OFF thumbnail
    while ``size=full`` still preferred OFF — users saw different product
    photos depending on size. The thumb lookup must keep serving the OFF
    thumbnail (per-source thumbs, OFF preferred — matching the full-size
    lookup)."""
    routes = {
        "https://off388.example/a.png": _png_bytes(640, 480),
        "https://chain388.example/b.png": _png_bytes(300, 300),
    }
    store = _store(tmp_path, _mock_transport(routes))
    rec_off = store.fetch(EAN, OFF_SOURCE, "https://off388.example/a.png")
    off_thumb = rec_off.thumb_path.read_bytes()  # captured BEFORE chain fetch

    rec_chain = store.fetch(EAN, "konzum", "https://chain388.example/b.png")
    assert rec_chain is not None  # chain photo stored

    r_full = api_client.get(f"/v2/products/{EAN}/photo", params={"size": "full"})
    assert r_full.status_code == 200
    r_thumb = api_client.get(f"/v2/products/{EAN}/photo", params={"size": "thumb"})
    assert r_thumb.status_code == 200
    # size=thumb must serve the SAME (OFF) photo as size=full prefers.
    assert r_thumb.content == off_thumb


def test_find_stored_thumb_prefers_off_source(tmp_path):
    """Luna round-3 finding 1 at the unit level: ``find_stored_thumb`` must
    prefer the OFF thumbnail when several sources have one, and validate
    the EAN before globbing (wildcards -> None)."""
    from crawler.store.photo_store import find_stored_thumb

    off_thumb = tmp_path / "thumb" / OFF_SOURCE / f"{EAN}.webp"
    chain_thumb = tmp_path / "thumb" / "konzum" / f"{EAN}.webp"
    off_thumb.parent.mkdir(parents=True)
    chain_thumb.parent.mkdir(parents=True)
    off_thumb.write_bytes(_png_bytes(640, 480))
    chain_thumb.write_bytes(_png_bytes(300, 300))

    assert find_stored_thumb(tmp_path, EAN) == off_thumb
    # Wildcard EANs must not glob-match (same contract as find_stored_photo).
    assert find_stored_thumb(tmp_path, "*") is None
    assert find_stored_thumb(tmp_path, "12?4") is None


def test_decompression_bomb_raises_photo_store_error(tmp_path, monkeypatch):
    """Luna round-3 finding 2: Pillow raises ``Image.DecompressionBombError``
    for oversized upstream images. It is not an OSError/UnidentifiedImageError
    subclass, so it escaped as a raw crash instead of PhotoStoreError."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    routes = {"https://bomb388.example/x.png": _png_bytes()}
    store = _store(tmp_path, _mock_transport(routes))
    with pytest.raises(PhotoStoreError):
        store.fetch(EAN, OFF_SOURCE, "https://bomb388.example/x.png")


def test_fetch_best_falls_past_decompression_bomb_candidate(tmp_path, monkeypatch):
    """Luna round-3 finding 2: ``fetch_best`` must fall through to the next
    candidate when one raises a decompression bomb, not crash."""
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    routes = {
        "https://bomb388.example/x.png": _png_bytes(),
        "https://good388.example/y.png": _png_bytes(20, 20),
    }
    store = _store(tmp_path, _mock_transport(routes))
    rec = store.fetch_best(
        EAN,
        {
            OFF_SOURCE: "https://bomb388.example/x.png",
            "konzum": "https://good388.example/y.png",
        },
    )
    assert rec is not None
    assert rec.source == "konzum"


def test_explicit_pixel_limit_enforced_even_when_pillow_allows(tmp_path, monkeypatch):
    """Luna round-3 finding 2: the store enforces its OWN pixel cap even when
    Pillow's global limit is disabled."""
    import crawler.store.photo_store as photo_store_mod

    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", None)  # Pillow: unlimited
    monkeypatch.setattr(photo_store_mod, "MAX_DECODE_PIXELS", 1000)
    routes = {"https://big388.example/x.png": _png_bytes()}
    store = _store(tmp_path, _mock_transport(routes))
    with pytest.raises(PhotoStoreError):
        store.fetch(EAN, OFF_SOURCE, "https://big388.example/x.png")


# ---------------------------------------------------------------------------
# Luna FIX round 4 (PR #395) — finding: ``source`` was only checked for
# nonemptiness, then interpolated into filesystem paths; values like
# ``../../etc`` ESCAPE PHOTO_ROOT and write fetched files outside the store.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_source", ["../../etc", "a/b", "so urce", "..", ".", "-"])
def test_unsafe_source_is_rejected_before_paths_are_built(tmp_path, bad_source):
    """Luna round-4 finding: a source identifier that is not a safe path
    segment (``[a-z0-9][a-z0-9_-]*``) must be REJECTED before either path
    (full-size AND thumb) is constructed — nothing is written outside
    PHOTO_ROOT."""
    store = _store(
        tmp_path, _mock_transport({"https://safe.example/x.png": _png_bytes()})
    )
    # The exact escaped target the OLD code would have built. ``../../etc``
    # escapes to a location OUTSIDE the per-test tmp dir, which can hold a
    # stale file from an earlier run — clear it so this test is deterministic.
    escaped = tmp_path / bad_source / f"{EAN}.png"
    if escaped.exists():
        escaped.unlink()
    with pytest.raises(PhotoStoreError):
        store.fetch(EAN, bad_source, "https://safe.example/x.png")
    # Nothing was written under the store root at all.
    assert list(tmp_path.iterdir()) == [], "unsafe source wrote into the store root"
    # And the escaped target was NOT (re)created.
    assert not escaped.exists(), f"unsafe source escaped to {escaped}"


def test_safe_source_still_works(tmp_path):
    """Luna round-4 finding: normal source identifiers still work after the
    validation — including hyphens and underscores."""
    routes = {"https://safe.example/x.png": _png_bytes()}
    store = _store(tmp_path, _mock_transport(routes))
    rec = store.fetch(EAN, "konzum-dpd_2", "https://safe.example/x.png")
    assert rec.path == tmp_path / "konzum-dpd_2" / f"{EAN}.png"
    assert rec.thumb_path == tmp_path / "thumb" / "konzum-dpd_2" / f"{EAN}.webp"
    assert rec.path.is_file() and rec.thumb_path.is_file()


# ---------------------------------------------------------------------------
# Luna FIX round 5 (PR #395) — finding 1: the OFF licence string HARDCODED a
# version ("CC-BY-SA 3.0"), but the changelog/migration describe OFF images
# as plain "CC-BY-SA". A hardcoded version can give users the WRONG
# attribution. The version must come from the image's actual OFF metadata
# (the product page <meta itemprop="license">), never be baked in.
# ---------------------------------------------------------------------------


def test_off_image_license_has_no_hardcoded_version():
    """The module-level OFF licence constant must NOT bake in a version —
    the version is per-image metadata. A bare ``CC-BY-SA`` base is correct;
    ``CC-BY-SA 3.0`` is the bug (it would mislabel a 4.0 image)."""
    assert "3.0" not in OFF_IMAGE_LICENSE
    assert "4.0" not in OFF_IMAGE_LICENSE
    assert OFF_IMAGE_LICENSE.startswith("CC-BY-SA")


def test_off_licence_from_metadata_parses_cc_version():
    """The licence VERSION is parsed from the actual OFF metadata URL
    (creativecommons.org/licenses/<code>/<version>/), not hardcoded."""
    from crawler.store.photo_store import off_licence_from_metadata

    lic = off_licence_from_metadata("https://creativecommons.org/licenses/by-sa/4.0/")
    assert "4.0" in lic
    assert lic.startswith("CC-BY-SA")


def test_off_licence_from_metadata_without_url_is_versionless():
    """No metadata URL (or an unparsable one) -> the unconfirmed base, never
    a fabricated CC-BY-SA claim (Luna FIX round 9, PR #395)."""
    from crawler.store.photo_store import off_licence_from_metadata

    assert off_licence_from_metadata(None) == OFF_IMAGE_LICENSE_UNCONFIRMED
    assert off_licence_from_metadata("") == OFF_IMAGE_LICENSE_UNCONFIRMED
    assert (
        off_licence_from_metadata("https://example.com/whatever")
        == OFF_IMAGE_LICENSE_UNCONFIRMED
    )


def test_fetch_stores_caller_supplied_licence(tmp_path):
    """fetch() accepts the licence string resolved from the source's actual
    metadata and stores it on the record (and would upsert it to the row)."""
    routes = {"https://safe.example/x.png": _png_bytes()}
    store = _store(tmp_path, _mock_transport(routes))
    custom = "CC-BY-SA 4.0 (Open Food Facts); see https://creativecommons.org/licenses/by-sa/4.0/"
    rec = store.fetch(EAN, OFF_SOURCE, "https://safe.example/x.png", licence=custom)
    assert rec.licence == custom


def test_fetch_default_licence_is_versionless_base(tmp_path):
    """Without an explicit licence, fetch() falls back to the unconfirmed
    base — it must not invent a version, nor claim CC-BY-SA (Luna FIX
    round 9, PR #395)."""
    routes = {"https://safe.example/x.png": _png_bytes()}
    store = _store(tmp_path, _mock_transport(routes))
    rec = store.fetch(EAN, OFF_SOURCE, "https://safe.example/x.png")
    assert rec.licence == OFF_IMAGE_LICENSE_UNCONFIRMED
    assert "3.0" not in rec.licence
    assert "CC-BY-SA" not in rec.licence


def test_fetch_best_passes_per_source_licence(tmp_path):
    """fetch_best() forwards a per-source licence map so the OFF candidate's
    metadata-derived licence is the one stored."""
    routes = {
        "https://off.example/img/photo.jpg": _png_bytes(),
    }
    store = _store(tmp_path, _mock_transport(routes))
    custom = "CC-BY-SA 4.0 (Open Food Facts); see https://creativecommons.org/licenses/by-sa/4.0/"
    rec = store.fetch_best(
        EAN,
        {OFF_SOURCE: "https://off.example/img/photo.jpg"},
        licences={OFF_SOURCE: custom},
    )
    assert rec is not None
    assert rec.source == OFF_SOURCE
    assert rec.licence == custom


def test_photo_api_exposes_licence_header(api_client, tmp_path, monkeypatch):
    """Luna round-5 finding 1: the photo route exposes the stored licence
    with the photo (X-Photo-Licence). When product_photo has a row, the
    route returns THAT licence (the metadata-derived version), not a
    hardcoded guess."""
    import service.routers.v2 as v2mod

    _seed_thumb(tmp_path, EAN)
    custom = "CC-BY-SA 4.0 (Open Food Facts); see https://creativecommons.org/licenses/by-sa/4.0/"
    monkeypatch.setattr(v2mod, "_v2db", lambda: _StubPhotoDB(custom))
    r = api_client.get(f"/v2/products/{EAN}/photo", params={"size": "thumb"})
    assert r.status_code == 200, r.text
    assert r.headers.get("x-photo-licence") == custom


def test_photo_api_licence_header_falls_back_when_row_has_no_licence(
    api_client, tmp_path, monkeypatch
):
    """The fallback still works when the DB row EXISTS: a row with
    no licence falls back to the unconfirmed base, never a fabricated
    CC-BY-SA claim (Luna FIX round 9, PR #395). (Round 8: no row at all
    is now a 404 — see test_photo_api_404_when_no_db_row.)"""
    import service.routers.v2 as v2mod

    _seed_thumb(tmp_path, EAN)
    monkeypatch.setattr(v2mod, "_v2db", lambda: _StubPhotoDB(""))  # row, no licence
    r = api_client.get(f"/v2/products/{EAN}/photo", params={"size": "thumb"})
    assert r.status_code == 200, r.text
    assert r.headers.get("x-photo-licence") == OFF_IMAGE_LICENSE_UNCONFIRMED
    assert "3.0" not in r.headers.get("x-photo-licence", "")
    assert "CC-BY-SA" not in r.headers.get("x-photo-licence", "")


# ---------------------------------------------------------------------------
# Luna FIX round 6 (PR #395): the root guard must reject ANY root inside
# /tmp, not just /tmp itself, and PhotoStore must enforce the rule so
# callers cannot bypass it by constructing the store directly.
# ---------------------------------------------------------------------------


def test_store_rejects_tmp_root_itself():
    """/tmp itself is rejected — the old dryrun guard did this by string
    equality; PhotoStore must enforce it too (keep covered)."""
    with pytest.raises(PhotoStoreError):
        PhotoStore(root="/tmp")


def test_store_rejects_root_inside_tmp():
    """Any root INSIDE /tmp is rejected, not just /tmp itself (Luna round
    6: ``--root /tmp/photos`` used to slip through the string-equality
    guard and wrote images under /tmp)."""
    with pytest.raises(PhotoStoreError):
        PhotoStore(root="/tmp/photos")


def test_store_rejects_repo_root():
    """Roots inside the repository are rejected (issue #388 item 1)."""
    repo_root = Path(__file__).resolve().parents[1]
    with pytest.raises(PhotoStoreError):
        PhotoStore(root=repo_root)


# ---------------------------------------------------------------------------
# Luna FIX round 7 (PR #395): when a photo's URL extension changes, the
# fetch must not leave the OLD original behind — find_stored_photo globs
# <root>/<source>/<ean>.* and could return either file, so the API could
# serve a stale photo.
# ---------------------------------------------------------------------------


def test_fetch_replaces_original_when_url_extension_changes(tmp_path):
    """Store .jpg, then re-fetch the same (ean, source) with a URL whose
    extension is .png: the old .jpg must be gone and the lookup must
    deterministically return the new .png."""
    old_url = "https://stale.example/img/photo.jpg"
    new_url = "https://stale.example/img/photo.png"
    store = _store(
        tmp_path, _mock_transport({old_url: _jpeg_bytes(), new_url: _png_bytes()})
    )
    store.fetch(EAN, OFF_SOURCE, old_url)
    old_file = tmp_path / OFF_SOURCE / f"{EAN}.jpg"
    assert old_file.is_file(), "precondition: the .jpg original was stored"
    store.fetch(EAN, OFF_SOURCE, new_url)
    new_file = tmp_path / OFF_SOURCE / f"{EAN}.png"
    assert new_file.is_file(), "the .png original was not written"
    assert not old_file.exists(), "stale .jpg left behind after the .png replace"
    assert find_stored_photo(tmp_path, EAN) == new_file


def test_fetch_replace_prunes_only_same_ean_and_source(tmp_path):
    """The stale-file cleanup is scoped to (ean, source): other EANs and
    other sources keep their files."""
    chain = "chainstore"
    old_url = f"https://scope.example/img/{EAN}.jpg"
    new_url = f"https://scope.example/img/{EAN}.png"
    other_url = f"https://scope.example/img/{OTHER_EAN}.jpg"
    store = _store(
        tmp_path,
        _mock_transport(
            {
                old_url: _jpeg_bytes(),
                new_url: _png_bytes(),
                other_url: _jpeg_bytes(),
            }
        ),
    )
    store.fetch(EAN, OFF_SOURCE, old_url)
    store.fetch(OTHER_EAN, OFF_SOURCE, other_url)
    store.fetch(EAN, chain, old_url)
    other_file = tmp_path / OFF_SOURCE / f"{OTHER_EAN}.jpg"
    chain_file = tmp_path / chain / f"{EAN}.jpg"
    store.fetch(EAN, OFF_SOURCE, new_url)
    assert not (tmp_path / OFF_SOURCE / f"{EAN}.jpg").exists()
    assert other_file.is_file(), "pruned another EAN's file"
    assert chain_file.is_file(), "pruned another source's file"


# ---------------------------------------------------------------------------
# Luna FIX round 8 (PR #395): a file on disk is not provenance. The photo
# route served ANY file matching the EAN under PHOTO_ROOT even with no
# product_photo row — no indexed provenance, no licence. The route must
# require a matching DB row for the selected source before serving and
# return 404 when it is absent.
# ---------------------------------------------------------------------------


def test_photo_api_404_when_no_db_row(api_client, tmp_path, monkeypatch):
    """A stored file with NO product_photo row has no indexed provenance:
    the route returns 404, not 200 (Luna round-8 finding)."""
    import service.routers.v2 as v2mod

    _seed_thumb(tmp_path, EAN)
    monkeypatch.setattr(v2mod, "_v2db", lambda: _StubPhotoDB(None))  # no row
    r = api_client.get(f"/v2/products/{EAN}/photo", params={"size": "thumb"})
    assert r.status_code == 404, r.text


def test_photo_api_404_when_db_unreachable(api_client, tmp_path, monkeypatch):
    """DB unreachable -> the route cannot confirm a row, so it fails closed
    with 404 instead of serving an unindexed file."""
    import service.routers.v2 as v2mod

    class _BoomDB:
        async def fetchrow(self, query: str, *args: object) -> None:
            raise RuntimeError("db unreachable")

    _seed_thumb(tmp_path, EAN)
    monkeypatch.setattr(v2mod, "_v2db", lambda: _BoomDB())
    r = api_client.get(f"/v2/products/{EAN}/photo", params={"size": "thumb"})
    assert r.status_code == 404, r.text


# ---------------------------------------------------------------------------
# Luna FIX round 9 (PR #395): when the OFF licence metadata is MISSING,
# UNPARSABLE, or names a DIFFERENT licence, the fallback must NOT label the
# image CC-BY-SA — that fabricates attribution in the X-Photo-Licence
# header. The fallback must use an unknown/unconfirmed value (or the ACTUAL
# licence the metadata names), so unconfirmed attribution is visible instead
# of a false CC-BY-SA claim.
# ---------------------------------------------------------------------------


def test_off_licence_missing_metadata_never_claims_cc_by_sa():
    """Missing licence metadata -> an unknown/unconfirmed value, never a
    CC-BY-SA claim (round 9: the old fallback labelled these CC-BY-SA)."""
    from crawler.store.photo_store import off_licence_from_metadata

    for missing in (None, ""):
        lic = off_licence_from_metadata(missing)
        assert "CC-BY-SA" not in lic, (
            f"missing metadata still labelled CC-BY-SA: {lic!r}"
        )
        assert "unknown" in lic.lower() or "unconfirmed" in lic.lower(), (
            f"missing metadata not marked unknown/unconfirmed: {lic!r}"
        )


def test_off_licence_unparsable_metadata_never_claims_cc_by_sa():
    """Unparsable licence metadata -> the same unknown/unconfirmed value,
    never a CC-BY-SA claim."""
    from crawler.store.photo_store import off_licence_from_metadata

    lic = off_licence_from_metadata("https://example.com/whatever")
    assert "CC-BY-SA" not in lic, (
        f"unparsable metadata still labelled CC-BY-SA: {lic!r}"
    )
    assert "unknown" in lic.lower() or "unconfirmed" in lic.lower(), (
        f"unparsable metadata not marked unknown/unconfirmed: {lic!r}"
    )


def test_off_licence_other_named_licence_uses_actual_value():
    """Metadata naming a DIFFERENT licence (CC-BY 4.0 here) must carry that
    ACTUAL licence — not be relabelled CC-BY-SA (round 9)."""
    from crawler.store.photo_store import off_licence_from_metadata

    url = "https://creativecommons.org/licenses/by/4.0/"
    lic = off_licence_from_metadata(url)
    assert "CC-BY-SA" not in lic, f"CC-BY 4.0 metadata labelled CC-BY-SA: {lic!r}"
    assert "4.0" in lic, f"the actual version was dropped: {lic!r}"
    assert url in lic, f"the metadata URL was dropped: {lic!r}"


def test_license_for_off_never_claims_cc_by_sa():
    """license_for(OFF) with no resolved attribution must not claim
    CC-BY-SA (it backs the X-Photo-Licence fallback and fetch's default)."""
    from crawler.store.photo_store import license_for

    lic = license_for(OFF_SOURCE)
    assert "CC-BY-SA" not in lic, f"license_for(OFF) claims CC-BY-SA: {lic!r}"
    assert "unknown" in lic.lower() or "unconfirmed" in lic.lower(), lic


def test_fetch_default_licence_for_off_never_claims_cc_by_sa(tmp_path):
    """fetch() without a resolved licence must not record a CC-BY-SA claim
    on the photo (the value lands in product_photo.licence)."""
    routes = {"https://safe.example/x.png": _png_bytes()}
    store = _store(tmp_path, _mock_transport(routes))
    rec = store.fetch(EAN, OFF_SOURCE, "https://safe.example/x.png")
    assert "CC-BY-SA" not in rec.licence, (
        f"default licence claims CC-BY-SA: {rec.licence!r}"
    )
    assert "unknown" in rec.licence.lower() or "unconfirmed" in rec.licence.lower(), (
        rec.licence
    )


def test_photo_api_licence_header_never_claims_cc_by_sa_when_unconfirmed(
    api_client, tmp_path, monkeypatch
):
    """X-Photo-Licence for a row with no resolved licence must not claim
    CC-BY-SA — unconfirmed attribution is served visibly as unconfirmed."""
    import service.routers.v2 as v2mod

    _seed_thumb(tmp_path, EAN)
    monkeypatch.setattr(v2mod, "_v2db", lambda: _StubPhotoDB(""))  # row, no licence
    r = api_client.get(f"/v2/products/{EAN}/photo", params={"size": "thumb"})
    assert r.status_code == 200, r.text
    header = r.headers.get("x-photo-licence", "")
    assert "CC-BY-SA" not in header, (
        f"unconfirmed attribution served as CC-BY-SA: {header!r}"
    )
    assert "unknown" in header.lower() or "unconfirmed" in header.lower(), header


# ---------------------------------------------------------------------------
# Luna FIX round 10 (PR #395): the CC licence parser matched the SUBSTRING
# "creativecommons.org/licenses/<code>/<version>" ANYWHERE in the metadata
# string, without parsing the URL host — so an attacker- or typo-controlled
# host such as https://evil.example/creativecommons.org/licenses/by-sa/4.0/
# was accepted as a genuine CC licence (and http:// too). The parser must
# parse the URL (urllib.parse.urlparse) and require scheme == "https" AND
# hostname exactly "creativecommons.org" (case-insensitive) AND the path
# licenses/<code>/<version>; everything else -> the unconfirmed base.
# ---------------------------------------------------------------------------


def test_off_licence_genuine_cc_url_still_accepted():
    """No regression: the genuine CC URL is still accepted, with the actual
    version from the URL (round 10 pins the accepted string exactly)."""
    from crawler.store.photo_store import off_licence_from_metadata

    url = "https://creativecommons.org/licenses/by-sa/4.0/"
    assert off_licence_from_metadata(url) == (
        "CC-BY-SA 4.0 (Open Food Facts); see " + url
    )


def test_off_licence_rejects_attacker_host_embedding_cc_path():
    """An attacker-controlled host that merely EMBEDS the CC path in its own
    path must NOT be accepted as a genuine CC licence (round 10: the old
    substring regex matched it regardless of the host)."""
    from crawler.store.photo_store import off_licence_from_metadata

    lic = off_licence_from_metadata(
        "https://evil.example/creativecommons.org/licenses/by-sa/4.0/"
    )
    assert lic == OFF_IMAGE_LICENSE_UNCONFIRMED, (
        f"evil host accepted as CC licence: {lic!r}"
    )


def test_off_licence_rejects_non_https_scheme():
    """http:// (non-HTTPS) on the genuine host must NOT be accepted —
    HTTPS is required (round 10)."""
    from crawler.store.photo_store import off_licence_from_metadata

    lic = off_licence_from_metadata("http://creativecommons.org/licenses/by-sa/4.0/")
    assert lic == OFF_IMAGE_LICENSE_UNCONFIRMED, (
        f"non-https URL accepted as CC licence: {lic!r}"
    )


def test_off_licence_rejects_bare_path_without_host():
    """A bare path with no host must NOT be accepted — a hostname is
    required (round 10)."""
    from crawler.store.photo_store import off_licence_from_metadata

    lic = off_licence_from_metadata("/licenses/by-sa/4.0/")
    assert lic == OFF_IMAGE_LICENSE_UNCONFIRMED, (
        f"hostless path accepted as CC licence: {lic!r}"
    )


def test_off_licence_rejects_non_licence_path_on_genuine_host():
    """The genuine host with a path that is NOT licenses/<code>/<version>
    must NOT be accepted (round 10: the path must match too)."""
    from crawler.store.photo_store import off_licence_from_metadata

    lic = off_licence_from_metadata("https://creativecommons.org/whatever")
    assert lic == OFF_IMAGE_LICENSE_UNCONFIRMED, (
        f"non-licence path on the genuine host accepted: {lic!r}"
    )


def test_off_licence_hostname_match_is_case_insensitive():
    """Host matching is case-insensitive (DNS is): the genuine host in any
    casing is still accepted, with the actual version (round 10 pin)."""
    from crawler.store.photo_store import off_licence_from_metadata

    lic = off_licence_from_metadata("https://CreativeCommons.ORG/licenses/by-sa/4.0/")
    assert lic == (
        "CC-BY-SA 4.0 (Open Food Facts); "
        "see https://CreativeCommons.ORG/licenses/by-sa/4.0/"
    )
