"""tests/test_basket_pack_parity.py — cjena-crawler#285 (RC3-T3a, basket parity).

Astra finding (RC3 design, review item D): the basket queries lack pack
inputs — ``/v2/basket/`` items published the row's raw ``unit_price`` (the
crawler's fallback copy when the chain published none), while ``/v2/search``
and ``/v2/products`` published the canonical ``unit_price_min`` /
``base_quantity`` computed by ``canonicalise_pack`` from the listing's
``name``/``quantity``/``unit``. The same EAN could therefore quote one unit
price in search and another in the basket (the hr#1254 parity gap).

Fix under test: the basket endpoint passes each listing's quantity/unit/name
into ``canonicalise_pack``; basket items gain ``unit_price_min``, ``unit``,
``base_quantity`` and ``canonical_pack``. ``price``/``unit_price`` keep their
meaning (the web uses them per item); the legacy field names are the search
path's names.

Parity rule (issue #285 body): ``/v2/basket`` and ``/v2/search`` return
IDENTICAL ``unit_price_min`` and ``base_quantity``. ``/v2/search`` publishes
the minimum price per base unit over its store scope (``_aggregate_chains``);
``/v2/basket`` requires a town, so the basket quotes the SAME TOWN-SCOPED
minimum price row a town-scoped search publishes (Luna FIX #7, PR #383:
parity pool = town-scope rows + nearby gap rows, never an unscoped fetch) —
a pricier store's ``price`` keeps its own value, its parity fields do not
diverge from search, and a chain minimum outside the town scope does not
leak into the basket.

Fixture: the ``tests/test_eggunit_253.py`` FakeDB rows (Konzum egg EAN
``konzum:02000043``, "JAJA K PLUS M 10/1 GASTRO", quantity "1.00 ko",
unit_price == regular_price == 0.14 — the #45 per-piece fallback signature).

No database, no network, no clock.
"""

from __future__ import annotations

import asyncio
import datetime as dt
from decimal import Decimal
from typing import Any

import pytest

from tests.test_eggunit_253 import (
    CHAIN_ROWS,
    EAN,
    NAME,
    PRODUCT,
    RAW_PRICE,
    FakeDB,
    _latest_row,
)

CLAIM_DATE = dt.date(2026, 12, 8)  # same pinned clock as the eggunit suite


def _load_v2():
    """Import service.routers.v2 lazily, guard against limiter pinning.

    Mirrors tests/test_eggunit_253.py: v2 builds its rate limiter from
    settings at import time, so the rate limit is raised first.
    """
    from service.config import settings

    if settings.v2_rate_limit_per_min < 100_000:
        settings.v2_rate_limit_per_min = 100_000
    import service.routers.v2 as v2

    return v2


