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

Plus contract pins: the widening runs for ALL requested listings and its
hits are merged with the radius hits under the endpoint's price-selection
rule (cheapest wins — a resolved product is re-compared against
adjacent-municipality prices, so a better nearby price is never missed; Luna
FIX round 6), widened stores already in the radius cache are dropped so no
store is scanned twice (Luna FIX round 6), an unknown town municipality keeps
the ring behaviour, and the municipality-key prefix strip matches the SQL-side
rule. The Luna FIX (PR #371) chain-filter tests pin that the widening query
applies the chain filter IN SQL before ORDER BY/ceiling, with the Python
filter kept as a guard. A second Luna FIX (PR #371) pins that the widened
rows are filtered by scope.stores and scope.chain_codes BEFORE they are
registered in the nearby cache or handed to the price scan.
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
      when the query text carries the Luna FIX (PR #371) chain-filter
      clause AND a non-NULL chain parameter is passed, the chain filter is
      simulated the way the database applies it — other-chain rows are
      never returned (set ``ignore_sql_chain_filter`` to simulate a DB
      that ignores the parameter, i.e. the pre-fix behaviour);
    * the batched price scan (``chain_products listing``) is answered from
      ``prices`` filtered by the requested listing ids and store ids.
    Records every (sql, args) pair and the widened query's returned-row
    count for assertions.
    """

    def __init__(
        self,
        *,
        store_rows: list[dict[str, Any]] | None = None,
        prices: list[dict[str, Any]] | None = None,
        ignore_sql_chain_filter: bool = False,
    ) -> None:
        self.store_rows = store_rows or []
        self.prices = prices or []
        self.ignore_sql_chain_filter = ignore_sql_chain_filter
        self.queries: list[tuple[str, tuple[Any, ...]]] = []
        self.widened_row_counts: list[int] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.queries.append((sql, args))
        if "ANY($1::text[])" in sql and "FROM public.stores" in sql:
            keys = set(args[0])
            rows = [dict(r) for r in self.store_rows if r["key"] in keys]
            if (
                not self.ignore_sql_chain_filter
                and SQL_CHAIN_FILTER in sql
                and len(args) >= 4
                and args[3] is not None
            ):
                chains = set(args[3])
                rows = [r for r in rows if r["chain_code"] in chains]
            self.widened_row_counts.append(len(rows))
            return rows
        if "chain_products listing" in sql:
            listing_ids = set(args[0])
            store_ids = set(args[2])
            return [
                dict(r)
                for r in self.prices
                if r["chain_product_id"] in listing_ids and r["store_id"] in store_ids
            ]
        return []


# The chain-filter clause the Luna FIX (PR #371) added to the widening
# query — the same optional-filter form _radius_widen_stores (#607) uses.
SQL_CHAIN_FILTER = "$4::text[] IS NULL OR c.code = ANY($4::text[])"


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


def test_widening_runs_but_keeps_radius_result_when_no_better_offer(
    tmp_path, monkeypatch
):
    """Contract update (Luna FIX, PR #371 round 5): the widening query now
    runs even when the radius scan resolved everything — a resolved product
    must still be compared against adjacent-municipality prices — but with
    no adjacent-municipality store the radius result is kept unchanged."""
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
    # The radius result is kept ...
    assert [r["store_id"] for r in rows] == [303]
    assert rows[0]["eff_price"] == 1.5
    # ... and the widening query DID run (to compare better prices) ...
    widened = [q for q in db.queries if "ANY($1::text[])" in q[0]]
    assert widened, "the widening query must run to compare better prices"
    # ... but found no adjacent-municipality store, so nothing was merged.
    assert db.widened_row_counts == [0]


def test_partial_radius_resolution_widens_unresolved_and_merges(tmp_path, monkeypatch):
    """Luna FIX (PR #371, partial widening): the radius scan resolves SOME of
    the requested products but leaves others unpriced. The widening runs for
    ALL requested listings (it is not skipped just because the radius scan
    found something — round 5: a resolved product must still be compared
    against adjacent-municipality prices), and its hits are MERGED with the
    radius hits under the endpoint's price-selection rule (cheapest wins):
    the radius result is kept when nothing cheaper exists, the unresolved
    product is filled by the adjacent-municipality store.
    """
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
    # The radius store sells listing 101 ONLY; listing 102 is unpriced there.
    # The adjacent-municipality store (bipB:2) sells listing 102.
    db = FakeDb(
        store_rows=[_store_row(202, "bipB:2", 9_500.0)],
        prices=[_price(101, 303, 1.5), _price(102, 202, 2.39)],
    )
    monkeypatch.setattr(v2mod, "_v2db", lambda: db)

    scope = v2mod._TownOfferScope(TOWN, {}, None, nearby={303: radius_store})
    rows = _run(
        v2mod._nearby_prices_for_missing(
            scope, {101: "ean-a", 102: "ean-b"}, [], TODAY, False
        )
    )

    # BOTH products are priced in the merged result ...
    assert {r["chain_product_id"] for r in rows} == {101, 102}
    # ... the radius hit is KEPT (listing 101 at radius store 303) ...
    assert any(r["chain_product_id"] == 101 and r["store_id"] == 303 for r in rows)
    # ... and the unresolved product is filled by the adjacent-municipality
    # store (listing 102 at widened store 202).
    assert any(r["chain_product_id"] == 102 and r["store_id"] == 202 for r in rows)
    # The widening query ran even though the radius scan resolved a product
    # (the pre-round-5 code skipped it whenever `nearest` was non-empty).
    widened = [q for q in db.queries if "ANY($1::text[])" in q[0]]
    assert widened, "the widening must run for the still-unresolved product"
    # The in-SQL chain filter is retained on the widened query.
    assert SQL_CHAIN_FILTER in widened[0][0]
    # The widened PRICE scan covers ALL missing listings (101 AND 102): the
    # radius-resolved 101 is re-compared against the widened store so a
    # better nearby price cannot be missed (round 5). Store 202 only sells
    # 102, so the merge keeps the radius hit for 101.
    widened_price_scans = [
        q for q in db.queries if "chain_products listing" in q[0] and 202 in q[1][2]
    ]
    assert widened_price_scans, "the widened price scan must run"
    assert list(widened_price_scans[0][1][0]) == [101, 102]


def test_cheaper_adjacent_price_beats_existing_radius_offer(tmp_path, monkeypatch):
    """Luna FIX (PR #371, round 5): a product that ALREADY carries a radius
    offer must still be compared against adjacent-municipality prices.
    The radius store (far, 18 km) sells the EAN at 2.50; the
    adjacent-municipality store (closer, 5 km) sells it at 1.99. Pre-round-5
    the widening never ran once the radius scan resolved something, so the
    radius result won unconditionally; post-fix the merged candidates are
    ranked under the endpoint's price-selection rule (cheapest wins) and the
    better nearby price is selected.
    """
    artifact_path = tmp_path / "osm_municipality.json"
    artifact_path.write_text(json.dumps(ARTIFACT))
    monkeypatch.setattr(osm_municipality, "_DEFAULT_ARTIFACT", artifact_path)
    monkeypatch.delenv(osm_municipality.ARTIFACT_ENV_VAR, raising=False)

    radius_store = {
        "store_id": 303,
        "distance_m": 18_000.0,
        "town_name": "Far",
        "chain_code": "spar",
        "store_code": "9",
        "nearby": True,
        "outside_town_scope": True,
    }
    # The adjacent-municipality store is CLOSER and CHEAPER for the same
    # listing the radius scan already resolved.
    db = FakeDb(
        store_rows=[_store_row(202, "bipB:2", 5_000.0)],
        prices=[_price(101, 303, 2.5), _price(101, 202, 1.99)],
    )
    monkeypatch.setattr(v2mod, "_v2db", lambda: db)

    scope = v2mod._TownOfferScope(TOWN, {}, None, nearby={303: radius_store})
    rows = _run(
        v2mod._nearby_prices_for_missing(scope, {101: "ean-x"}, [], TODAY, False)
    )

    # The better nearby price is selected under the endpoint's price-selection
    # rule (cheapest wins), NOT the radius offer unconditionally.
    assert [(r["store_id"], r["eff_price"]) for r in rows] == [(202, 1.99)]
    # The widened candidate was registered for downstream consumers
    # (the radius store stays registered too).
    nearby = scope.nearby
    assert nearby is not None
    assert set(nearby) == {303, 202}


def test_farther_cheaper_adjacent_offer_beats_nearer_pricier_radius_offer(
    tmp_path, monkeypatch
):
    """Luna FIX (PR #371, round 6, finding 1): the radius + widened merge must
    rank by the endpoint's price-selection rule (CHEAPER price wins), not by
    distance. The radius store is NEARER but MORE expensive (3 km @ 2.50);
    the adjacent-municipality store is FARTHER but CHEAPER (9.5 km @ 1.99).
    Pre-fix the distance-first merge kept the nearer, pricier radius offer;
    post-fix the cheaper (farther) adjacent offer is selected.
    """
    artifact_path = tmp_path / "osm_municipality.json"
    artifact_path.write_text(json.dumps(ARTIFACT))
    monkeypatch.setattr(osm_municipality, "_DEFAULT_ARTIFACT", artifact_path)
    monkeypatch.delenv(osm_municipality.ARTIFACT_ENV_VAR, raising=False)

    radius_store = {
        "store_id": 303,
        "distance_m": 3_000.0,  # NEARER ...
        "town_name": "Near",
        "chain_code": "spar",
        "store_code": "9",
        "nearby": True,
        "outside_town_scope": True,
    }
    # ... but the adjacent store is FARTHER and CHEAPER for the same listing.
    db = FakeDb(
        store_rows=[_store_row(202, "bipB:2", 9_500.0)],
        prices=[_price(101, 303, 2.5), _price(101, 202, 1.99)],
    )
    monkeypatch.setattr(v2mod, "_v2db", lambda: db)

    scope = v2mod._TownOfferScope(TOWN, {}, None, nearby={303: radius_store})
    rows = _run(
        v2mod._nearby_prices_for_missing(scope, {101: "ean-x"}, [], TODAY, False)
    )

    # The CHEAPER price wins even though its store is farther: cheapest-first
    # merge selects the adjacent store, not the nearer radius offer.
    assert [(r["store_id"], r["eff_price"]) for r in rows] == [(202, 1.99)]


def test_widened_store_already_in_radius_cache_is_not_double_scanned(
    tmp_path, monkeypatch
):
    """Luna FIX (PR #371, round 6, finding 2): a widened store whose store_id
    is ALREADY in the radius cache must be dropped before registration and
    scanning — otherwise it is scanned twice (radius batch + widened batch),
    duplicating/distorting the candidate set. The store here is both a
    radius-nearby store (303) and the adjacent-municipality store the artifact
    resolves to (store_id 303); it must be price-scanned exactly once.
    """
    artifact_path = tmp_path / "osm_municipality.json"
    artifact_path.write_text(json.dumps(ARTIFACT))
    monkeypatch.setattr(osm_municipality, "_DEFAULT_ARTIFACT", artifact_path)
    monkeypatch.delenv(osm_municipality.ARTIFACT_ENV_VAR, raising=False)

    radius_store = {
        "store_id": 303,
        "distance_m": 4_000.0,
        "town_name": "Near",
        "chain_code": "bip",
        "store_code": "9",
        "nearby": True,
        "outside_town_scope": True,
    }
    # The artifact's adjacent-municipality store resolves to the SAME store_id
    # (303) that is already in the radius cache.
    db = FakeDb(
        store_rows=[_store_row(303, "bipB:2", 9_500.0)],
        prices=[_price(101, 303, 1.5)],
    )
    monkeypatch.setattr(v2mod, "_v2db", lambda: db)

    scope = v2mod._TownOfferScope(TOWN, {}, None, nearby={303: radius_store})
    rows = _run(
        v2mod._nearby_prices_for_missing(scope, {101: "ean-x"}, [], TODAY, False)
    )

    # The store is still priced (via the radius scan) — dedup did not drop it.
    assert [(r["store_id"], r["eff_price"]) for r in rows] == [(303, 1.5)]
    # The widened candidate query ran and found the store ...
    assert db.widened_row_counts == [1]
    # ... but store 303 appears in EXACTLY ONE price-scan batch (the radius
    # scan), not two: the widened set dropped it because it is already in the
    # radius cache.
    scans_of_303 = [
        q for q in db.queries if "chain_products listing" in q[0] and 303 in q[1][2]
    ]
    assert len(scans_of_303) == 1, (
        f"store 303 must be price-scanned once, got {len(scans_of_303)}"
    )


def test_widened_rows_are_filtered_before_registration_and_scan(tmp_path, monkeypatch):
    """Luna FIX (PR #371, second verdict): the widened rows must be filtered
    by scope.stores AND scope.chain_codes BEFORE they are registered in the
    nearby cache or handed to _scan_missing_price_batches.

    Simulates the finding's leak: the widened candidate list carries an
    OTHER-chain row (cheapest — it would win the price rank) and a
    TOWN-SCOPE row. Neither may be registered in scope.nearby, and neither
    may supply a price; only the requested chain's eligible store does.
    """

    # The candidate function leaks: other-chain store 404 (closest and
    # cheapest), town-scope store 101, and the eligible bipB store 202.
    async def leaky_widened(scope):
        return [
            _store_row(404, "spar:4", 100.0),  # other chain, closest
            _store_row(101, "bipA:1", 200.0),  # town's own scope store
            _store_row(202, "bipB:2", 300.0),  # eligible requested chain
        ]

    monkeypatch.setattr(v2mod, "_municipality_widened_candidates", leaky_widened)
    db = FakeDb(
        prices=[
            _price(102, 404, 0.99),  # other-chain price, would win the rank
            _price(102, 101, 0.50),  # town-scope store price, cheapest
            _price(102, 202, 2.39),  # eligible chain price — the only one
        ]
    )
    monkeypatch.setattr(v2mod, "_v2db", lambda: db)

    scope = v2mod._TownOfferScope(
        TOWN, {101: {"store_id": 101, "distance_m": 0.0}}, ["bipB"], nearby={}
    )
    rows = _run(
        v2mod._nearby_prices_for_missing(
            scope, {101: "ean-a", 102: "ean-b"}, [], TODAY, False
        )
    )

    # The other-chain / town-scope rows never supply a price: the only
    # widened hit is the eligible requested-chain store.
    assert [(r["chain_product_id"], r["store_id"]) for r in rows] == [(102, 202)]
    assert rows[0]["eff_price"] == 2.39
    # ... and they were never registered in the nearby cache either.
    nearby = scope.nearby
    assert nearby is not None
    assert set(nearby) == {202}
    assert nearby[202]["chain_code"] == "bipB"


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


def test_malformed_assignment_row_does_not_500_the_nearby_lookup(tmp_path, monkeypatch):
    """Luna FIX (PR #371, round 4): a VALID JSON artifact with a malformed
    assignment row (``null`` instead of a dict) must not raise AttributeError
    in the live lookup — the nearby request degrades gracefully (the valid
    rows keep working, the malformed row is skipped) instead of 500ing."""
    art = {
        "counts": {"stores_total": 2, "assigned": 1},
        "assignment": {
            "bipB:2": {"municipality": "B", "reason": None},  # valid
            "bipA:1": None,  # the finding's case: a null assignment row
        },
        "adjacency": [["A", "B"]],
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

    scope = _scope(TOWN, {101: {"store_id": 101, "distance_m": 0.0}})
    # No AttributeError, no 500: the valid adjacent store still resolves ...
    rows = _run(
        v2mod._nearby_prices_for_missing(scope, {101: "ean-x"}, [], TODAY, False)
    )
    assert [r["chain_product_id"] for r in rows] == [101]
    assert rows[0]["store_id"] == 202
    # ... and the malformed row did not leak into the widened candidates.
    assert db.widened_row_counts == [1]


def test_non_object_root_does_not_500_the_nearby_lookup(tmp_path, monkeypatch):
    """Luna FIX (PR #371, round 7): a VALID JSON artifact whose root is not an
    object (``[]`` or ``null``) must not raise AttributeError when a reader
    calls ``.get`` on it — the nearby route does not catch it, so it would
    500. The root is validated: a non-object root degrades to an empty
    artifact, the widened path is skipped, and the radius result is returned
    — no 500."""
    for bad_root in ("[]", "null"):
        osm_municipality._load_cached.cache_clear()
        artifact_path = tmp_path / "osm_municipality.json"
        artifact_path.write_text(bad_root)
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
        # No AttributeError, no 500: the radius result is returned unchanged.
        rows = _run(
            v2mod._nearby_prices_for_missing(scope, {101: "ean-x"}, [], TODAY, False)
        )
        assert [(r["store_id"], r["eff_price"]) for r in rows] == [(303, 1.5)]
        # The empty root short-circuits the widened path: no adjacent stores,
        # so the widened-store query never runs and 303 is not re-scanned.
        assert db.widened_row_counts == []
        scans_of_303 = [
            q for q in db.queries if "chain_products listing" in q[0] and 303 in q[1][2]
        ]
        assert len(scans_of_303) == 1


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


# ---------------------------------------------------------------------------
# Luna FIX (PR #371): the chain filter is applied IN SQL, before
# ORDER BY/NEARBY_STORE_CEILING — not only in Python after the LIMIT
# ---------------------------------------------------------------------------


def test_widening_chain_filter_applied_in_sql_before_ceiling(tmp_path, monkeypatch):
    """The finding's scenario: the adjacent municipality holds MORE stores
    of OTHER chains than NEARBY_STORE_CEILING, all CLOSER than the only
    requested-chain store. If the chain filter ran only in Python after the
    ceiling, the other-chain stores would fill the ceiling and push the
    eligible store out — missing the requested chain's price.

    Pinned: the widening SQL text carries the chain-filter clause, the
    parameter carries the requested chain codes, the DB-side filter (as the
    real database applies it) returns ONLY requested-chain rows, and the
    eligible store's price survives end-to-end.
    """
    n_other = v2mod.NEARBY_STORE_CEILING + 50  # more than the ceiling
    assignment: dict[str, Any] = {"bipB:2": {"municipality": "B", "reason": None}}
    for i in range(n_other):
        assignment[f"spar:{i}"] = {"municipality": "B", "reason": None}
    art = {
        "counts": {"stores_total": n_other + 1, "assigned": n_other + 1},
        "assignment": assignment,
        "adjacency": [["A", "B"]],
    }
    artifact_path = tmp_path / "osm_municipality.json"
    artifact_path.write_text(json.dumps(art))
    monkeypatch.setattr(osm_municipality, "_DEFAULT_ARTIFACT", artifact_path)
    monkeypatch.delenv(osm_municipality.ARTIFACT_ENV_VAR, raising=False)

    # The other-chain stores are all CLOSER than the eligible one, so any
    # pre-filter cap would push "bipB:2" (the farthest row) out.
    store_rows = [
        _store_row(1_000 + i, f"spar:{i}", 1_000.0 + i) for i in range(n_other)
    ]
    store_rows.append(_store_row(202, "bipB:2", 9_500.0))
    db = FakeDb(store_rows=store_rows, prices=[_price(101, 202, 2.39)])
    monkeypatch.setattr(v2mod, "_v2db", lambda: db)

    scope = v2mod._TownOfferScope(
        TOWN, {101: {"store_id": 101, "distance_m": 0.0}}, ["bipB"], nearby={}
    )
    rows = _run(
        v2mod._nearby_prices_for_missing(scope, {101: "ean-x"}, [], TODAY, False)
    )

    # The widening query ran WITH the chain filter in its SQL text ...
    widened = [q for q in db.queries if "ANY($1::text[])" in q[0]]
    assert widened, "the municipality widening query must run"
    assert SQL_CHAIN_FILTER in widened[0][0], (
        "the chain filter must be applied IN SQL, before ORDER BY/ceiling"
    )
    # ... and the query parameter carries the requested chain codes.
    assert list(widened[0][1][3]) == ["bipB"]
    # The DB-side filter returned ONLY the requested chain's rows: the
    # other-chain stores never entered the candidate set, so they could
    # not fill NEARBY_STORE_CEILING and push the eligible store out.
    assert db.widened_row_counts == [1]
    # The eligible chain store's price survives end-to-end.
    assert [r["chain_product_id"] for r in rows] == [101]
    assert rows[0]["store_id"] == 202
    assert rows[0]["eff_price"] == 2.39


def test_widening_python_chain_filter_remains_a_guard(tmp_path, monkeypatch):
    """Belt-and-braces: the Python chain filter stays in place. Even when
    the DB ignores the SQL chain parameter and returns other-chain rows
    (the pre-fix behaviour), the widened candidate list must remain
    chain-correct — the other-chain rows are dropped by the Python guard
    and the eligible chain store's price is still found."""
    assignment: dict[str, Any] = {"bipB:2": {"municipality": "B", "reason": None}}
    for i in range(3):
        assignment[f"spar:{i}"] = {"municipality": "B", "reason": None}
    art = {
        "counts": {"stores_total": 4, "assigned": 4},
        "assignment": assignment,
        "adjacency": [["A", "B"]],
    }
    artifact_path = tmp_path / "osm_municipality.json"
    artifact_path.write_text(json.dumps(art))
    monkeypatch.setattr(osm_municipality, "_DEFAULT_ARTIFACT", artifact_path)
    monkeypatch.delenv(osm_municipality.ARTIFACT_ENV_VAR, raising=False)

    db = FakeDb(
        store_rows=[
            _store_row(401, "spar:0", 500.0),
            _store_row(402, "spar:1", 600.0),
            _store_row(403, "spar:2", 700.0),
            _store_row(202, "bipB:2", 9_500.0),
        ],
        prices=[_price(101, 202, 2.39)],
        ignore_sql_chain_filter=True,
    )
    monkeypatch.setattr(v2mod, "_v2db", lambda: db)

    scope = v2mod._TownOfferScope(
        TOWN, {101: {"store_id": 101, "distance_m": 0.0}}, ["bipB"], nearby={}
    )
    rows = _run(
        v2mod._nearby_prices_for_missing(scope, {101: "ean-x"}, [], TODAY, False)
    )

    # The DB returned every keyed row (it ignored the chain parameter) ...
    assert db.widened_row_counts == [4]
    # ... but the Python guard kept only the requested chain: the widened
    # candidates registered in the scope's nearby cache are chain-correct.
    nearby = scope.nearby
    assert nearby is not None
    assert set(nearby) == {202}
    assert nearby[202]["chain_code"] == "bipB"
    # The eligible store's price is still found.
    assert [r["store_id"] for r in rows] == [202]
    assert rows[0]["eff_price"] == 2.39
