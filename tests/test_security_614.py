"""Regression tests for issue #614 (S2): internal env/role leaks + DoS vectors.

(a) POST /v2/users/ 503 bodies must be GENERIC: no REG_DB_DSN / DB_DSN /
    cjena_reg / raw str(exc) in the public JSON. The failure details are
    logged server-side only. These tests are hermetic (no real database):
    the registration pool paths are stubbed, and every DSN-shaped string
    below is a FAKE value — never a real credential.

(b) GET /v0/list must bound its work: a per-IP rate limit (429 +
    Retry-After), an entry cap (MAX_ARCHIVES_LISTED), a hard entry-scan
    budget on the directory walk itself (V0_LIST_SCAN_BUDGET), and the
    filesystem scan off the event loop (run_in_threadpool).

Run: uv run pytest tests/test_security_614.py
"""

from __future__ import annotations

import logging
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.config import settings

# Strings that must NEVER appear in a public 503 body (internal infra
# names) — the leak set named in issue #614.
INTERNAL_NAME_PROBES = (
    "REG_DB_DSN",
    "DB_DSN",
    "cjena_reg",
    "cjena_rw",
    "postgresql://",
)
# Fake secret material used in stubbed exception messages. FAKE values on
# purpose: the tests assert they stay OUT of the public body and INTO the
# server-side log.
FAKE_SECRET = "fake-secret-do-not-leak-614"
FAKE_DSN = f"postgresql://cjena_reg:{FAKE_SECRET}@internal-db.example:5432/cjena"


def _assert_no_internal_names(body_text: str) -> None:
    for probe in INTERNAL_NAME_PROBES:
        assert probe not in body_text, f"503 body leaks {probe!r}: {body_text!r}"
    assert FAKE_SECRET not in body_text


@pytest.fixture
def client(monkeypatch):
    """TestClient with the DB pools stubbed (hermetic, no database).

    Mirrors the pattern in tests/test_api_public_security.py: main.db and
    main.v2_db are AsyncMocks so the lifespan cannot touch a real DB.
    The registration limiter and the v2 limiter are reset so the test
    budget is fresh.
    """
    import service.main as main
    from service.routers import users as users_router
    from service.routers import v2 as v2_router

    saved = (
        main.db,
        main.v2_db,
        settings._reg_db,
        settings.reg_db_dsn,
    )
    settings._reg_db = None
    settings.reg_db_dsn = ""
    main.db = AsyncMock()
    main.v2_db = AsyncMock()
    users_router._registration_limiter.reset()
    v2_router._limiter.reset()
    with TestClient(main.app) as c:
        yield c
    users_router._registration_limiter.reset()
    v2_router._limiter.reset()
    (
        main.db,
        main.v2_db,
        settings._reg_db,
        settings.reg_db_dsn,
    ) = saved


# ---------------------------------------------------------------------------
# (a) generic 503 on the registration endpoint
# ---------------------------------------------------------------------------


def test_503_when_reg_dsn_unset_is_generic(client):
    """reg_db_dsn empty -> generic 503, no env/role/DSN names in the body."""
    r = client.post("/v2/users/", json={"name": "leak-probe-614"})
    assert r.status_code == 503
    body = r.text
    assert r.json() == {"detail": "Registration is temporarily unavailable."}
    _assert_no_internal_names(body)


def test_503_on_pool_construction_failure_does_not_leak(client, monkeypatch, caplog):
    """get_reg_db() raising a detail-rich RuntimeError -> generic 503.

    The exception message names REG_DB_DSN, the cjena_reg role and carries
    a fake DSN; none of it may reach the client, all of it must reach the
    server-side log.
    """

    def _boom():
        raise RuntimeError(f"REG_DB_DSN is not set for role cjena_reg; use {FAKE_DSN}")

    monkeypatch.setattr(settings, "reg_db_dsn", FAKE_DSN)
    monkeypatch.setattr(settings, "get_reg_db", _boom)
    with caplog.at_level(logging.ERROR, logger="service.register"):
        r = client.post("/v2/users/", json={"name": "leak-probe-614"})
    assert r.status_code == 503
    _assert_no_internal_names(r.text)
    # Server-side log DOES carry the details (operators need them).
    log_text = caplog.text
    assert "cjena_reg" in log_text
    assert FAKE_SECRET in log_text


