"""Issue cjena-hr#562 (S3): GET /v2/basket/ store rows must carry
`store_type` — the REAL type from public.stores (the same column the
towns/stores endpoints already expose), not a hardcoded chain map.

Offline tests: the v2 pool is faked (the
``test_api_basket.py::test_basket_boundary_offline_fake_db`` pattern), so
no seeded DB is needed. Proven:

- a fake store row with ``store_type`` passes through verbatim (real value,
  e.g. ``benzinska_postaja`` / ``kiosk``);
- a row WITHOUT the key (an offline test double that predates #562) or with
  ``None`` yields ``store_type: null`` — "unknown type" stays null and is
  never invented (the issue's data caveats: mueller rows are null, some
  kiosks have empty addresses);
- the store query really joins ``public.stores`` and selects
  ``s.type AS store_type`` (a join, not a chain map);
- the field is ADDITIVE: the nine pre-existing row keys, the ranking rule
  (complete stores only) and ``cheapest`` are unchanged.

Run (from fork/):
    uv run --frozen pytest tests/test_storetype562.py -v
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

import service.routers.v2 as v2mod

# The nine row keys GET /v2/basket/ carried before #562 (issue "What").
PRE_562_KEYS = {
    "chain",
    "chain_name",
    "store_code",
    "address",
    "complete",
    "missing_count",
    "missing_eans",
    "total",
    "items",
}


class FakeV2Db:
    """Records queries; store rows come from ``store_rows`` (default: one
    row WITHOUT ``store_type`` — the pre-#562 test-double shape)."""

    def __init__(self, store_rows):
        self.store_rows = store_rows
        self.queries: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql, *args):
        self.queries.append((sql, args))
        if "cjena.towns" in sql:
            return {"name": "Fakestown"}
        return None

    async def fetch(self, sql, *args):
        self.queries.append((sql, args))
        if "cjena.store_town" in sql:
            return [dict(r) for r in self.store_rows]
        # No product/chain-product rows: every requested EAN is unknown.
        return []


def _client(monkeypatch, store_rows):
    fake = FakeV2Db(store_rows)
    monkeypatch.setattr(v2mod, "_v2db", lambda: fake)
    app = FastAPI()
    app.include_router(v2mod.router, prefix="/v2")  # same mount as service.main
    return TestClient(app), fake


def test_store_rows_carry_real_store_type(monkeypatch):
    """A store row's REAL type passes through verbatim — no chain map."""
    rows = [
        {
            "store_id": 1,
            "chain_code": "ina",
            "store_code": "S062",
            "address": "Ulica kralja Zvonimira 111",
            "store_type": "benzinska_postaja",
        },
        {
            "store_id": 2,
            "chain_code": "tisak",
            "store_code": "K1",
            "address": None,
            "store_type": "kiosk",
        },
    ]
    client, _ = _client(monkeypatch, rows)
    r = client.get("/v2/basket/", params={"town": "fake-town", "eans": "111"})
    assert r.status_code == 200, r.text
    stores = r.json()["stores"]
    assert [s["store_type"] for s in stores] == ["benzinska_postaja", "kiosk"]


def test_missing_or_null_store_type_stays_null(monkeypatch):
    """Unknown type is honest null, never an invented value.

    Two shapes: a row WITHOUT the key (offline doubles that predate #562 —
    ``.get`` keeps them working) and a row whose real ``s.type`` IS NULL
    (live data: mueller rows). Neither may pick up a chain-map guess.
    """
    rows = [
        {"store_id": 1, "chain_code": "mueller", "store_code": "M1", "address": "X"},
        {
            "store_id": 2,
            "chain_code": "ina",
            "store_code": "S1",
            "address": "Y",
            "store_type": None,
        },
    ]
    client, _ = _client(monkeypatch, rows)
    r = client.get("/v2/basket/", params={"town": "fake-town", "eans": "111"})
    assert r.status_code == 200, r.text
    stores = r.json()["stores"]
    assert all("store_type" in s for s in stores), "key must be present, even when null"
    assert [s["store_type"] for s in stores] == [None, None]


def test_store_type_comes_from_stores_join(monkeypatch):
    """The store query selects ``s.type AS store_type`` off the
    ``public.stores`` join — the same column the towns/stores endpoints use."""
    client, fake = _client(
        monkeypatch,
        [{"store_id": 1, "chain_code": "ina", "store_code": "S1", "address": "Z"}],
    )
    r = client.get("/v2/basket/", params={"town": "fake-town", "eans": "111"})
    assert r.status_code == 200, r.text
    store_sql = next(sql for sql, _ in fake.queries if "cjena.store_town" in sql)
    assert "s.type AS store_type" in store_sql
    assert "public.stores" in store_sql


def test_field_is_additive_and_ranking_unchanged(monkeypatch):
    """All nine pre-#562 keys remain; incomplete stores still never rank."""
    rows = [
        {
            "store_id": 1,
            "chain_code": "lidl",
            "store_code": "S1",
            "address": "A",
            "store_type": "super",
        }
    ]
    client, _ = _client(monkeypatch, rows)
    r = client.get("/v2/basket/", params={"town": "fake-town", "eans": "111,222"})
    assert r.status_code == 200, r.text
    body = r.json()
    s = body["stores"][0]
    assert PRE_562_KEYS <= set(s), "pre-#562 keys must survive"
    assert set(s) == PRE_562_KEYS | {
        "store_type",
        "offer_scope",
        "distance_km",
        "town_name",
    }
    # Both EANs unknown → the single store is incomplete → no ranking.
    assert s["complete"] is False
    assert s["total"] is None
    assert body["ranking"] == []
    assert body["cheapest"] is None
