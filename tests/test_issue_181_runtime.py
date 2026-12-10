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
    assert settings.uvicorn_workers == 4
    assert settings.v2_db_max_connections == 2
    assert settings.v2_db_max_connections * settings.uvicorn_workers <= 10


def test_multiworker_pool_rejects_unsafe_explicit_size(monkeypatch):
    from service.config import Settings

    monkeypatch.setenv("UVICORN_WORKERS", "4")
    monkeypatch.setenv("V2_DB_CONNECTION_BUDGET", "10")
    monkeypatch.setenv("V2_DB_MAX_CONNECTIONS", "3")
    with pytest.raises(ValueError, match="CONNECTION_BUDGET"):
        Settings()