def test_503_on_connect_failure_does_not_leak(client, monkeypatch, caplog):
    """db.connect() raising a detail-rich error -> generic 503, log-only."""

    class _FakePool:
        async def connect(self):
            raise OSError(f"cannot reach internal-db.example: {FAKE_DSN}")

    monkeypatch.setattr(settings, "reg_db_dsn", FAKE_DSN)
    monkeypatch.setattr(settings, "get_reg_db", lambda: _FakePool())
    with caplog.at_level(logging.ERROR, logger="service.register"):
        r = client.post("/v2/users/", json={"name": "leak-probe-614"})
    assert r.status_code == 503
    _assert_no_internal_names(r.text)
    assert FAKE_SECRET in caplog.text


def test_503_on_insert_failure_does_not_leak(client, monkeypatch, caplog):
    """insert_user() failing after connect -> generic 503, log-only."""
    import asyncpg

    class _FakePool:
        async def connect(self):
            return None

        async def insert_user(self, *args, **kwargs):
            raise asyncpg.PostgresError(f"insert failed on cjena_reg: {FAKE_DSN}")

    monkeypatch.setattr(settings, "reg_db_dsn", FAKE_DSN)
    monkeypatch.setattr(settings, "get_reg_db", lambda: _FakePool())
    with caplog.at_level(logging.ERROR, logger="service.register"):
        r = client.post("/v2/users/", json={"name": "leak-probe-614"})
    assert r.status_code == 503
    _assert_no_internal_names(r.text)
    assert FAKE_SECRET in caplog.text


# ---------------------------------------------------------------------------
# (b) /v0/list DoS guards
# ---------------------------------------------------------------------------


@pytest.fixture
def v0_client():
    """A TestClient exposing ONLY the v0 router (no main-app lifespan)."""
    from service.routers import v0 as v0_router

    v0_router._list_limiter.reset()
    app = FastAPI()
    app.include_router(v0_router.router)
    with TestClient(app) as c:
        yield c
    v0_router._list_limiter.reset()


def test_v0_list_normal_call_still_200(v0_client, monkeypatch, tmp_path):
    """A single legitimate request is unaffected by the guards."""
    (tmp_path / "2026-12-08.zip").write_bytes(b"PK\x03\x04fake")
    monkeypatch.setattr(settings, "archive_dir", str(tmp_path))
    r = v0_client.get("/list")
    assert r.status_code == 200
    body = r.json()
    assert [a["date"] for a in body["archives"]] == ["2026-12-08"]


def test_v0_list_rate_limited(v0_client, monkeypatch, tmp_path):
    """Flood beyond the per-IP budget -> 429 with Retry-After."""
    from service.ratelimit import SlidingWindowRateLimiter
    from service.routers import v0 as v0_router

    (tmp_path / "2026-12-08.zip").write_bytes(b"PK\x03\x04fake")
    monkeypatch.setattr(settings, "archive_dir", str(tmp_path))
    # Tight budget for the test; the production value stays 30/min.
    monkeypatch.setattr(
        v0_router,
        "_list_limiter",
        SlidingWindowRateLimiter(max_requests=2, window_seconds=60.0),
    )
    assert v0_client.get("/list").status_code == 200
    assert v0_client.get("/list").status_code == 200
    r = v0_client.get("/list")
    assert r.status_code == 429
    assert "retry-after" in {k.lower() for k in r.headers}