class BasketDB(FakeDB):
    """The eggunit FakeDB answering the basket's queries.

    The chain_products rows carry the FULL listing (name/quantity/unit):
    those are the pack inputs the basket endpoint must pass into
    canonicalise_pack (#285). The bare-row shape the old basket code needed
    no longer describes what the endpoint reads.

    ``store_rows`` is settable after construction (default: the single
    store 903) so a test can script a multi-store town.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.store_rows = [
            {
                "store_id": 903,
                "chain_code": "konzum",
                "store_code": "0903",
                "address": None,
                "store_type": None,
            }
        ]

    async def fetch(self, sql, *args):
        if "cjena.store_town st" in sql:
            return self.store_rows
        if "cjena.v_store_town" in sql:
            # The search-side town scope (_town_store_rows). Derived from
            # the SAME store_rows the basket endpoint resolved, so both
            # endpoints see one town scope (Luna FIX #7, PR #383).
            return [
                {
                    "store_id": r["store_id"],
                    "nearby": False,
                    "town_name": "Osijek",
                    "store_code": r["store_code"],
                    "distance_m": None,
                }
                for r in self.store_rows
            ]
        if "FROM public.products" in sql:
            return [dict(self.product)]
        if "FROM public.chain_products" in sql:
            return self.cp_rows
        if "FROM public.prices" in sql:
            # Store-filter-aware price rows: a scoped fetch (store_ids given)
            # only sees its own stores; an unscoped fetch sees everything.
            # Luna FIX #7 (PR #383): the basket parity fetch must be scoped,
            # so a row outside the town scope must not leak into the parity
            # fields.
            if "ANY($3::int[])" in sql:
                wanted = set(args[2] or ())
                return [r for r in self.latest_rows if r["store_id"] in wanted]
            return self.latest_rows
        return await super().fetch(sql, *args)

    async def fetchrow(self, sql, *args):
        if "cjena.towns" in sql:
            return {
                "id": 1,
                "slug": "osijek",
                "name": "Osijek",
                "municipality": None,
                "county": None,
                "lat": None,
                "lon": None,
                "town_has_mapping": True,
            }
        return await super().fetchrow(sql, *args)


def _egg_db(unit_price=RAW_PRICE, *, quantity="1.00 ko", regular=RAW_PRICE) -> BasketDB:
    """The measured Konzum egg listing rows (same as the eggunit fixture)."""
    product = dict(PRODUCT, id=105777, ean=EAN)
    cp_rows = [
        {
            "id": 105777,
            "chain_id": 28,
            "product_id": 105777,
            "code": "02000043",
            "name": NAME,
            "brand": None,
            "category": None,
            "unit": "ko",
            "quantity": quantity,
        }
    ]
    return BasketDB(
        product=product,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(
                105777,
                unit_price=unit_price,
                regular=regular,
                eff=regular,
            )
        ],
        chain_rows=CHAIN_ROWS,
    )


async def _basket_item(db: FakeDB, ean: str = EAN) -> dict[str, Any]:
    v2 = _load_v2()
    out = await v2.basket(town="osijek", eans=ean, chains=None)
    return out["stores"][0]["items"][0]


def _search_row(db: FakeDB, *, town: str | None = None) -> dict[str, Any]:
    """The canonical chain row for the same listing via /v2/products/.

    ``town`` selects the town-scoped variant (Luna FIX #7, PR #383): the
    basket parity fields must match the town-scoped search row, so the
    reference side of a parity assertion has to use the same scope.
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    v2 = _load_v2()
    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    client = TestClient(app)
    # Swap the DB for this call only (the eggunit suite's pattern).
    original = v2._v2db
    v2._v2db = lambda: db
    params: dict[str, str] = {"date": CLAIM_DATE.isoformat()}
    if town is not None:
        params["town"] = town
    try:
        r = client.get(f"/v2/products/{EAN}/", params=params)
    finally:
        v2._v2db = original
    assert r.status_code == 200, r.text
    return r.json()["chains"][0]


# ---------------------------------------------------------------------------
# The basket item carries the canonical pack (fails before the fix: the keys
# do not exist yet).
# ---------------------------------------------------------------------------


def test_basket_item_gains_canonical_pack_fields(monkeypatch):
    v2 = _load_v2()
    db = _egg_db()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    item = asyncio.run(_basket_item(db))
    # Additive fields only — the existing item keys keep their meaning.
    assert item["price"] == pytest.approx(0.14)
    assert item["unit_price"] == pytest.approx(0.14)
    assert item["unit_price_min"] == pytest.approx(0.14)
    assert item["base_quantity"] == pytest.approx(1)
    assert item["unit"] == "kom"
    assert item["canonical_pack"] is not None
    assert item["canonical_pack"]["pack_count"] == 1
    assert item["canonical_pack"]["evidence"] == "quantity"


# ---------------------------------------------------------------------------
# THE parity rule: for the same listing, store and price date, /v2/basket
# and /v2/search return identical unit_price_min and base_quantity.
# ---------------------------------------------------------------------------


def test_parity_unit_price_min_and_base_quantity_match_search(monkeypatch):
    db = _egg_db()
    v2 = _load_v2()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    item = asyncio.run(_basket_item(db))
    search_row = _search_row(db)
    # Identical unit price per base unit ...
    assert item["unit_price_min"] == pytest.approx(search_row["unit_price_min"])
    # ... and identical base quantity for the same listing.
    assert item["base_quantity"] == pytest.approx(search_row["base_quantity"])
    assert item["unit"] == search_row["unit"]
    assert item["canonical_pack"] == search_row["canonical_pack"]
    # Absolute pins from the measured row (guard against both sides moving
    # together by mistake): 0.14 per egg, not 0.014 per 10-pack.
    assert item["unit_price_min"] == pytest.approx(0.14)
    assert item["base_quantity"] == pytest.approx(1)


def test_parity_holds_for_a_divided_pack_too(monkeypatch):
    # A genuine 10-pack: the feed says "10 kom" AND the name says "10/1";
    # the division is corroborated (eggunit test_feed_agrees_with_name_token).
    # The basket must divide by the SAME base quantity as search.
    db = _egg_db(quantity="10 kom")
    v2 = _load_v2()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    item = asyncio.run(_basket_item(db))
    search_row = _search_row(db)
    assert item["unit_price_min"] == pytest.approx(search_row["unit_price_min"])
    assert item["base_quantity"] == pytest.approx(search_row["base_quantity"])
    assert item["base_quantity"] == pytest.approx(10)
    assert item["unit_price_min"] == pytest.approx(0.014)
    assert item["canonical_pack"] == search_row["canonical_pack"]


def test_parity_fallback_raw_unit_when_no_canonical_size(monkeypatch):
    # Luna FIX on PR #383: a listing whose unit does not canonicalise to a
    # size (here "dag") takes the raw-unit fallback on BOTH paths. The basket
    # must project exactly what the search row shows — unit "dag",
    # base_quantity None, unit_price_min None, canonical_pack None — instead
    # of inventing a division or a different unit.
    db = _dag_db()
    v2 = _load_v2()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    item = asyncio.run(_basket_item(db))
    search_row = _search_row(db)
    assert item["unit"] == search_row["unit"] == "dag"
    assert item["base_quantity"] is None
    assert search_row["base_quantity"] is None
    assert item["unit_price_min"] is None
    assert search_row["unit_price_min"] is None
    assert item["canonical_pack"] is None
    assert item["canonical_pack"] == search_row["canonical_pack"]


def _dag_db() -> BasketDB:
    """A listing whose unit does not canonicalise to a size (Luna FIX, #383).

    "ŠEĆER" with unit "dag" and no quantity/name size: canonicalise_pack
    yields size=None, unit_base=None, trusted=False, so both the basket and
    the search path fall back to the raw unit. Measured: parse_base_unit
    ("dag")[0] == "dag", is_piece_goods("ŠEĆER") is False.
    """
    product = dict(PRODUCT, id=105777, ean=EAN)
    cp_rows = [
        {
            "id": 105777,
            "chain_id": 28,
            "product_id": 105777,
            "code": "SECER",
            "name": "ŠEĆER",
            "brand": None,
            "category": None,
            "unit": "dag",
            "quantity": None,
        }
    ]
    return BasketDB(
        product=product,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(
                105777,
                unit_price=Decimal("2.50"),
                regular=Decimal("2.50"),
                eff=Decimal("2.50"),
            )
        ],
        chain_rows=CHAIN_ROWS,
    )


