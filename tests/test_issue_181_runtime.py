"""Regression coverage for issue #181 runtime readiness and lookup caches."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest
from fastapi import HTTPException


class _LookupDb:
    def __init__(self) -> None:
        self.calls = 0

    async def fetch(self, query: str, *args: object):
        self.calls += 1
        if "public.chains" in query:
            return [{"id": 7, "code": "konzum"}]
        return [{"store_id": 11}, {"store_id": 12}]


def test_topology_lookups_are_cached_per_worker(monkeypatch):
    import service.routers.v2 as v2

    db = _LookupDb()
    cache = v2._LookupCache(300)
    monkeypatch.setattr(v2, "_lookup_cache", cache)
    monkeypatch.setattr(v2, "_v2db", lambda: db)

    async def run():
        assert await v2._chain_id_to_code() == {7: "konzum"}
        assert await v2._chain_id_to_code() == {7: "konzum"}
        assert await v2._town_store_ids(9) == [11, 12]
        assert await v2._town_store_ids(9) == [11, 12]

    asyncio.run(run())
    assert db.calls == 2


def test_topology_cache_expiry_reloads_lookup(monkeypatch):
    import service.routers.v2 as v2

    db = _LookupDb()
    cache = v2._LookupCache(0.001)
    monkeypatch.setattr(v2, "_lookup_cache", cache)
    monkeypatch.setattr(v2, "_v2db", lambda: db)

    async def run():
        await v2._town_store_ids(9)
        await asyncio.sleep(0.01)
        await v2._town_store_ids(9)

    asyncio.run(run())
    assert db.calls == 2


def test_topology_cache_uses_fresh_data_after_pool_rebind(monkeypatch):
    import service.routers.v2 as v2

    class Pool:
        def __init__(self, store_id: int) -> None:
            self.store_id = store_id

        async def fetch(self, query: str, *args: object):
            return [{"store_id": self.store_id}]

    first = Pool(11)
    second = Pool(22)
    cache = v2._LookupCache(300)
    monkeypatch.setattr(v2, "_lookup_cache", cache)
    monkeypatch.setattr(v2, "_v2db", lambda: first)

    async def run():
        assert await v2._town_store_ids(9) == [11]
        monkeypatch.setattr(v2, "_v2db", lambda: second)
        assert await v2._town_store_ids(9) == [22]

    asyncio.run(run())


def test_topology_cache_is_bounded_and_evicts_least_recently_used(monkeypatch):
    """Luna FIX (PR #236): the per-worker lookup cache must stay bounded —
    an unauthenticated caller enumerating town ids cannot grow it without
    limit. Past the cap the coldest entries are evicted; cached lookups
    still serve from cache."""
    import service.routers.v2 as v2

    db = _LookupDb()
    cache = v2._LookupCache(300, max_entries=4)
    monkeypatch.setattr(v2, "_lookup_cache", cache)
    monkeypatch.setattr(v2, "_v2db", lambda: db)

    async def run():
        # Enumerate ten distinct town ids: the cache holds at most four.
        for town_id in range(10):
            assert await v2._town_store_ids(town_id) == [11, 12]
        assert len(cache._values) == 4
        assert db.calls == 10  # every distinct id missed exactly once

        # The coldest towns were evicted; a lookup for one reloads it.
        assert await v2._town_store_ids(0) == [11, 12]
        assert db.calls == 11
        # A surviving hot town is still served from cache (no new fetch).
        assert await v2._town_store_ids(9) == [11, 12]
        assert db.calls == 11
        # Re-hitting an existing key never grows the cache past the cap.
        await v2._town_store_ids(9)
        assert len(cache._values) == 4

    asyncio.run(run())


def test_topology_cache_sweeps_expired_entries_on_insert(monkeypatch):
    """Luna FIX (PR #236): an insert past the cap sweeps expired entries
    before evicting least-recently-used ones, so dead entries cannot keep
    hot entries resident."""
    import service.routers.v2 as v2

    db = _LookupDb()
    cache = v2._LookupCache(0.001, max_entries=4)
    monkeypatch.setattr(v2, "_lookup_cache", cache)
    monkeypatch.setattr(v2, "_v2db", lambda: db)

    async def run():
        for town_id in range(4):
            await v2._town_store_ids(town_id)
        await asyncio.sleep(0.01)  # all four entries expire, still resident
        assert len(cache._values) == 4
        # One insert past the cap sweeps all four expired entries first...
        await v2._town_store_ids(4)
        assert len(cache._values) == 1
        # ...so the fresh entry survives and serves from cache.
        assert await v2._town_store_ids(4) == [11, 12]
        assert db.calls == 5

    asyncio.run(run())


def test_readiness_reports_database_data_date(monkeypatch):
    import service.main as main

    class ReadyDb:
        async def fetchval(self, query: str):
            assert "chain_latest_price" in query
            return date(2026, 12, 10)

    monkeypatch.setattr(main, "v2_db", ReadyDb())
    assert asyncio.run(main.readiness_check()) == {
        "status": "ready",
        "data_date": "2026-12-10",
    }


def test_readiness_normalizes_datetime_to_date(monkeypatch):
    # Luna FIX on PR #236: if `latest_price` ever becomes a timestamp, max()
    # returns a datetime (a date subclass); the readiness check must report the
    # pure calendar date, not a string carrying a spurious time component.
    import service.main as main
    from datetime import datetime as _dt

    class TimestampDb:
        async def fetchval(self, query: str):
            assert "chain_latest_price" in query
            return _dt(2026, 12, 10, 13, 45, 30)

    monkeypatch.setattr(main, "v2_db", TimestampDb())
    assert asyncio.run(main.readiness_check()) == {
        "status": "ready",
        "data_date": "2026-12-10",
    }


@pytest.mark.parametrize("result", [None, RuntimeError("database down")])
def test_readiness_rejects_missing_data_or_database_failure(monkeypatch, result):
    import service.main as main

    class NotReadyDb:
        async def fetchval(self, query: str):
            if isinstance(result, Exception):
                raise result
            return result

    monkeypatch.setattr(main, "v2_db", NotReadyDb())
    with pytest.raises(HTTPException, match="ready|data") as exc:
        asyncio.run(main.readiness_check())
    assert exc.value.status_code == 503


def test_multiworker_pool_defaults_stay_within_connection_budget(monkeypatch):
    from service.config import Settings

    for name in (
        "UVICORN_WORKERS",
        "V2_DB_CONNECTION_BUDGET",
        "V2_DB_MAX_CONNECTIONS",
        "V2_DB_MIN_CONNECTIONS",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings()
    # Safe default: one worker (shared/edge rate limiting is a prerequisite
    # for more); the whole budget then belongs to that single worker.
    assert settings.uvicorn_workers == 1
    assert settings.v2_db_max_connections == 10
    assert settings.v2_db_max_connections * settings.uvicorn_workers <= 10


def test_multiworker_pool_rejects_unsafe_explicit_size(monkeypatch):
    from service.config import Settings

    monkeypatch.setenv("UVICORN_WORKERS", "4")
    monkeypatch.setenv("V2_DB_CONNECTION_BUDGET", "10")
    monkeypatch.setenv("V2_DB_MAX_CONNECTIONS", "3")
    with pytest.raises(ValueError, match="CONNECTION_BUDGET"):
        Settings()


def test_v2_pool_defaults_scale_to_single_safe_worker_within_budget(monkeypatch):
    """Luna FIX (PR #236, round 3): the safe default is ONE worker (more
    requires shared/edge rate limiting first), so the whole budget derives
    to that worker (10 / 1 -> min 10, max 10). BOTH pool bounds still come
    from the worker budget, so the aggregate minimum and maximum stay at or
    below it for any worker count."""
    from service.config import Settings

    for name in (
        "UVICORN_WORKERS",
        "V2_DB_CONNECTION_BUDGET",
        "V2_DB_MAX_CONNECTIONS",
        "V2_DB_MIN_CONNECTIONS",
    ):
        monkeypatch.delenv(name, raising=False)
    settings = Settings()
    assert settings.uvicorn_workers == 1
    assert settings.v2_db_min_connections == 10
    assert settings.v2_db_max_connections == 10
    # Aggregate minimum and maximum both honour the budget.
    assert (
        settings.v2_db_min_connections * settings.uvicorn_workers
        <= settings.v2_db_connection_budget
    )
    assert (
        settings.v2_db_max_connections * settings.uvicorn_workers
        <= settings.v2_db_connection_budget
    )


def test_v2_pool_bounds_scale_with_budget_and_workers(monkeypatch):
    """Luna FIX (PR #236): the per-worker derivation tracks the budget —
    budget 8 / 4 workers -> 2 per worker; budget 4 / 4 workers -> the
    one-connection floor."""
    from service.config import Settings

    for name in ("V2_DB_MAX_CONNECTIONS", "V2_DB_MIN_CONNECTIONS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("UVICORN_WORKERS", "4")

    monkeypatch.setenv("V2_DB_CONNECTION_BUDGET", "8")
    settings = Settings()
    assert settings.v2_db_max_connections == 2
    assert settings.v2_db_min_connections == 2
    assert settings.v2_db_max_connections * 4 <= 8

    monkeypatch.setenv("V2_DB_CONNECTION_BUDGET", "4")
    settings = Settings()
    assert settings.v2_db_max_connections == 1
    assert settings.v2_db_min_connections == 1
    assert settings.v2_db_max_connections * 4 <= 4


def test_v2_pool_validates_explicit_bounds_against_budget(monkeypatch):
    """Luna FIX (PR #236): explicit overrides are validated as a pair —
    an in-budget pair is accepted; min > max and an aggregate minimum over
    the budget fail fast at startup."""
    from service.config import Settings

    monkeypatch.setenv("UVICORN_WORKERS", "4")
    monkeypatch.setenv("V2_DB_CONNECTION_BUDGET", "10")

    # In-budget explicit pair (aggregate 4..8 <= 10) is accepted.
    monkeypatch.setenv("V2_DB_MIN_CONNECTIONS", "1")
    monkeypatch.setenv("V2_DB_MAX_CONNECTIONS", "2")
    settings = Settings()
    assert settings.v2_db_min_connections == 1
    assert settings.v2_db_max_connections == 2

    # min > max is rejected.
    monkeypatch.setenv("V2_DB_MIN_CONNECTIONS", "3")
    with pytest.raises(ValueError, match="must be >="):
        Settings()

    # Aggregate minimum over the budget is rejected (5 * 4 > 10).
    monkeypatch.setenv("V2_DB_MIN_CONNECTIONS", "5")
    monkeypatch.setenv("V2_DB_MAX_CONNECTIONS", "5")
    with pytest.raises(ValueError, match=r"MIN_CONNECTIONS \* UVICORN_WORKERS"):
        Settings()


def _capture_uvicorn_run(main, monkeypatch):
    """Patch service.main's uvicorn.run + logging setup; return the calls."""
    calls: list[tuple[tuple, dict]] = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(main.uvicorn, "run", fake_run)
    monkeypatch.setattr(main.logging, "basicConfig", lambda **kwargs: None)
    return calls


def test_main_launcher_passes_configured_workers_to_uvicorn(monkeypatch):
    """Luna FIX (PR #236): the documented startup path — `uv run -m
    service.main` / the Dockerfile CMD, i.e. main() — must hand the
    configured worker count to uvicorn. The bare `uvicorn service.main:app`
    CLI cannot do this (it never runs main() and uvicorn defaults to one
    worker), which is why the module launcher is the documented production
    entry point and the README/Dockerfile pin it. The safe default is ONE
    worker; an operator who has configured shared/edge rate limiting can
    still override with UVICORN_WORKERS (the override path is pinned too)."""
    import service.main as main
    from service.config import Settings

    calls = _capture_uvicorn_run(main, monkeypatch)
    monkeypatch.setattr(main.settings, "debug", False)
    # No UVICORN_WORKERS override in effect: the safe single-worker default.
    monkeypatch.delenv("UVICORN_WORKERS", raising=False)
    monkeypatch.setattr(main.settings, "uvicorn_workers", Settings().uvicorn_workers)
    assert main.settings.uvicorn_workers == 1
    main.main()

    assert len(calls) == 1
    args, kwargs = calls[0]
    # Workers require an import string, not the app object.
    assert args == ("service.main:app",)
    assert kwargs["workers"] == 1
    assert kwargs["reload"] is False

    # The env override still works for operators who met the shared-rate-
    # limiting prerequisite: a configured count >1 is passed through.
    monkeypatch.setattr(main.settings, "uvicorn_workers", 4)
    main.main()
    assert len(calls) == 2
    _args, kwargs = calls[1]
    assert kwargs["workers"] == 4
    assert kwargs["reload"] is False


def test_main_launcher_debug_mode_uses_single_reloading_worker(monkeypatch):
    """Debug mode keeps uvicorn's single reloader process (reload and
    workers are mutually exclusive), regardless of UVICORN_WORKERS."""
    import service.main as main

    calls = _capture_uvicorn_run(main, monkeypatch)
    monkeypatch.setattr(main.settings, "debug", True)
    monkeypatch.setattr(main.settings, "uvicorn_workers", 4)
    main.main()

    assert len(calls) == 1
    _args, kwargs = calls[0]
    assert kwargs["workers"] == 1
    assert kwargs["reload"] is True


def test_v2_pool_max_connections_rejects_non_positive(monkeypatch):
    """Luna FIX (PR #236, round 4): V2_DB_MAX_CONNECTIONS is parsed with
    the same positivity guard as the minimum, so 0 or a negative value
    fails fast at startup instead of breaking pool startup later."""
    from service.config import Settings

    for name in (
        "UVICORN_WORKERS",
        "V2_DB_CONNECTION_BUDGET",
        "V2_DB_MIN_CONNECTIONS",
    ):
        monkeypatch.delenv(name, raising=False)

    monkeypatch.setenv("V2_DB_MAX_CONNECTIONS", "0")
    with pytest.raises(ValueError, match="V2_DB_MAX_CONNECTIONS must be at least 1"):
        Settings()

    monkeypatch.setenv("V2_DB_MAX_CONNECTIONS", "-3")
    with pytest.raises(ValueError, match="V2_DB_MAX_CONNECTIONS must be at least 1"):
        Settings()
