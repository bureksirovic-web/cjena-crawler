"""Regression tests for cjena-crawler#113 — GET /v2/basket/ must dedup
store rows by store_id, exactly like POST /v2/basket/plan/ already does.

Defect: GET /v2/basket/ builds ``store_rows`` straight from the
``cjena.store_town`` join and never deduplicates by ``store_id``. The
mapping can carry the same physical store more than once (cjena-crawler#10:
Zagreb has rows "tommy:10142" and "tommy:10142#2", both resolving to
public.stores.id 701), so API callers received duplicate store rows in
``stores``/``ranking`` even though the plan endpoint already collapsed them
with a ``seen_store_ids`` set.

Fix: the identical ``seen_store_ids`` dedup (first row wins; the duplicate
rows are identical in every field read here) applied right after the GET
fetch.

Offline tests: the v2 pool is faked with the in-memory ``FakePool`` pattern
of tests/test_api_basket_plan.py / tests/test_nullprice609.py — deterministic,
no live DB, no network. Falsification standard: without the dedup lines the
duplicate store appears TWICE in ``stores`` and ``ranking`` (one row per
mapping row), so the "exactly once" assertions fail.

Run (from fork/):
    uv run pytest tests/test_basket_dedup_113.py -v
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BASKET_URL = "/v2/basket/"

TOWN = {"id": 1, "slug": "zagreb", "name": "Zagreb"}


class FakePool:
    """In-memory stand-in for the read-only v2 pool (same pattern as
    tests/test_api_basket_plan.py / tests/test_nullprice609.py): dispatches
    on SQL text. ``eff_price`` is computed from ``regular_price`` /
    ``special_price`` with the SAME COALESCE/LEAST rule as the real SQL."""

    def __init__(
        self,
        *,
        stores: list[dict[str, Any]] | None = None,
        products: dict[str, int] | None = None,
        chain_products: list[dict[str, Any]] | None = None,
        prices: list[dict[str, Any]] | None = None,
    ) -> None:
        self.stores = stores or []
        self.products = products or {}
        self.chain_products = chain_products or []
        self.prices = prices or []

    @staticmethod
    def _eff(reg: Any, spec: Any) -> Any:
        a = reg if reg is not None else spec
        b = spec if spec is not None else reg
        if a is None or b is None:
            return None
        return min(a, b)

    async def fetchrow(self, sql: str, *args: Any):
        if "FROM cjena.towns" in sql:
            return dict(TOWN)
        return None

    async def fetch(self, sql: str, *args: Any):
        if "FROM cjena.store_town" in sql:
            return [dict(r) for r in self.stores]
        if "FROM public.products" in sql:
            eans = args[0]
            return [
                {"id": pid, "ean": ean}
                for ean in eans
                if (pid := self.products.get(ean)) is not None
            ]
        if "FROM public.chain_products" in sql:
            pids = set(args[0])
            return [dict(r) for r in self.chain_products if r["product_id"] in pids]
        if "FROM public.prices" in sql:
            cps = set(args[0])
            rows = []
            for r in self.prices:
                if r["chain_product_id"] not in cps:
                    continue
                row = dict(r)
                row["eff_price"] = self._eff(
                    row.get("regular_price"), row.get("special_price")
                )
                rows.append(row)
            return rows
        return []


def _store(sid: int, chain: str, code: str, addr: str) -> dict[str, Any]:
    return {
        "store_id": sid,
        "chain_code": chain,
        "store_code": code,
        "address": addr,
        "store_type": None,
    }


def _price(cp: int, sid: int, reg: float) -> dict[str, Any]:
    return {
        "chain_product_id": cp,
        "store_id": sid,
        "price_date": dt.date(2026, 12, 5),
        "available": True,
        "regular_price": Decimal(str(reg)),
        "special_price": None,
        "unit_price": Decimal(str(reg)),
    }


@pytest.fixture
def api(monkeypatch):
    """Callable building a TestClient backed by a FakePool (same fixture
    pattern as tests/test_api_basket_plan.py / tests/test_nullprice609.py)."""
    import service.routers.v2 as v2mod
    from service.config import settings
    from service.ratelimit import SlidingWindowRateLimiter

    # The router-level limiter is built at import time; give tests headroom.
    monkeypatch.setattr(v2mod, "_limiter", SlidingWindowRateLimiter(1_000_000))

    def _client(pool: FakePool) -> TestClient:
        # _v2db() resolves settings.get_v2_db() per request — patch the getter.
        monkeypatch.setattr(settings, "get_v2_db", lambda: pool)
        app = FastAPI()
        # Mount exactly as service/main.py does (prefix="/v2").
        app.include_router(v2mod.router, prefix="/v2")
        return TestClient(app)

    return _client


def test_duplicate_store_row_appears_once_in_stores_and_ranking(api):
    """cjena-crawler#113: a town whose store_town mapping carries a
    duplicate store row must return that store exactly once.

    Mirrors the real data-level duplicate (cjena-crawler#10): store_id 701
    is mapped twice ("tommy:10142" and "tommy:10142#2" both resolve to the
    same public.stores row), so the join yields two rows with the same
    store_id. A second, distinct store is present to prove dedup does not
    collapse unrelated rows.

    Falsification: without the seen_store_ids dedup in GET /basket/, the
    duplicate store appears twice in ``stores`` and twice in ``ranking``
    (one entry per mapping row) and these assertions fail.
    """
    pool = FakePool(
        stores=[
            _store(701, "tommy", "10142", "Ilica 1"),
            _store(701, "tommy", "10142", "Ilica 1"),  # duplicate mapping row
            _store(2, "spar", "S2", "Trg 2"),
        ],
        products={"A1": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[
            _price(1001, 701, 2.00),
            _price(1001, 2, 3.00),
        ],
    )
    r = api(pool).get(BASKET_URL, params={"town": "zagreb", "eans": "A1"})
    assert r.status_code == 200, r.text
    body = r.json()
    # Exactly one row per physical store: the duplicated store appears once,
    # the distinct store is untouched.
    assert len(body["stores"]) == 2
    assert [s["store_code"] for s in body["stores"]].count("10142") == 1
    assert [s["store_code"] for s in body["stores"]].count("S2") == 1
    # The ranking carries the duplicated store exactly once too.
    assert len(body["ranking"]) == 2
    assert [s["store_code"] for s in body["ranking"]].count("10142") == 1
    # The duplicated store is complete and ranked with its real total.
    dup = next(s for s in body["stores"] if s["store_code"] == "10142")
    assert dup["complete"] is True
    assert dup["total"] == 2.00
    assert body["cheapest"]["store_code"] == "10142"


def test_town_mapped_only_to_duplicate_rows_returns_single_store(api):
    """Every mapping row resolves to the SAME store (the extreme case of
    cjena-crawler#10): the response must carry that one store once in
    ``stores`` and ``ranking``, and it must win as ``cheapest``.

    Falsification: without the dedup, ``stores``/``ranking`` would list the
    same store twice and ``len(...) == 1`` fails.
    """
    pool = FakePool(
        stores=[
            _store(701, "tommy", "10142", "Ilica 1"),
            _store(701, "tommy", "10142", "Ilica 1"),  # duplicate mapping row
        ],
        products={"A1": 101},
        chain_products=[{"id": 1001, "chain_id": 1, "product_id": 101}],
        prices=[_price(1001, 701, 2.00)],
    )
    r = api(pool).get(BASKET_URL, params={"town": "zagreb", "eans": "A1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert len(body["stores"]) == 1
    assert body["stores"][0]["store_code"] == "10142"
    assert len(body["ranking"]) == 1
    assert body["ranking"][0]["store_code"] == "10142"
    assert body["cheapest"]["store_code"] == "10142"
    assert body["cheapest"]["total"] == 2.00