def test_v0_list_entry_cap(monkeypatch, tmp_path):
    """More archives than MAX_ARCHIVES_LISTED -> response is capped."""
    from service.routers import v0 as v0_router

    v0_router._list_limiter.reset()
    n = v0_router.MAX_ARCHIVES_LISTED + 50
    for i in range(n):
        (tmp_path / f"2026-{i // 28 + 1:02d}-{i % 28 + 1:02d}-{i:04d}.zip").write_bytes(
            b"PK\x03\x04fake"
        )
    monkeypatch.setattr(settings, "archive_dir", str(tmp_path))
    app = FastAPI()
    app.include_router(v0_router.router)
    with TestClient(app) as c:
        r = c.get("/list")
    assert r.status_code == 200
    assert len(r.json()["archives"]) == v0_router.MAX_ARCHIVES_LISTED


def test_v0_list_scan_is_bounded(monkeypatch, tmp_path):
    """Issue #614 / PR #231 (Luna FIX verdict): the cap must bound the
    SCAN, not just the output.

    A directory holding more than MAX_ARCHIVES_LISTED zips must not stat()
    every one of them: the endpoint keeps the newest N dates and stats at
    most N entries, so excess entries are never stat()ed.
    """
    import pathlib

    from service.routers import v0 as v0_router

    v0_router._list_limiter.reset()
    n = v0_router.MAX_ARCHIVES_LISTED + 50
    for i in range(n):
        (tmp_path / f"2026-{i // 28 + 1:02d}-{i % 28 + 1:02d}-{i:04d}.zip").write_bytes(
            b"PK\x03\x04fake"
        )
    monkeypatch.setattr(settings, "archive_dir", str(tmp_path))

    real_stat = pathlib.Path.stat
    stat_calls = {"zip": 0}

    def counting_stat(self, *args, **kwargs):
        if self.suffix == ".zip":
            stat_calls["zip"] += 1
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "stat", counting_stat)

    app = FastAPI()
    app.include_router(v0_router.router)
    with TestClient(app) as c:
        r = c.get("/list")
    assert r.status_code == 200
    body = r.json()["archives"]
    # (a) response is capped and newest-first, as before
    assert len(body) == v0_router.MAX_ARCHIVES_LISTED
    dates = [a["date"] for a in body]
    assert dates == sorted(dates, reverse=True)
    # (b) the scan is bounded: excess entries are not all stat()ed.
    # Before the fix every one of the n zips was stat()ed (3 stat calls
    # each: is_file + size + mtime); after it, at most N.
    assert stat_calls["zip"] <= v0_router.MAX_ARCHIVES_LISTED


def test_v0_list_non_files_do_not_displace_valid_archives(monkeypatch, tmp_path):
    """Luna FIX on PR #231: a non-file entry among the NEWEST names must
    not displace older valid archives.

    The old bounded-heap code selected the newest MAX_ARCHIVES_LISTED
    *names* and skipped non-regular entries only AFTER selection, so
    >500 junk entries (e.g. directories named like recent zips) newer
    than the valid archives produced an EMPTY response. The fix filters
    to regular files BEFORE selection: the valid archives must come
    back even with more junk entries than the cap.
    """
    from service.routers import v0 as v0_router

    v0_router._list_limiter.reset()
    # 3 valid archives, OLDEST dates.
    for day in ("01", "02", "03"):
        (tmp_path / f"2026-01-{day}.zip").write_bytes(b"PK\x03\x04fake")
    # Junk newer than every valid archive: 550 DIRECTORIES (non-regular)
    # named like zips — more than MAX_ARCHIVES_LISTED.
    n_junk = v0_router.MAX_ARCHIVES_LISTED + 50
    for i in range(n_junk):
        (tmp_path / f"2027-{i // 28 + 1:02d}-{i % 28 + 1:02d}.zip").mkdir()

    monkeypatch.setattr(settings, "archive_dir", str(tmp_path))
    app = FastAPI()
    app.include_router(v0_router.router)
    with TestClient(app) as c:
        r = c.get("/list")
    assert r.status_code == 200
    dates = [a["date"] for a in r.json()["archives"]]
    # The valid archives survive; the junk directories never appear.
    assert dates == ["2026-01-03", "2026-01-02", "2026-01-01"]
    assert all(a["url"].endswith(".zip") for a in r.json()["archives"])