# ---------------------------------------------------------------------------
# THE multi-store case (Luna FIX on PR #383, head cfd8feb): the basket's
# parity fields quote the SAME chain-minimum price row /v2/search exposes —
# for EVERY store of the chain, including a pricier one. The item's own
# ``price``/``unit_price`` keep this store's values (the design's
# do-not-change list); the additive parity fields are the search path's
# projection, computed from the chain-minimum listing.
# ---------------------------------------------------------------------------


def _multi_store_db() -> BasketDB:
    """One chain listing, two stores: 903 at 0.14, 904 at 0.99.

    The chain minimum is 0.14 (store 903). Search exposes 0.14; the basket
    must expose 0.14 for BOTH stores' parity fields.
    """
    db = _egg_db()
    db.store_rows = [
        {
            "store_id": 903,
            "chain_code": "konzum",
            "store_code": "0903",
            "address": None,
            "store_type": None,
        },
        {
            "store_id": 904,
            "chain_code": "konzum",
            "store_code": "0904",
            "address": None,
            "store_type": None,
        },
    ]
    db.latest_rows = [
        _latest_row(
            105777,
            unit_price=RAW_PRICE,
            regular=RAW_PRICE,
            eff=RAW_PRICE,
            store_id=903,
        ),
        _latest_row(
            105777,
            unit_price=Decimal("0.99"),
            regular=Decimal("0.99"),
            eff=Decimal("0.99"),
            store_id=904,
        ),
    ]
    return db


