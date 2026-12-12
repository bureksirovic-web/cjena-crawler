"""Search prices and public store identity refer to the same observation."""

import datetime as dt
import os
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from asyncpg import QueryCanceledError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from service.db.ro import ReadOnlyDatabase
from service.routers import v2

DATE = dt.date(2026, 12, 10)
STORES = {
    11: {"store_code": "CHEAP", "chain_code": "speed169", "town_name": "Đakovo"},
    12: {"store_code": "DEAR", "chain_code": "speed169", "town_name": "Đakovo"},
    13: {"store_code": "EMPTY", "chain_code": "speed169", "town_name": "Đakovo"},
    14: {"store_code": "ZAGREB", "chain_code": "speed169", "town_name": "Zagreb"},
    15: {"store_code": "OTHER", "chain_code": "other", "town_name": "Đakovo"},
}
EAN = "169000000001"
SECOND_EAN = "169000000002"


class SearchDB:
    def __init__(self):
        self.rows = [
            (101, 11, DATE, "1.01", True),
            (101, 12, DATE, "2.49", True),
            (101, 12, DATE + dt.timedelta(days=1), "3.01", False),
            (101, 14, DATE, "0.49", True),
            (102, 11, DATE, "1.99", True),
        ]
        self.identity_batches = []
        self.fail_identity_batch = None
        self.price_batches = 0
        self.missing_store_details = set()
        self.missing_detail_towns = set()
        self.locations = {
            sid: {"store_id": sid, "nearby": False, **STORES[sid]}
            for sid in (11, 12, 13, 15)
        }

    async def fetch(self, sql, *args, **kwargs):
        if "SELECT id FROM public.chains" in sql:
            return [{"id": 1 if code == "speed169" else 2} for code in args[0]]
        if "AS score" in sql:
            return [{"product_id": pid, "score": 1.0, "tier": 3} for pid in (1, 2)]
        if "FROM public.products WHERE" in sql:
            return [
                {
                    "id": pid,
                    "ean": ean,
                    "brand": None,
                    "name": name,
                    "quantity": None,
                    "unit": None,
                }
                for pid, ean, name in [
                    (1, EAN, "Mlijeko 1 L"),
                    (2, SECOND_EAN, "Mlijeko 2 L"),
                ]
                if pid in args[0]
            ]
        if "WHERE product_id = ANY" in sql:
            return [
                {
                    "id": 100 + pid,
                    "product_id": pid,
                    "chain_id": 1,
                    "code": str(pid),
                    "name": name,
                    "brand": None,
                    "category": None,
                    "quantity": None,
                    "unit": None,
                }
                for pid, name in [(1, "Mlijeko 1 L"), (2, "Mlijeko 2 L")]
                if pid in args[0] and (args[1] is None or 1 in args[1])
            ]
        if "FROM cjena.current_store_prices" in sql:
            self.price_batches += 1
            listings, date, stores, include_unavailable = args
            validate_store_chain = "s.chain_id = listing.chain_id" in sql
            latest: dict[tuple[int, int], dict[str, Any]] = {}
            for listing, store, day, price, available in self.rows:
                if (
                    listing not in listings
                    or day > date
                    or (stores is not None and store not in stores)
                ):
                    continue
                if validate_store_chain and STORES[store]["chain_code"] != "speed169":
                    continue
                key = (listing, store)
                if key not in latest or latest[key]["price_date"] < day:
                    latest[key] = {
                        "chain_product_id": listing,
                        "store_id": store,
                        "price_date": day,
                        "eff_price": Decimal(price),
                        "unit_price": None,
                        "available": available,
                    }
            return [
                row
                for row in latest.values()
                if include_unavailable or row["available"]
            ]
        if "FROM public.stores s" in sql:
            self.identity_batches.append(tuple(args[0]))
            if len(self.identity_batches) == self.fail_identity_batch:
                raise QueryCanceledError
            return [
                {
                    "store_id": sid,
                    "store_name": f"Branch {sid}",
                    "chain_id": 1 if STORES[sid]["chain_code"] == "speed169" else 2,
                    **(
                        STORES[sid] | {"town_name": None}
                        if sid in self.missing_detail_towns
                        else STORES[sid]
                    ),
                }
                for sid in args[0]
                if sid in STORES and sid not in self.missing_store_details
            ]
        raise AssertionError(sql)