def test_v0_list_junk_beyond_heap_cap_cannot_evict_archives(monkeypatch, tmp_path):
    """Luna FIX round 3 on PR #231: junk entries beyond the bounded-heap
    cap must not evict valid archives.

    The previous round kept the newest MAX_ARCHIVES_SCANNED *names* in
    the candidate heap and applied the regular-file check only
    afterwards (phase 2), so more than MAX_ARCHIVES_SCANNED junk
    directories with newer names still filled the heap and evicted every
    valid archive from the candidate set. The regular-file check now
    runs DURING the scan, so only files enter the heap: the valid
    archives must be present in the response even with junk exceeding
    the cap.
    """
    from service.routers import v0 as v0_router

    v0_router._list_limiter.reset()
    # Three valid archives, OLDEST dates.
    for day in ("01", "02", "03"):
        (tmp_path / f"2026-01-{day}.zip").write_bytes(b"PK\x03\x04fake")
    # Junk NEWER than every valid archive and beyond the heap cap:
    # MAX_ARCHIVES_SCANNED + 50 directories named like zips.
    n_junk = v0_router.MAX_ARCHIVES_SCANNED + 50
    for i in range(n_junk):
        (tmp_path / f"2027-{i // 28 + 1:02d}-{i % 28 + 1:02d}-{i:04d}.zip").mkdir()

    monkeypatch.setattr(settings, "archive_dir", str(tmp_path))
    app = FastAPI()
    app.include_router(v0_router.router)
    with TestClient(app) as c:
        r = c.get("/list")
    assert r.status_code == 200
    dates = [a["date"] for a in r.json()["archives"]]
    # The valid archives survive; the junk directories never appear.
    assert dates == ["2026-01-03", "2026-01-02", "2026-01-01"]


def test_v0_list_scan_stays_bounded_with_junk(monkeypatch, tmp_path):
    """The scan-phase regular-file filter keeps the stat() budget
    bounded even when the directory is junk-filled.

    Only phase-2 candidate stats count against the MAX_ARCHIVES_SCANNED
    ceiling, and junk directories never enter the candidate heap, so one
    request can never turn into an unbounded stat() storm over a
    junk-filled directory.
    """
    import pathlib

    from service.routers import v0 as v0_router

    v0_router._list_limiter.reset()
    # One valid archive + more junk directories than the hard ceiling.
    (tmp_path / "2026-01-01.zip").write_bytes(b"PK\x03\x04fake")
    n_junk = v0_router.MAX_ARCHIVES_SCANNED + 50
    for i in range(n_junk):
        (tmp_path / f"2027-{i // 28 + 1:02d}-{i % 28 + 1:02d}-{i:04d}.zip").mkdir()

    monkeypatch.setattr(settings, "archive_dir", str(tmp_path))

    real_stat = pathlib.Path.stat
    stat_calls = {"zip": 0}

    def counting_stat(self, *args, **kwargs):
        if self.suffix == ".zip":
            stat_calls["zip"] += 1
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "stat", counting_stat)

    app = FastAPI()
    app.include_router(v0_router.router)
    with TestClient(app) as c:
        r = c.get("/list")
    assert r.status_code == 200
    # Scan is hard-capped: stat() attempts on *.zip entries stop at the
    # ceiling even though the junk far exceeds it.
    assert stat_calls["zip"] <= v0_router.MAX_ARCHIVES_SCANNED


