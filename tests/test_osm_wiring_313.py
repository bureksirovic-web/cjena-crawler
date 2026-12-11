"""Offline wiring tests for the #313 part 2 municipality widening (PR #371).

Luna FIX on PR #371: "The reader is not wired into the live nearby lookup."
These tests pin the wiring of ``service/osm_municipality.py`` into
``v2._nearby_prices_for_missing`` WITHOUT a database, sudo or network:

* the town's scope stores and the radius nearby set are empty (the
  "empty product page despite sales nearby" state);
* a MOCKED artifact (tmp_path JSON, pointed at via the module's default
  path) assigns a store to a municipality polygon-adjacent to the town's;
* the widened candidate query is answered by an in-memory FakeDb.

The three required proofs (per the finding):
  (a) adjacent-municipality stores ARE included when the town scope is empty
      (test_empty_scope_includes_adjacent_municipality_store);
  (b) artifact absent -> behaviour unchanged, no regression
      (test_absent_artifact_behaves_exactly_as_today);
  (c) malformed artifact -> logged, no crash
      (test_malformed_artifact_is_logged_and_does_not_crash).

Plus contract pins: the widening only runs when the radius scan resolved
nothing, an unknown town municipality keeps the ring behaviour, and the
municipality-key prefix strip matches the SQL-side rule.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
from typing import Any

import pytest

from service import osm_municipality
import service.routers.v2 as v2mod

TODAY = dt.date(2026, 12, 11)

# The artifact fixture: town municipality "A" is polygon-adjacent to "B";
# store "bipA:1" sits in A (the town's own municipality — already covered by
# the town scope), store "bipB:2" sits in the ADJACENT municipality B.
ARTIFACT = {
    "counts": {"stores_total": 2, "assigned": 2},
    "assignment": {
        "bipA:1": {"municipality": "A", "reason": None},
        "bipB:2": {"municipality": "B", "reason": None},
    },
    "adjacency": [["A", "B"]],
}


@pytest.fixture(autouse=True)
def _clear_reader_cache():
    """The reader caches per resolved path; every test starts cold."""
    osm_municipality._load_cached.cache_clear()
    yield
    osm_municipality._load_cached.cache_clear()


class FakeDb:
    """In-memory stand-in for the v2 pool.

    Dispatches on SQL text:
    * the widened-store query (``c.code || ':' || s.code = ANY($1::text[])``)
      is answered from ``store_rows`` filtered by the passed store keys;
    * the batched price scan (``chain_products listing``) is answered from
      ``prices`` filtered by the requested listing ids and store ids.
    Records every (sql, args) pair for assertions.
    """

    def __init__(
        self,
        *,
        store_rows: list[dict[str, Any]] | None = None,
        prices: list[dict[str, Any]] | None = None,
    ) -> None:
        self.store_rows = store_rows or []
        self.prices = prices or []
        self.queries: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.queries.append((sql, args))
        if "ANY($1::text[])" in sql and "FROM public.stores" in sql:
            keys = set(args[0])
            return [dict(r) for r in self.store_rows if r["key"] in keys]
        if "chain_products listing" in sql:
            listing_ids = set(args[0])
            store_ids = set(args[2])
            return [
                dict(r)
                for r in self.prices
                if r["chain_product_id"] in listing_ids and r["store_id"] in store_ids
            ]
        return []


def _store_row(store_id: int, key: str, distance_m: float) -> dict[str, Any]:
    chain, code = key.split(":", 1)
    return {
        "key": key,
        "store_id": store_id,
        "distance_m": distance_m,
        "town_name": "Novi Vinodolski",
        "chain_code": chain,
        "store_code": code,
        "address": "Ilica 1",
        "store_type": "prodavaonica",
        "nearby": True,
        "outside_town_scope": True,
    }


def _price(listing_id: int, store_id: int, eff: float) -> dict[str, Any]:
    return {
        "chain_product_id": listing_id,
        "store_id": store_id,
        "price_date": TODAY,
        "eff_price": eff,
        "regular_price": eff,
        "special_price": None,
        "unit_price": eff,
    }


TOWN = {
    "id": 1,
    "slug": "crno",
    "name": "Crno",
    "municipality": "A",
    "county": "X",
    "lat": 45.1,
    "lon": 15.1,
    "town_has_mapping": True,
}


def _scope(
    town: dict[str, Any], stores: dict[int, dict[str, Any]]
) -> v2mod._TownOfferScope:
    """A scope whose radius nearby set is EMPTY (the empty-page state)."""
    return v2mod._TownOfferScope(town, stores, None, nearby={})


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# (a) adjacent-municipality stores ARE included when the town scope is empty
# ---------------------------------------------------------------------------


def test_empty_scope_includes_adjacent_municipality_store(
    tmp_path, monkeypatch, caplog
):
    """The root-cause fix: an empty town scope no longer gives up when a
    store in a polygon-adjacent municipality sells the EAN."""
    artifact_path = tmp_path / "osm_municipality.json"
    artifact_path.write_text(json.dumps(ARTIFACT))
    monkeypatch.setattr(osm_municipality, "_DEFAULT_ARTIFACT", artifact_path)
    monkeypatch.delenv(osm_municipality.ARTIFACT_ENV_VAR, raising=False)

    db = FakeDb(
        store_rows=[_store_row(202, "bipB:2", 9_500.0)],
        prices=[_price(101, 202, 2.39)],
    )
    monkeypatch.setattr(v2mod, "_v2db", lambda: db)

    scope = _scope(TOWN, {101: {"store_id": 101, "distance_m": 0.0}})
    with caplog.at_level(logging.WARNING, logger=v2mod.__name__):
        rows = _run(
            v2mod._nearby_prices_for_missing(scope, {101: "ean-x"}, [], TODAY, False)
        )

    # The adjacent-municipality store's offer is found ...
    assert [r["chain_product_id"] for r in rows] == [101]
    assert rows[0]["store_id"] == 202
    assert rows[0]["eff_price"] == 2.39
    # ... via the widened-store query keyed on chain:code ...
    widened = [q for q in db.queries if "ANY($1::text[])" in q[0]]
    assert widened, "the municipality widening query must run"
    assert list(widened[0][1][0]) == ["bipB:2"]
    # ... and the store is registered in the scope's nearby cache so
    # downstream consumers (locations / store_rows) resolve it.
    nearby = scope.nearby
    assert nearby is not None
    assert 202 in nearby
    assert nearby[202]["chain_code"] == "bipB"
    # No warning is expected on the happy path.
    assert caplog.records == []


def test_widening_skipped_when_radius_scan_resolved(tmp_path, monkeypatch):
    """Additive by construction: when the 20 km radius scan already resolved
    the EAN, the widening query never runs (no extra latency, no behaviour
    change for resolved towns)."""
    artifact_path = tmp_path / "osm_municipality.json"
    artifact_path.write_text(json.dumps(ARTIFACT))
    monkeypatch.setattr(osm_municipality, "_DEFAULT_ARTIFACT", artifact_path)
    monkeypatch.delenv(osm_municipality.ARTIFACT_ENV_VAR, raising=False)

    radius_store = {
        "store_id": 303,
        "distance_m": 4_000.0,
        "town_name": "Near",
        "chain_code": "spar",
        "store_code": "9",
        "nearby": True,
        "outside_town_scope": True,
    }
    db = FakeDb(prices=[_price(101, 303, 1.5)])
    monkeypatch.setattr(v2mod, "_v2db", lambda: db)

    scope = v2mod._TownOfferScope(TOWN, {}, None, nearby={303: radius_store})
    rows = _run(
        v2mod._nearby_prices_for_missing(scope, {101: "ean-x"}, [], TODAY, False)
    )
    assert [r["store_id"] for r in rows] == [303]
    assert not [q for q in db.queries if "ANY($1::text[])" in q[0]]


# ---------------------------------------------------------------------------
# (b) artifact absent -> behaviour unchanged (no regression)
# ---------------------------------------------------------------------------


def test_absent_artifact_behaves_exactly_as_today(tmp_path, monkeypatch, caplog):
    """Fail-open: with the artifact absent (the pre-deploy state — ``data/``
    is gitignored and the file is generated at deploy time), the lookup
    returns exactly today's empty result and logs a warning naming the
    artifact. No exception, no query beyond today's."""
    absent = tmp_path / "absent" / "osm_municipality.json"
    monkeypatch.setattr(osm_municipality, "_DEFAULT_ARTIFACT", absent)
    monkeypatch.delenv(osm_municipality.ARTIFACT_ENV_VAR, raising=False)

    # The FakeDb WOULD answer a widened query if one were made — the point
    # is that with the artifact absent it must not be made.
    db = FakeDb(
        store_rows=[_store_row(202, "bipB:2", 9_500.0)],
        prices=[_price(101, 202, 2.39)],
    )
    monkeypatch.setattr(v2mod, "_v2db", lambda: db)

    scope = _scope(TOWN, {101: {"store_id": 101, "distance_m": 0.0}})
    with caplog.at_level(logging.WARNING, logger=v2mod.__name__):
        rows = _run(
            v2mod._nearby_prices_for_missing(scope, {101: "ean-x"}, [], TODAY, False)
        )

    assert rows == []
    assert not [q for q in db.queries if "ANY($1::text[])" in q[0]]
    assert scope.nearby == {}
    # One warning, naming the artifact problem.
    assert len(caplog.records) == 1
    assert "OSM municipality artifact unusable" in caplog.records[0].getMessage()