@pytest.fixture
def search(monkeypatch):
    db = SearchDB()

    async def town_scope(town, chains, meta):
        return v2._TownOfferScope({"town_has_mapping": False}, db.locations, chains)

    async def chain_codes():
        return {1: "speed169", 2: "other"}

    async def lemma_lookup(_db):
        return {}

    monkeypatch.setattr(v2, "_v2db", lambda: db)
    monkeypatch.setattr(v2, "_product_store_scope", town_scope)
    monkeypatch.setattr(v2, "_chain_id_to_code", chain_codes)
    monkeypatch.setattr(v2._lemma_lookup, "ensure_loaded", lemma_lookup)
    monkeypatch.setattr(v2._lemma_lookup, "listings_ready", lambda: False)
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    with TestClient(app) as client:
        yield client, db


def _search(client, *, town="djakovo", **params):
    query = {"q": "mlijeko", "date": DATE.isoformat(), **params}
    if town is not None:
        query["town"] = town
    return client.get("/v2/search/", params=query)


def _offers(response):
    assert response.status_code == 200, response.text
    return {p["ean"]: p["chains"][0] for p in response.json()["products"]}


def _quote(row):
    return tuple(
        row.get(key)
        for key in (
            "min_price",
            "store_id",
            "store_key",
            "store_name",
            "store_town_name",
            "price_scope",
        )
    )


def test_exact_store_and_same_town_chain_fallback(search):
    client, db = search
    unfiltered = _offers(_search(client))
    assert list(unfiltered) == [EAN, SECOND_EAN]
    assert (
        unfiltered[EAN]["min_price"],
        unfiltered[EAN]["max_price"],
        unfiltered[EAN]["avg_price"],
        unfiltered[EAN]["n_stores"],
        unfiltered[EAN]["town_name"],
    ) == (1.01, 2.49, 1.75, 2, "Đakovo")
    assert _quote(unfiltered[EAN]) == (1.01, None, None, None, None, None)
    assert db.identity_batches == []

    exact = _offers(_search(client, store_id=12))
    assert _quote(exact[EAN]) == (
        2.49,
        12,
        "speed169:DEAR",
        "Branch 12",
        "Đakovo",
        "store",
    )
    assert (
        exact[EAN]["max_price"],
        exact[EAN]["avg_price"],
        exact[EAN]["n_stores"],
    ) == (2.49, 2.49, 1)

    fallback = _offers(_search(client, store_id=13))
    assert _quote(fallback[EAN]) == (
        1.01,
        11,
        "speed169:CHEAP",
        "Branch 11",
        "Đakovo",
        "chain",
    )
    assert db.identity_batches == [(12,), (11,), (13,), (11,)]


def test_store_selection_without_town_falls_back_nationally_within_chain(search):
    client, db = search
    db.rows.append((101, 15, DATE, "0.12", True))

    exact = _offers(_search(client, town=None, store_id=12))
    assert _quote(exact[EAN]) == (
        2.49,
        12,
        "speed169:DEAR",
        "Branch 12",
        "Đakovo",
        "store",
    )

    fallback = _offers(_search(client, town=None, store_id=13))
    assert _quote(fallback[EAN]) == (
        0.49,
        14,
        "speed169:ZAGREB",
        "Branch 14",
        "Zagreb",
        "chain",
    )


def test_identity_opt_in_keeps_legacy_response_and_geographic_representative(search):
    client, db = search
    db.locations[12].update(town_name="Nearby town", nearby=True, distance_m=2_000)
    defaults = _offers(_search(client))
    with_identity = _offers(_search(client, include_store_identity=True))
    assert list(defaults) == list(with_identity)
    assert defaults[EAN]["offer_scope"] == "nearby"
    assert defaults[EAN]["town_name"] == "Nearby town"
    assert _quote(with_identity[EAN]) == (
        1.01,
        11,
        "speed169:CHEAP",
        "Branch 11",
        "Đakovo",
        "chain",
    )
    for ean, row in defaults.items():
        assert {key: with_identity[ean][key] for key in row} == row
    assert db.identity_batches == [(11,)]