def test_parity_holds_for_a_pricier_store_in_the_same_chain(monkeypatch):
    db = _multi_store_db()
    v2 = _load_v2()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    out = asyncio.run(v2.basket(town="osijek", eans=EAN, chains=None))
    search_row = _search_row(db)
    by_code = {s["store_code"]: s for s in out["stores"]}
    cheap = by_code["0903"]["items"][0]
    dear = by_code["0904"]["items"][0]
    # The per-store price keeps its meaning: 0.99 at store 904, 0.14 at 903.
    assert dear["price"] == pytest.approx(0.99)
    assert cheap["price"] == pytest.approx(0.14)
    # The parity fields are IDENTICAL to the search row for BOTH stores —
    # the pricier store does not diverge from search anymore.
    assert dear["unit_price_min"] == pytest.approx(search_row["unit_price_min"])
    assert dear["base_quantity"] == pytest.approx(search_row["base_quantity"])
    assert dear["unit"] == search_row["unit"]
    assert cheap["unit_price_min"] == pytest.approx(search_row["unit_price_min"])
    assert cheap["base_quantity"] == pytest.approx(search_row["base_quantity"])
    # Absolute pins from the fixture (guard against both sides moving
    # together by mistake): the chain minimum is 0.14 (store 903's eff),
    # base_quantity 1 for this per-piece listing.
    assert search_row["unit_price_min"] == pytest.approx(0.14)
    assert dear["unit_price_min"] == pytest.approx(0.14)
    assert dear["base_quantity"] == pytest.approx(1)


# ---------------------------------------------------------------------------
# The multi-listing case (Luna FIX #5 on PR #383, head 1602bdd): ONE chain,
# ONE EAN, TWO listings with different packs. Luna's concern: the basket's
# (chain_code, ean) grouping key could diverge from /v2/search when an EAN
# has several listings in one chain. Measured refutation: every listing of an
# EAN belongs to that EAN's (unique) product, so the key covers ALL of them;
# the tie-break (eff, chain_product_id, store_id) and the pack source (the
# cheapest row's listing) are identical to _aggregate_chains. Pinned here in
# the DISCRIMINATING direction: the chain minimum comes from a DIFFERENT
# listing (the 6-pack at store 904) than store 903's own row (the per-piece
# listing) — a basket that fell back to the item's own listing would quote
# base_quantity 1 / 0.99 for store 903, not the chain-min 6 / 0.05.
# ---------------------------------------------------------------------------


def _multi_listing_db() -> BasketDB:
    """One chain (28/konzum), one EAN, two listings: per-piece + 6-pack.

    Store 903 carries only the dear per-piece listing (0.99); store 904
    carries the cheap 6-pack (0.30). The chain minimum is the 6-pack's row
    (0.30 -> 0.05 per egg, base_quantity 6) — a DIFFERENT listing than store
    903's own row, so the test discriminates the chain-min selection.
    """
    product = dict(PRODUCT, id=105777, ean=EAN)
    cp_rows = [
        {
            "id": 105777,
            "chain_id": 28,
            "product_id": 105777,
            "code": "02000043",
            "name": NAME,  # "JAJA K PLUS M 10/1 GASTRO" (per-piece)
            "brand": None,
            "category": None,
            "unit": "ko",
            "quantity": "1.00 ko",
        },
        {
            "id": 200001,
            "chain_id": 28,
            "product_id": 105777,
            "code": "02000099",
            "name": "JAJA K PLUS M 6/1 GASTRO",
            "brand": None,
            "category": None,
            "unit": "kom",
            "quantity": "6 kom",
        },
    ]
    db = BasketDB(
        product=product,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(
                105777,
                unit_price=Decimal("0.99"),
                regular=Decimal("0.99"),
                eff=Decimal("0.99"),
                store_id=903,
            ),
            _latest_row(
                200001,
                unit_price=Decimal("0.30"),
                regular=Decimal("0.30"),
                eff=Decimal("0.30"),
                store_id=904,
            ),
        ],
        chain_rows=CHAIN_ROWS,
    )
    db.store_rows = [
        {
            "store_id": 903,
            "chain_code": "konzum",
            "store_code": "0903",
            "address": None,
            "store_type": None,
        },
        {
            "store_id": 904,
            "chain_code": "konzum",
            "store_code": "0904",
            "address": None,
            "store_type": None,
        },
    ]
    return db