def test_v0_list_huge_directory_bounded_memory(monkeypatch, tmp_path):
    """Luna FIX round 2 on PR #231: the scan must never materialize the
    full .zip name list.

    The previous round sorted and stored EVERY suffix-filtered name
    before the MAX_ARCHIVES_SCANNED ceiling applied, so a directory
    holding a huge number of *.zip entries still made one request
    allocate and sort all of them (unbounded memory and sort time).
    The bounded scan streams the directory once into a min-heap of at
    most MAX_ARCHIVES_SCANNED stems, so peak memory is O(cap), not
    O(all names) — measured here with tracemalloc while the ENTIRE
    directory (far beyond any cap) is streamed — and the response still
    carries the newest MAX_ARCHIVES_LISTED valid files.
    """
    import os
    import tracemalloc

    from service.routers import v0 as v0_router

    n_valid = v0_router.MAX_ARCHIVES_LISTED + 100
    valid_names = [
        f"2026-{i // 28 + 1:02d}-{i % 28 + 1:02d}-{i:04d}.zip" for i in range(n_valid)
    ]
    for name in valid_names:
        (tmp_path / name).write_bytes(b"PK\x03\x04fake")

    # Far beyond any cap: the old sorted-list approach would
    # materialize and sort this many stems in a single request.
    n_junk = 150_000
    streamed = {"n": 0}

    class _JunkEntry:
        """Minimal stand-in for an os.scandir DirEntry: find_archives()
        reads .name and calls .is_file() in the scan phase (Luna FIX
        round 3). Junk is a NON-file entry (is_file() False), so it
        exercises the scan-phase regular-file filter: it must never
        enter the bounded heap. (Yielding real Path objects would make
        the TEST itself allocate + sys.intern 150k path strings,
        masking the measurement.)"""

        __slots__ = ("name",)

        def __init__(self, name):
            self.name = name

        def is_file(self):
            return False

    def huge_scandir(_path):
        def gen():
            for name in valid_names:
                yield tmp_path / name
            for i in range(n_junk):
                streamed["n"] += 1
                # Junk is OLDER than every valid archive and absent
                # from disk: it must never displace or be listed.
                yield _JunkEntry(f"2000-{i:06d}.zip")

        class _FakeDir:
            def __enter__(self):
                return gen()

            def __exit__(self, *exc):
                return False

        return _FakeDir()

    monkeypatch.setattr(os, "scandir", huge_scandir)
    monkeypatch.setattr(settings, "archive_dir", str(tmp_path))
    # Luna FIX round 4 added a hard entry-scan budget to the scandir
    # loop. This test measures HEAP boundedness while the ENTIRE
    # directory streams (its original purpose), so lift the budget
    # above the streamed size here; budget TRUNCATION has its own
    # regression test (test_v0_list_scan_budget_stops_iteration).
    monkeypatch.setattr(
        settings, "v0_list_scan_budget", len(valid_names) + n_junk + 1000
    )

    tracemalloc.start()
    try:
        result = v0_router.find_archives()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    # (a) The ENTIRE directory was streamed (no early exit) ...
    assert streamed["n"] == n_junk
    # ... but memory stayed bounded: at most MAX_ARCHIVES_SCANNED stems
    # are ever held. 150k stems in a materialized sorted list cost well
    # over 10 MB; the bounded heap stays under 1 MB. 4 MB separates
    # the two approaches with a wide margin.
    assert peak < 4 * 1024 * 1024
    # Correctness unchanged: newest MAX_ARCHIVES_LISTED valid files,
    # newest-first; junk never appears.
    assert len(result) == v0_router.MAX_ARCHIVES_LISTED
    dates = [date for date, _size, _mtime in result]
    assert dates == sorted(dates, reverse=True)
    expected = sorted((name[: -len(".zip")] for name in valid_names), reverse=True)[
        : v0_router.MAX_ARCHIVES_LISTED
    ]
    assert dates == expected