def test_latest_unavailable_and_geographic_rejection(search):
    client, _ = search
    latest = _offers(_search(client, store_id=12, date="2026-12-11"))
    assert _quote(latest[EAN]) == (
        1.01,
        11,
        "speed169:CHEAP",
        "Branch 11",
        "Đakovo",
        "chain",
    )
    included = _offers(
        _search(client, store_id=12, date="2026-12-11", include_unavailable=True)
    )
    assert _quote(included[EAN]) == (
        3.01,
        12,
        "speed169:DEAR",
        "Branch 12",
        "Đakovo",
        "store",
    )
    for store_id, params in [(14, {}), (99, {}), (12, {"chains": "other"})]:
        assert _search(client, store_id=store_id, **params).status_code == 404
    assert _search(client, store_id=0).status_code == 422


def test_fallback_breaks_price_tie_and_excludes_inconsistent_store(search):
    client, db = search
    db.rows.remove((101, 11, DATE, "1.01", True))
    db.rows.remove((101, 12, DATE, "2.49", True))
    db.rows.extend(
        [
            (101, 12, DATE, "1.01", True),
            (101, 11, DATE, "1.01", True),
            (101, 15, DATE, "0.12", True),
        ]
    )
    fallback = _offers(_search(client, store_id=13))
    assert _quote(fallback[EAN]) == (
        1.01,
        11,
        "speed169:CHEAP",
        "Branch 11",
        "Đakovo",
        "chain",
    )
    assert db.identity_batches == [(13,), (11,)]


def test_timed_out_branch_resolution_is_degraded(search):
    client, db = search
    db.fail_identity_batch = 1
    response = _search(client, store_id=12)
    assert response.status_code == 200
    assert response.json()["products"] == []
    assert response.json()["degraded"] is True
    assert db.price_batches == 0


@pytest.mark.parametrize(
    ("params", "expected_batches"),
    [
        ({"store_id": 13}, [(13,), (11,)]),
        ({"include_store_identity": True}, [(11,)]),
    ],
)
def test_timed_out_final_attribution_is_degraded(search, params, expected_batches):
    client, db = search
    db.fail_identity_batch = len(expected_batches)
    response = _search(client, **params)
    assert response.status_code == 200
    assert response.json()["products"] == []
    assert response.json()["degraded"] is True
    assert db.price_batches == 1
    assert db.identity_batches == expected_batches


def test_opt_in_excludes_mismatched_store_before_selecting_price(search):
    client, db = search
    db.rows.append((101, 15, DATE, "0.12", True))
    default = _offers(_search(client))
    assert default[EAN]["min_price"] == 0.12
    assert db.identity_batches == []
    opted_in = _offers(_search(client, include_store_identity=True))
    assert _quote(opted_in[EAN]) == (
        1.01,
        11,
        "speed169:CHEAP",
        "Branch 11",
        "Đakovo",
        "chain",
    )


def test_missing_store_metadata_returns_degraded_empty_response(search):
    client, db = search
    db.missing_store_details.add(11)
    for params in ({"include_store_identity": True}, {"store_id": 13}):
        response = _search(client, **params)
        assert response.status_code == 200
        assert response.json()["products"] == []
        assert response.json()["degraded"] is True


def test_missing_store_metadata_keeps_other_products(search):
    client, db = search
    db.rows.remove((102, 11, DATE, "1.99", True))
    db.rows.append((102, 12, DATE, "1.99", True))
    db.missing_store_details.add(11)
    response = _search(client, include_store_identity=True)
    survivors = _offers(response)
    assert response.json()["degraded"] is True
    assert list(survivors) == [SECOND_EAN]
    assert _quote(survivors[SECOND_EAN]) == (
        1.99,
        12,
        "speed169:DEAR",
        "Branch 12",
        "Đakovo",
        "chain",
    )
    assert db.identity_batches == [(11, 12)]


def test_town_scope_supplies_town_when_store_metadata_has_no_town(search):
    client, db = search
    db.missing_detail_towns.add(11)
    fallback = _offers(_search(client, store_id=13))
    assert _quote(fallback[EAN]) == (
        1.01,
        11,
        "speed169:CHEAP",
        "Branch 11",
        "Đakovo",
        "chain",
    )


