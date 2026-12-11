"""tests/test_basket_price_index_36.py — cjena-crawler#36 (S1).

Bug: when several retailer codes (chain_products of different products) map
to the same global product EAN, the basket endpoints built a
(store_id, ean) -> price-row dict by plain assignment: the LAST row overwrote
earlier ones without comparing prices. The basket price then depended on the
internal code ordering of the price rows, so search could advertise one
price while the basket charged another.

Fix under test: ``service.routers.v2._cheapest_price_rows`` — the cheapest
effective price wins, NULL eff_price rows are omitted, ties break on the
lowest chain_product_id. The rule must be order-independent.

DB-free: no cjena_api_test database, no network. The endpoint-level test
monkeypatches ``v2._v2db`` with a scripted fake; the helper-level tests call
the pure selection function directly.
"""

import asyncio
import datetime as dt
from decimal import Decimal

import pytest


def _load_v2():
    """Import service.routers.v2 lazily, guard against limiter pinning.

    v2 builds its rate limiter from settings AT IMPORT TIME (v2.py `_limiter`).
    conftest's session `client` fixture raises settings.v2_rate_limit_per_min
    to 100_000, but only when it first runs; a module-level import here would
    run at COLLECTION time (before the fixture) and pin the limiter at the
    production default of 120/min, making later DB tests trip 429s. Other
    test modules import v2 inside test functions for the same reason; this
    one additionally raises the setting first so the guard holds even when
    this file runs before any client-fixture test. The value mirrors
    conftest's exactly, so the later fixture patch is a no-op.
    """
    from service.config import settings

    if settings.v2_rate_limit_per_min < 100_000:
        settings.v2_rate_limit_per_min = 100_000
    import service.routers.v2 as v2

    return v2


def _row(chain_product_id: int, store_id: int, eff, **over):
    row = {
        "chain_product_id": chain_product_id,
        "store_id": store_id,
        "price_date": dt.date(2026, 12, 7),
        "eff_price": eff,
        "regular_price": eff,
        "special_price": None,
        "unit_price": None,
        "anchor_price": None,
        "anchor_price_date": None,
        "special_sale_type": None,
        "best_price_30": None,
    }
    row.update(over)
    return row


EAN = "1112223334445"
EAN_BY_CP = {101: EAN, 202: EAN}  # two retailer codes -> one global product


class TestCheapestRowWins:
    def test_cheapest_wins_regardless_of_row_order(self):
        v2 = _load_v2()
        cheap = _row(202, 7, Decimal("3.50"))
        dear = _row(101, 7, Decimal("4.00"))
        # Both insertion orders must select the SAME (cheapest) row.
        for rows in ([dear, cheap], [cheap, dear]):
            idx = v2._cheapest_price_rows(rows, EAN_BY_CP)
            assert idx[(7, EAN)] is cheap or idx[(7, EAN)]["chain_product_id"] == 202
            assert idx[(7, EAN)]["eff_price"] == Decimal("3.50")

    def test_tie_break_is_lowest_chain_product_id_not_last_seen(self):
        v2 = _load_v2()
        a = _row(101, 7, Decimal("3.50"))
        b = _row(202, 7, Decimal("3.50"))
        for rows in ([a, b], [b, a]):
            idx = v2._cheapest_price_rows(rows, EAN_BY_CP)
            assert idx[(7, EAN)]["chain_product_id"] == 101

    def test_null_eff_price_row_loses_to_any_priced_row(self):
        v2 = _load_v2()
        nullrow = _row(101, 7, None)
        priced = _row(202, 7, Decimal("9.99"))
        for rows in ([nullrow, priced], [priced, nullrow]):
            idx = v2._cheapest_price_rows(rows, EAN_BY_CP)
            assert idx[(7, EAN)]["chain_product_id"] == 202

    def test_null_eff_price_row_omitted_when_it_is_the_only_row(self):
        v2 = _load_v2()
        idx = v2._cheapest_price_rows([_row(101, 7, None)], EAN_BY_CP)
        assert idx == {}

    def test_rows_of_different_stores_or_eans_do_not_collide(self):
        v2 = _load_v2()
        rows = [
            _row(101, 7, Decimal("3.50")),
            _row(101, 8, Decimal("4.00")),
            _row(202, 7, Decimal("5.00")),
        ]
        idx = v2._cheapest_price_rows(rows, {101: EAN, 202: "5556667778889"})
        assert idx[(7, EAN)]["eff_price"] == Decimal("3.50")
        assert idx[(8, EAN)]["eff_price"] == Decimal("4.00")
        assert idx[(7, "5556667778889")]["eff_price"] == Decimal("5.00")


class _FakeDB:
    """Scripted stand-in for the v2 pool: SQL substring -> rows."""

    def __init__(self, script):
        self.script = script

    async def fetch(self, sql, *args):
        for marker, rows in self.script:
            if marker in sql:
                return rows
        raise AssertionError(f"unexpected SQL: {sql[:120]!r}")

    async def fetchrow(self, sql, *args):
        for marker, rows in self.script:
            if marker in sql:
                return rows[0] if rows else None
        raise AssertionError(f"unexpected SQL: {sql[:120]!r}")