def test_unknown_town_municipality_keeps_ring_behaviour(monkeypatch):
    """A town whose municipality the artifact does not know (e.g. a centroid
    outside every admin_level=7 polygon) widens to nothing — the unchanged
    15/30 km ring behaviour — without even querying for stores."""
    art = json.loads(json.dumps(ARTIFACT))
    monkeypatch.setattr(osm_municipality, "load_artifact", lambda path=None: art)
    db = FakeDb()
    monkeypatch.setattr(v2mod, "_v2db", lambda: db)

    town = dict(TOWN, municipality="Zzz")
    scope = _scope(town, {})
    rows = _run(
        v2mod._nearby_prices_for_missing(scope, {101: "ean-x"}, [], TODAY, False)
    )
    assert rows == []
    assert db.queries == []


# ---------------------------------------------------------------------------
# (c) malformed artifact -> logged, no crash
# ---------------------------------------------------------------------------


def test_malformed_artifact_is_logged_and_does_not_crash(tmp_path, monkeypatch, caplog):
    """A corrupt artifact (truncated write, hand-edit) is logged as a
    warning and degrades to today's behaviour — never a 500."""
    bad = tmp_path / "osm_municipality.json"
    bad.write_text('{"assignment": {"bipB:2": {"municipality": "B"')  # truncated
    monkeypatch.setattr(osm_municipality, "_DEFAULT_ARTIFACT", bad)
    monkeypatch.delenv(osm_municipality.ARTIFACT_ENV_VAR, raising=False)

    db = FakeDb(store_rows=[_store_row(202, "bipB:2", 9_500.0)])
    monkeypatch.setattr(v2mod, "_v2db", lambda: db)

    scope = _scope(TOWN, {})
    with caplog.at_level(logging.WARNING, logger=v2mod.__name__):
        rows = _run(
            v2mod._nearby_prices_for_missing(scope, {101: "ean-x"}, [], TODAY, False)
        )
    assert rows == []
    assert len(caplog.records) == 1
    assert caplog.records[0].levelname == "WARNING"
    assert "OSM municipality artifact unusable" in caplog.records[0].getMessage()