def test_parity_holds_for_multiple_listings_of_one_ean(monkeypatch):
    # Luna FIX #5 (refuted by measurement, see the section comment): an EAN
    # with several listings in one chain does NOT make the basket diverge
    # from /v2/search. The (chain_code, ean) key groups every listing of the
    # EAN, and the basket quotes the chain-minimum listing's pack — here the
    # 6-pack at store 904, NOT store 903's own per-piece listing.
    db = _multi_listing_db()
    v2 = _load_v2()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    out = asyncio.run(v2.basket(town="osijek", eans=EAN, chains=None))
    search_row = _search_row(db)
    by_code = {s["store_code"]: s for s in out["stores"]}
    dear_store = by_code["0903"]["items"][0]  # own row is the per-piece 0.99
    cheap_store = by_code["0904"]["items"][0]
    # Per-store price keeps its meaning: 0.99 at 903, 0.30 at 904.
    assert dear_store["price"] == pytest.approx(0.99)
    assert cheap_store["price"] == pytest.approx(0.30)
    # The parity fields are the chain minimum for BOTH stores and identical
    # to the search row (the invariant Luna questioned in FIX #5).
    assert dear_store["base_quantity"] == pytest.approx(search_row["base_quantity"])
    assert dear_store["unit_price_min"] == pytest.approx(search_row["unit_price_min"])
    assert cheap_store["base_quantity"] == pytest.approx(search_row["base_quantity"])
    assert cheap_store["unit_price_min"] == pytest.approx(search_row["unit_price_min"])
    # Absolute pins (guard against both sides moving together): the chain
    # minimum is the 6-pack at 0.30 -> 0.05 per egg, base_quantity 6.
    assert search_row["base_quantity"] == pytest.approx(6)
    assert search_row["unit_price_min"] == pytest.approx(0.05)
    assert dear_store["base_quantity"] == pytest.approx(6)
    assert dear_store["unit_price_min"] == pytest.approx(0.05)


# ---------------------------------------------------------------------------
# Luna FIX #6 on head 82f54c7: the claim was that the basket's parity fetch
# "_latest_prices can return rows from all dates", so basket parity could
# reflect a different price row than search. Measured refutation: both
# endpoints call the SAME _latest_prices function, whose SQL (_offer_as_of)
# returns EXACTLY ONE row per (listing, store) — the projection row when its
# price_date is on-or-before the requested date, else the latest history row
# on-or-before that date (ORDER BY price_date DESC LIMIT 1). It never returns
# "all dates". The date and availability arguments are identical on both
# paths (both default to today; include_unavailable defaults to False on both
# endpoints). Pinned here by recording both paths' _latest_prices calls: any
# future drift in the date, the availability flag, or the fetch function
# fails this test.
# ---------------------------------------------------------------------------


def test_basket_and_search_price_fetch_share_selection(monkeypatch):
    # Superseded by Luna FIX #7 (PR #383): the original version of this test
    # pinned the basket parity fetch as UNscoped. The parity pool is now the
    # town-scoped row set /v2/search aggregates for the same town (town-scope
    # latest prices + nearby gap rows) — /v2/basket requires a town, so its
    # parity fields must agree with the town-scoped search, never with the
    # global-minimum variant. No fetch on either path is unscoped anymore.
    db = _multi_store_db()
    v2 = _load_v2()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    calls: list[tuple] = []
    real = v2._latest_prices

    async def recorder(ids, date, store_ids, include_unavailable=False):
        calls.append((tuple(sorted(ids)), date, store_ids, include_unavailable))
        return await real(ids, date, store_ids, include_unavailable)

    monkeypatch.setattr(v2, "_latest_prices", recorder)

    # include_unavailable is passed explicitly (the direct call leaves the
    # FastAPI Query marker unresolved); the search side below proves the
    # HTTP default resolves to False, and both endpoints declare Query(False).
    asyncio.run(
        v2.basket(town="osijek", eans=EAN, chains=None, include_unavailable=False)
    )
    assert calls, "basket fetched prices"
    assert all(c[2] is not None for c in calls), "no unscoped fetch on the basket path"
    assert all(c[2] == [903, 904] for c in calls), "basket fetches use the town scope"
    assert all(c[1] == dt.date.today() for c in calls), "basket uses today"
    assert all(c[3] is False for c in calls), "availability default honoured"

    # Search path: town-scoped /v2/products/ — the SAME town store scope and
    # the same date/availability selection as the basket.
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(v2.router, prefix="/v2")
    client = TestClient(app)
    calls.clear()
    r = client.get(f"/v2/products/{EAN}/", params={"town": "osijek"})
    assert r.status_code == 200, r.text
    assert len(calls) >= 1, "search path fetched prices"
    assert all(c[2] == [903, 904] for c in calls), "search uses the same town scope"
    assert all(c[1] == dt.date.today() for c in calls), "search defaults to today"
    assert all(c[3] is False for c in calls), "search availability default matches"