def _scripted_basket_db(price_rows):
    """Fake DB answering exactly the queries GET /v2/basket/ makes, in order:
    town (fetchrow), store_town join, products, chain_products, latest prices.
    """
    return _FakeDB(
        [
            (
                "cjena.store_town st",
                [
                    {
                        "store_id": 7,
                        "chain_code": "stu",
                        "store_code": "stu-1",
                        "address": "Ilica 1",
                    }
                ],
            ),
            ("cjena.towns", [{"id": 1, "slug": "zagreb", "name": "Zagreb"}]),
            ("FROM public.products", [{"id": 501, "ean": EAN}]),
            (
                "FROM public.chain_products",
                [
                    {"id": 101, "chain_id": 1, "product_id": 501},
                    {"id": 202, "chain_id": 1, "product_id": 501},
                ],
            ),
            # cjena-crawler#285: the basket's chain-minimum parity fetch
            # resolves listing chain_ids to chain codes via this query.
            ("SELECT id, code FROM public.chains", [{"id": 1, "code": "stu"}]),
            ("FROM public.prices", price_rows),
        ]
    )


class TestBasketEndpointShapeUnchanged:
    def test_shape_and_cheapest_price_selected_end_to_end(self, monkeypatch):
        # Two retailer codes (chain_products 101/202) map to the SAME EAN at
        # the SAME store with DIFFERENT prices. The old last-wins code could
        v2 = _load_v2()
        # charge 4.00 depending on row order; the fix must always charge 3.50.
        dear = _row(101, 7, Decimal("4.00"), regular_price=Decimal("4.00"))
        cheap = _row(
            202,
            7,
            Decimal("3.50"),
            regular_price=Decimal("4.50"),
            special_price=Decimal("3.50"),
            unit_price=Decimal("0.35"),
        )
        for price_rows in ([dear, cheap], [cheap, dear]):
            monkeypatch.setattr(
                v2, "_v2db", lambda db=_scripted_basket_db(price_rows): db
            )
            out = asyncio.run(
                v2.basket(
                    town="zagreb", eans=EAN, chains=None, include_unavailable=False
                )
            )
            # Top-level response shape. cjena-hr#607 adds the additive
            # store-source keys (store_source/radius_km/radius_widened) to
            # every GET /v2/basket/ response; the mapped-town values below
            # are the unchanged semantics (no fallback fired).
            assert set(out) == {
                "town",
                "town_name",
                "as_of",
                "items_requested",
                "unknown_eans",
                "stores",
                "ranking",
                "cheapest",
                "store_source",
                "radius_km",
                "radius_widened",
                "rule",
            }
            assert out["store_source"] == "store_town"
            assert out["radius_km"] is None
            assert out["radius_widened"] is False
            assert out["town"] == "zagreb"
            assert out["items_requested"] == 1
            assert out["unknown_eans"] == []
            assert len(out["stores"]) == 1
            store = out["stores"][0]
            assert set(store) == {
                "chain",
                "chain_name",
                "store_code",
                "address",
                "complete",
                "missing_count",
                "missing_eans",
                "total",
                "items",
                # Additive key sanctioned by issue cjena-hr#562: the real
                # public.stores.type, joined in the store_rows SELECT.
                "store_type",
                "offer_scope",
                "distance_km",
                "town_name",
            }
            assert store["complete"] is True
            assert store["total"] == 3.5  # cheapest row wins, both orders
            item = store["items"][0]
            assert set(item) == {
                "ean",
                "price",
                "unit_price",
                "regular_price",
                "special_price",
                "price_date",
                # Additive keys sanctioned by cjena-crawler#285 (RC3-T3a):
                # the canonical pack fields, computed from the listing's
                # name/quantity/unit. This fixture's listings carry no pack
                # inputs, so they honestly project as null (no invented
                # value) — the search path does the same for untrusted packs.
                "unit_price_min",
                "unit",
                "base_quantity",
                "canonical_pack",
                "offer_scope",
                "distance_km",
                "town_name",
            }
            assert item["unit_price_min"] is None
            assert item["unit"] is None
            assert item["base_quantity"] is None
            assert item["canonical_pack"] is None
            assert item["price"] == 3.5
            assert item["special_price"] == 3.5
            assert item["price_date"] == "2026-12-07"
            assert out["ranking"] == [
                {
                    "chain": "stu",
                    "chain_name": store["chain_name"],
                    "store_code": "stu-1",
                    # Issue cjena-hr#800 (additive): ranking rows carry
                    # store_type. The fake store row predates the column and
                    # honestly yields null ("unknown type", #562 contract).
                    "store_type": None,
                    "total": 3.5,
                    "offer_scope": "town",
                    "distance_km": None,
                    "town_name": None,
                }
            ]
            assert out["cheapest"] == out["ranking"][0]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_get_basket_treats_null_price_as_missing(monkeypatch):
    from fastapi.testclient import TestClient

    v2 = _load_v2()
    from service.main import app

    pool = _scripted_basket_db([_row(101, 7, None)])
    monkeypatch.setattr(v2, "_v2db", lambda: pool)
    response = TestClient(app, raise_server_exceptions=False).get(
        "/v2/basket/", params={"town": "zagreb", "eans": EAN}
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["ranking"] == []
    store = result["stores"][0]
    assert store["complete"] is False
    assert store["total"] is None
    assert store["missing_eans"] == [EAN]
    assert store["items"] == [{"ean": EAN, "price": None}]