# ---------------------------------------------------------------------------
# unit pins for the new helpers
# ---------------------------------------------------------------------------


def test_municipality_key_strips_registry_prefixes():
    """The registry's administrative prefixes are stripped the same way
    _town_settlements_sql strips them in SQL (Grad/Općina/Town of/
    Municipality of, case-insensitive), then casefolded to the shared
    matching key."""
    assert v2mod._municipality_key("Grad Zagreb") == "zagreb"
    assert v2mod._municipality_key("Općina Črna na Koroškem") == "črna na koroškem"
    assert v2mod._municipality_key("town of Novi Vinodolski") == "novi vinodolski"
    assert v2mod._municipality_key("Municipality of X") == "x"
    assert v2mod._municipality_key("  Zagreb  ") == "zagreb"
    assert v2mod._municipality_key(None) is None
    assert v2mod._municipality_key("") is None
    assert v2mod._municipality_key("   ") is None


def test_adjacent_store_keys_reader():
    """Reader-level contract: the union of the adjacent municipalities'
    store keys, EXCLUDING the town's own municipality (the scope covers it)."""
    art = json.loads(json.dumps(ARTIFACT))
    # A's own store (bipA:1) is excluded; B's store (bipB:2) is included.
    assert osm_municipality.adjacent_store_keys("A", art) == {"bipB:2"}
    assert osm_municipality.adjacent_store_keys("B", art) == {"bipA:1"}
    # Unknown municipality -> empty (fail-open to ring behaviour).
    assert osm_municipality.adjacent_store_keys("Zzz", art) == set()