def test_search_on_isolated_ci_postgres(monkeypatch):
    if not os.environ.get("CJENA_CI_DSN"):
        pytest.skip("requires the isolated CI PostgreSQL service")

    from tests._db_provision import (
        _pg,
        deprovision,
        provision_scratch,
        reload_cjena_schema,
    )

    provision = provision_scratch(with_schema=True)
    try:
        reload_cjena_schema(provision)
        _pg(
            f"""
            GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO {provision.role};
            INSERT INTO cjena.towns(slug, name)
            VALUES ('djakovo', 'Đakovo'), ('zagreb', 'Zagreb');
            INSERT INTO public.chains(code) VALUES ('speed169'), ('other');
            INSERT INTO public.stores(id, chain_id, code, address)
            SELECT s.id, c.id, s.code, 'Branch ' || s.id::text
            FROM (VALUES (11, 'speed169', 'CHEAP'), (12, 'speed169', 'DEAR'),
                         (13, 'speed169', 'EMPTY'), (14, 'speed169', 'ZAGREB'),
                         (15, 'other', 'OTHER')) s(id, chain_code, code)
            JOIN public.chains c ON c.code = s.chain_code;
            INSERT INTO cjena.store_town
                (store_key, chain_code, store_code, town_slug, method, confidence)
            SELECT c.code || ':' || s.code, c.code, s.code,
                   CASE WHEN s.id = 14 THEN 'zagreb' ELSE 'djakovo' END,
                   'manual', 1
            FROM public.stores s JOIN public.chains c ON c.id = s.chain_id;
            INSERT INTO public.products(ean, name) VALUES ('{EAN}', 'Mlijeko 1 L');
            INSERT INTO public.chain_products(chain_id, product_id, code, name)
            SELECT c.id, p.id, 'milk', p.name
            FROM public.products p CROSS JOIN public.chains c
            WHERE c.code = 'speed169';
            INSERT INTO public.prices
                (chain_product_id, store_id, price_date, regular_price, available)
            SELECT cp.id, r.store_id, r.price_date, r.price, r.available
            FROM public.chain_products cp CROSS JOIN (VALUES
                (11, DATE '2026-12-10', 1.01, TRUE),
                (12, DATE '2026-12-10', 2.49, TRUE),
                (12, DATE '2026-12-11', 3.01, FALSE),
                (14, DATE '2026-12-10', 0.49, TRUE),
                (15, DATE '2026-12-10', 0.12, TRUE)
            ) r(store_id, price_date, price, available);
            """,
            database=provision.database,
        )
        db = ReadOnlyDatabase(provision.dsn, min_size=1, max_size=1)
        monkeypatch.setattr(v2, "_v2db", lambda: db)

        @asynccontextmanager
        async def lifespan(_app):
            await db.connect()
            try:
                yield
            finally:
                await db.close()

        app = FastAPI(lifespan=lifespan)
        app.include_router(v2.router, prefix="/v2")
        with TestClient(app) as client:
            default = _offers(_search(client))
            assert _quote(default[EAN]) == (0.12, None, None, None, None, None)
            opted_in = _offers(_search(client, include_store_identity=True))
            assert _quote(opted_in[EAN]) == (
                1.01,
                11,
                "speed169:CHEAP",
                "Branch 11",
                "Đakovo",
                "chain",
            )
            exact = _offers(_search(client, store_id=12))
            assert _quote(exact[EAN]) == (
                2.49,
                12,
                "speed169:DEAR",
                "Branch 12",
                "Đakovo",
                "store",
            )
            for params in ({"store_id": 13}, {"store_id": 12, "date": "2026-12-11"}):
                fallback = _offers(_search(client, **params))
                assert _quote(fallback[EAN]) == (
                    1.01,
                    11,
                    "speed169:CHEAP",
                    "Branch 11",
                    "Đakovo",
                    "chain",
                )
            assert _search(client, store_id=14).status_code == 404

            search_store_details = v2._search_store_details

            async def missing_source_town(store_ids):
                details = await search_store_details(store_ids)
                if 11 in details:
                    details[11]["town_name"] = None
                return details

            monkeypatch.setattr(v2, "_search_store_details", missing_source_town)
            scoped = _offers(_search(client, store_id=13))
            assert _quote(scoped[EAN]) == (
                1.01,
                11,
                "speed169:CHEAP",
                "Branch 11",
                "Đakovo",
                "chain",
            )

            async def missing_source_details(_store_ids):
                return {}

            monkeypatch.setattr(v2, "_search_store_details", missing_source_details)
            missing = _search(client, include_store_identity=True)
            assert missing.status_code == 200
            assert missing.json()["products"] == []
            assert missing.json()["degraded"] is True
    finally:
        deprovision(provision)