def test_v0_list_scan_budget_stops_iteration(monkeypatch, tmp_path, caplog):
    """Luna FIX round 4 on PR #231: the entry-scan budget bounds the
    scandir loop itself.

    The bounded heap and the stat() ceiling bound MEMORY and later
    stats, but NOT scan work: before this fix the loop still examined
    EVERY directory entry (readdir yield + suffix check + is_file() on
    each .zip), so a very large archive directory made every allowed
    request proportional to the full directory size. With a directory
    far larger than the budget, the scan must stop at the budget — the
    excess entries are never examined (not even is_file()'d) — the
    truncation must be logged, and the response must stay well-formed:
    the valid archives within the scanned prefix are listed,
    newest-first.
    """
    import os

    from service.routers import v0 as v0_router

    v0_router._list_limiter.reset()
    budget = 10
    monkeypatch.setattr(settings, "v0_list_scan_budget", budget)

    # Valid archives inside the scanned prefix: real files on disk, so
    # the phase-2 stat pass succeeds.
    valid_dates = [
        "2026-01-01",
        "2026-01-02",
        "2026-01-03",
        "2026-01-04",
        "2026-01-05",
    ]
    for date in valid_dates:
        (tmp_path / f"{date}.zip").write_bytes(b"PK\x03\x04fake")

    # Directory far larger than the budget: 5 valid + 200 junk .zip
    # entries (non-files), yielded by a COUNTED fake scandir.
    n_junk = 200
    pulled = []
    is_file_calls = {"n": 0}

    class _FakeEntry:
        """Minimal stand-in for an os.scandir DirEntry: find_archives()
        reads .name and calls .is_file() during the scan."""

        __slots__ = ("name", "_is_file")

        def __init__(self, name, is_file):
            self.name = name
            self._is_file = is_file

        def is_file(self):
            is_file_calls["n"] += 1
            return self._is_file

    def counted_scandir(_path):
        def gen():
            for date in valid_dates:
                pulled.append(date)
                yield _FakeEntry(f"{date}.zip", True)
            for i in range(n_junk):
                pulled.append(i)
                # Junk is OLDER than every valid archive and a non-file:
                # it must never enter the heap or be listed.
                yield _FakeEntry(f"2000-{i:06d}.zip", False)

        class _FakeDir:
            def __enter__(self):
                return gen()

            def __exit__(self, *exc):
                return False

        return _FakeDir()

    monkeypatch.setattr(os, "scandir", counted_scandir)
    monkeypatch.setattr(settings, "archive_dir", str(tmp_path))

    with caplog.at_level(logging.WARNING, logger="service.routers.v0"):
        result = v0_router.find_archives()

    # (a) The scan stopped at the budget: exactly `budget` entries were
    # examined — is_file() IS the per-.zip-entry scan work, and it ran
    # on exactly the first `budget` entries; the excess entries were
    # never scanned. The loop pulls one entry past the budget as its
    # single-entry lookahead that detects "more remain" — O(1), no scan
    # work — so `pulled` is at most budget + 1, far below the total.
    assert is_file_calls["n"] == budget
    assert budget < len(pulled) <= budget + 1
    assert len(pulled) < len(valid_dates) + n_junk
    # (b) The truncation is recorded server-side (operators need it;
    # the response shape is unchanged).
    assert "truncated" in caplog.text
    assert str(budget) in caplog.text
    # (c) Response still well-formed: the valid archives within the
    # scanned prefix, newest-first.
    dates = [date for date, _size, _mtime in result]
    assert dates == sorted(valid_dates, reverse=True)


def test_v0_list_scan_runs_off_event_loop(monkeypatch, tmp_path):
    """find_archives is awaited via run_in_threadpool, not called inline.

    Pinned by monkeypatching the threadpool helper: the handler must call
    it (proof the sync filesystem scan does not run on the event loop).
    """
    from service.routers import v0 as v0_router

    v0_router._list_limiter.reset()
    (tmp_path / "2026-12-08.zip").write_bytes(b"PK\x03\x04fake")
    monkeypatch.setattr(settings, "archive_dir", str(tmp_path))
    called = {"n": 0}
    real = v0_router.run_in_threadpool

    async def _spy(fn, *args, **kwargs):
        called["n"] += 1
        return await real(fn, *args, **kwargs)

    monkeypatch.setattr(v0_router, "run_in_threadpool", _spy)
    app = FastAPI()
    app.include_router(v0_router.router)
    with TestClient(app) as c:
        assert c.get("/list").status_code == 200
    assert called["n"] == 1