def test_normalize_municipality_name():
    """The canonical key strips the administrative prefixes from either name
    space, trims and casefolds; empty/absent/non-string -> None."""
    norm = osm_municipality.normalize_municipality_name
    assert norm("Grad Zagreb") == "zagreb"
    assert norm("Općina Velika Gorica") == "velika gorica"
    assert norm("Town of X") == "x"
    assert norm("Municipality of X") == "x"
    assert norm("Zagreb") == "zagreb"  # bare name, casefolded
    assert norm("  Grad Zagreb  ") == "zagreb"
    assert norm("grad zagreb") == "zagreb"  # prefix strip is case-insensitive
    assert norm(None) is None
    assert norm("") is None
    assert norm("   ") is None
    assert norm(42) is None


def test_adjacent_store_keys_matches_prefixed_osm_names():
    """The real-world case: the artifact stores OSM polygon names WITH the
    administrative prefix ("Grad A", "Općina B"), while the town registry's
    municipality column is the bare name ("A"). Normalization must bridge the
    two name spaces so the widening still fires (cjena-crawler#313 part 2:
    measured 6,339/6,789 towns resolve after normalization)."""
    art = {
        "counts": {"stores_total": 2, "assigned": 2},
        "assignment": {
            "bipA:1": {"municipality": "Grad A", "reason": None},
            "bipB:2": {"municipality": "Općina B", "reason": None},
        },
        "adjacency": [["Grad A", "Općina B"]],
    }
    # Bare registry name "A" matches the prefixed OSM name "Grad A" ...
    assert osm_municipality.adjacent_store_keys("A", art) == {"bipB:2"}
    # ... and the prefixed query form matches too (symmetric).
    assert osm_municipality.adjacent_store_keys("Grad A", art) == {"bipB:2"}
    # The town's own municipality ("Grad A") stores are excluded.
    assert "bipA:1" not in osm_municipality.adjacent_store_keys("A", art)
    # Unknown municipality still fails open.
    assert osm_municipality.adjacent_store_keys("Zzz", art) == set()


def test_empty_scope_includes_adjacent_store_with_prefixed_osm_names(
    tmp_path, monkeypatch
):
    """End-to-end wiring with the REAL name spaces: the artifact carries OSM
    prefixed names ("Grad A"/"Općina B"), the town row carries the bare
    registry name ("A"). The widening must still find the adjacent store."""
    art = {
        "counts": {"stores_total": 2, "assigned": 2},
        "assignment": {
            "bipA:1": {"municipality": "Grad A", "reason": None},
            "bipB:2": {"municipality": "Općina B", "reason": None},
        },
        "adjacency": [["Grad A", "Općina B"]],
    }
    artifact_path = tmp_path / "osm_municipality.json"
    artifact_path.write_text(json.dumps(art))
    monkeypatch.setattr(osm_municipality, "_DEFAULT_ARTIFACT", artifact_path)
    monkeypatch.delenv(osm_municipality.ARTIFACT_ENV_VAR, raising=False)

    db = FakeDb(
        store_rows=[_store_row(202, "bipB:2", 9_500.0)],
        prices=[_price(101, 202, 2.39)],
    )
    monkeypatch.setattr(v2mod, "_v2db", lambda: db)

    # Town row carries the BARE registry name, artifact carries prefixed OSM.
    town = dict(TOWN, municipality="A")
    scope = _scope(town, {101: {"store_id": 101, "distance_m": 0.0}})
    rows = _run(
        v2mod._nearby_prices_for_missing(scope, {101: "ean-x"}, [], TODAY, False)
    )
    assert [r["store_id"] for r in rows] == [202]
    widened = [q for q in db.queries if "ANY($1::text[])" in q[0]]
    assert widened and list(widened[0][1][0]) == ["bipB:2"]