# ---------------------------------------------------------------------------
# Luna FIX #7 (PR #383): the parity pool must be the TOWN's row set, not the
# chain-wide minimum. A chain minimum that lives OUTSIDE the town scope must
# not leak into the basket's parity fields — town-scoped /v2/search aggregates
# only the town's rows, so the basket must quote the same.
# ---------------------------------------------------------------------------


def test_parity_pool_is_town_scoped_not_chain_wide(monkeypatch):
    # Town scope = store 904 only (0.99). The chain-wide minimum 0.14 lives
    # at store 903, outside the town. Luna's FIX #7 example: the diff
    # described a town price of 0.99 but a chain-wide minimum of 0.14 — the
    # basket must quote 0.99, exactly like town-scoped search.
    db = _multi_store_db()
    db.store_rows = [db.store_rows[1]]  # town scope = store 904 only
    v2 = _load_v2()
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    item = asyncio.run(_basket_item(db))
    search_row = _search_row(db, town="osijek")
    # Parity against the TOWN-SCOPED search row ...
    assert item["unit_price_min"] == pytest.approx(search_row["unit_price_min"])
    assert item["base_quantity"] == pytest.approx(search_row["base_quantity"])
    # ... and absolute pins: the town price, NOT the chain-wide minimum.
    assert item["unit_price_min"] == pytest.approx(0.99)
    assert item["unit_price_min"] != pytest.approx(0.14)
    assert search_row["unit_price_min"] == pytest.approx(0.99)
    # The item's own price is the town row's price (unchanged semantics).
    assert item["price"] == pytest.approx(0.99)


# ---------------------------------------------------------------------------
# The pure projection contract: ``_pack_parity_fields`` divides the QUOTED
# row's effective price by ``base_quantity``. The endpoint quotes the
# chain-minimum row (same selection as ``_aggregate_chains``) — pinned
# end-to-end by test_parity_holds_for_a_pricier_store_in_the_same_chain.
# ---------------------------------------------------------------------------


def test_pack_parity_fields_divide_the_quoted_rows_own_eff_price():
    v2 = _load_v2()
    cp = {"name": NAME, "quantity": "1.00 ko", "unit": "ko"}
    row = {
        "eff_price": Decimal("3.00"),
        "special_price": None,
        "price": Decimal("3.00"),
    }
    fields = v2._pack_parity_fields(
        cp, chain_code="konzum", price_row=row, product_name=None
    )
    # base_quantity is 1 for this per-piece listing, so unit_price_min == eff.
    assert fields["base_quantity"] == pytest.approx(1)
    assert fields["unit_price_min"] == pytest.approx(3.00)
    # The invariant: unit_price_min * base_quantity == the quoted row's
    # eff_price (the search row computes min_price / base_quantity the same
    # way — see the design's property test T4).
    assert fields["unit_price_min"] * fields["base_quantity"] == pytest.approx(
        float(row["eff_price"])
    )
    # A NULL eff_price yields a NULL unit_price_min (no invented division).
    row_null = {"eff_price": None, "special_price": None, "price": None}
    fields_null = v2._pack_parity_fields(
        cp, chain_code="konzum", price_row=row_null, product_name=None
    )
    assert fields_null["unit_price_min"] is None


# ---------------------------------------------------------------------------
# Shape guards: additive keys must not disturb the existing basket shape.
# ---------------------------------------------------------------------------


def test_missing_item_shape_unchanged(monkeypatch):
    # A store that does not carry the EAN keeps the {"ean", "price": None}
    # shape — no pack fields are invented for an unpriced item (#609 rule).
    db = _egg_db()
    v2 = _load_v2()
    db.latest_rows = []  # no price rows at all
    monkeypatch.setattr(v2, "_v2db", lambda: db)
    out = asyncio.run(v2.basket(town="osijek", eans=EAN, chains=None))
    store = out["stores"][0]
    assert store["complete"] is False
    assert store["items"] == [{"ean": EAN, "price": None}]
