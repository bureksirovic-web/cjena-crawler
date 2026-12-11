"""Unit-headline fix tests — cjena-crawler #45 (S1, F14).

The bug, measured live on :8123: product "MLIJEKO 0,2 ZB" (EAN 3850108020601)
at chain "stridon" carries unit "kom", raw_unit "kom", quantity "1 L",
unit_price 2.25 — the price is PER LITRE (0.45 EUR per 0.2 L carton; the
chain's CIJENA_ZA_JEDINICU_MJERE column), but the API published unit "kom",
so the web ProductCard rendered "2,25 EUR/kom" next to a per-litre price.
The same product showed EUR/L at another chain (ktc/trgocentar carry unit
"L" in the crawl).

Root cause: service/routers/v2.py `_aggregate_chains` published
`base_unit or head["unit"]`, where parse_base_unit maps the unit COLUMN token
"kom" to base "kom" (countable) — the sales unit — even though unit_price is
per the product's true base-unit family.

These tests prove the conservative relabel:
  (a) the milk case now publishes the base unit paired with unit_price;
  (b) rows without unit_price (or with unit_price == price, the crawler's
      per-piece fallback) keep the previous behaviour;
  (c) inconsistent rows are NOT relabeled (fail closed).

No database, no network, no clock: the router-level tests swap a fake DB
layer under the real v2 router (same pattern as test_v2_akcija_wiring.py).
Fixture values are SYNTHETIC except the unit/quantity/price strings, which
are quoted from the live crawl (measured 2026-12-07, read-only on cjena:
stridon cp 605087 "MLIJEKO ZBREGOV 2.8% 1/5 VINDIJA" unit "kom", quantity
"1 L", rows regular_price 0.45/0.59 with unit_price 2.25/2.95).
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

CLAIM_DATE = dt.date(2026, 12, 6)  # synthetic "checked day", pinned clock


# ---------------------------------------------------------------------------
# Pure-function tests: the family logic and the fail-closed row check
# ---------------------------------------------------------------------------


def test_quantity_unit_family_reads_the_token():
    from service.pack_size import QuantityFamily
    from service.routers.v2 import _quantity_unit_family

    assert _quantity_unit_family("1 L") == QuantityFamily.VOLUME
    assert _quantity_unit_family("0,400 KG") == QuantityFamily.MASS
    assert _quantity_unit_family("2 l") == QuantityFamily.VOLUME
    assert _quantity_unit_family("10 kom") == QuantityFamily.PIECE
    # The token names the family even when it is a sub-multiple of the base
    # unit — the prefix multiplier is NOT applied (no factor invented).
    assert _quantity_unit_family("95 G") == QuantityFamily.MASS
    assert _quantity_unit_family("500 ml") == QuantityFamily.VOLUME


def test_quantity_unit_family_refuses_unknown_or_missing_tokens():
    from service.routers.v2 import _quantity_unit_family

    assert _quantity_unit_family("10") is None  # no token — family unknown
    assert _quantity_unit_family(None) is None
    assert _quantity_unit_family("") is None
    # Unknown tokens (chains dump category-ish text) are never guessed.
    assert _quantity_unit_family("1 pak") is None
    assert _quantity_unit_family("1 set") is None


def _row(unit_price, regular, special=None, cp_id=1, eff=None):
    if eff is None:
        eff = min(regular, special) if special is not None else regular
    return {
        "chain_product_id": cp_id,
        "unit_price": unit_price,
        "regular_price": regular,
        "special_price": special,
        "eff_price": eff,
    }


def test_unit_price_base_unit_milk_case():
    # (a) THE bug: stridon milk, unit column "kom", quantity "1 L",
    # unit_price 2.25 = 0.45 / 0.2 — per litre. unit_price != price proves
    # it is not the per-piece price; the implied pack (0.2 L) is plausible
    # for the volume family named by the "L" token. Relabel to "L".
    from service.routers.v2 import _unit_price_base_unit

    cps = {1: {"quantity": "1 L"}}
    rows = [_row(Decimal("2.25"), Decimal("0.45"))]
    assert _unit_price_base_unit(rows, cps, "1 L", "kom") == "L"


def test_unit_price_base_unit_none_without_unit_price():
    # (b) No unit_price anywhere: nothing to label — keep the sales unit.
    from service.routers.v2 import _unit_price_base_unit

    cps = {1: {"quantity": "1 L"}}
    rows = [_row(None, Decimal("1.85"))]
    assert _unit_price_base_unit(rows, cps, "1 L", "kom") is None


def test_unit_price_base_unit_per_piece_fallback_not_relabeled():
    # (b) unit_price == price is the crawler's fallback (base.py:811): the
    # row is priced per piece, so there is no per-base price to label.
    # Measured: stridon "1 L" rows with unit_price == regular_price keep
    # "kom".
    from service.routers.v2 import _unit_price_base_unit

    cps = {1: {"quantity": "1 L"}}
    rows = [_row(Decimal("1.85"), Decimal("1.85"))]
    assert _unit_price_base_unit(rows, cps, "1 L", "kom") is None


def test_unit_price_base_unit_fail_closed_on_implausible_pack():
    # (c) unit_price != price but the implied pack (price / unit_price) is
    # outside the volume family's plausible range — a data error, not a
    # per-base price. Keep the sales unit.
    from service.routers.v2 import _unit_price_base_unit

    cps = {1: {"quantity": "1 L"}}
    # implied = 100.00 / 0.02 = 5000 L — implausible for a retail pack.
    rows = [_row(Decimal("0.02"), Decimal("100.00"))]
    assert _unit_price_base_unit(rows, cps, "1 L", "kom") is None


def test_unit_price_base_unit_fail_closed_on_mixed_families():
    # (c) The head quantity names VOLUME but another row's chain_product
    # quantity names MASS — the chain's unit_price semantics are mixed.
    # Fail closed.
    from service.routers.v2 import _unit_price_base_unit

    cps = {1: {"quantity": "1 L"}, 2: {"quantity": "2 kg"}}
    rows = [
        _row(Decimal("2.25"), Decimal("0.45"), cp_id=1),
        _row(Decimal("4.00"), Decimal("8.00"), cp_id=2),
    ]
    assert _unit_price_base_unit(rows, cps, "1 L", "kom") is None


def test_unit_price_base_unit_fail_closed_on_missing_quantity():
    # (c) A row whose chain_product quantity is missing cannot be proven —
    # fail closed even when the head quantity looks fine.
    from service.routers.v2 import _unit_price_base_unit

    cps = {1: {"quantity": None}}
    rows = [_row(Decimal("2.25"), Decimal("0.45"))]
    assert _unit_price_base_unit(rows, cps, "1 L", "kom") is None


def test_unit_price_base_unit_mass_family():
    # The same rule for the mass family: "0,400 KG" names MASS; unit_price
    # != price and the implied pack (0.4 kg / 8.3 = ~0.048 kg) is plausible.
    from service.routers.v2 import _unit_price_base_unit

    cps = {1: {"quantity": "0,400 KG"}}
    rows = [_row(Decimal("8.30"), Decimal("3.32"))]
    # implied = 3.32 / 8.30 = 0.4 kg — exactly the quantity's base size.
    assert _unit_price_base_unit(rows, cps, "0,400 KG", "kom") == "kg"


def test_unit_price_base_unit_same_family_not_relabeled():
    # unit column already "L": the published unit IS the family's base unit.
    from service.routers.v2 import _unit_price_base_unit

    cps = {1: {"quantity": "1 L"}}
    rows = [_row(Decimal("2.25"), Decimal("0.45"))]
    assert _unit_price_base_unit(rows, cps, "1 L", "L") is None


def test_unit_price_base_unit_unknown_quantity_token_not_relabeled():
    # Quantity without a known base-unit token: family not determinable.
    from service.routers.v2 import _unit_price_base_unit

    cps = {1: {"quantity": "1 pak"}}
    rows = [_row(Decimal("2.25"), Decimal("0.45"))]
    assert _unit_price_base_unit(rows, cps, "1 pak", "kom") is None


def test_unit_price_base_unit_zero_unit_price_ignored():
    # A published unit_price of 0 is "no unit price" (the crawler nulls 0s
    # for other fields); it must not count as a per-base proof.
    from service.routers.v2 import _unit_price_base_unit

    cps = {1: {"quantity": "1 L"}}
    rows = [_row(Decimal("0"), Decimal("0.45"))]
    assert _unit_price_base_unit(rows, cps, "1 L", "kom") is None


# ---------------------------------------------------------------------------
# Router-level tests: the relabel reaches the HTTP response
# ---------------------------------------------------------------------------


def _latest_row(*, unit_price, regular, cp_id=100, store_id=10, special=None):
    """One canned `prices` row shaped like _LATEST_PRICES_SQL output."""
    eff = regular
    if special is not None:
        eff = min(regular, special)
    return {
        "chain_product_id": cp_id,
        "store_id": store_id,
        "price_date": CLAIM_DATE,
        "eff_price": eff,
        "regular_price": regular,
        "special_price": special,
        "unit_price": unit_price,
        "anchor_price": None,
        "anchor_price_date": None,
        "special_sale_type": None,
        "best_price_30": None,
    }


class FakeDB:
    """Answers the v2 router's parameterised queries by SQL marker."""

    def __init__(self, *, product, cp_rows, latest_rows, chain_rows):
        self.product = product
        self.cp_rows = cp_rows
        self.latest_rows = latest_rows
        self.chain_rows = chain_rows

    async def fetch(self, sql, *args):
        if "FROM public.prices" in sql and "anchor_price_date" in sql:
            return self.latest_rows
        if "p.price_date >= $2::date" in sql:  # history window: no history
            return []
        if "FROM public.chain_products" in sql:
            return self.cp_rows
        if "SELECT id, code FROM public.chains" in sql:
            return self.chain_rows
        if "WHERE id = ANY" in sql:
            return [self.product]
        raise AssertionError(f"FakeDB got unexpected SQL: {sql}")

    async def fetchrow(self, sql, *args):
        if "WHERE ean = $1" in sql:
            return self.product
        return None

    async def fetchval(self, sql, *args):
        return None


PRODUCT = {
    "id": 7,
    "ean": "3850108020601",  # the live milk EAN from the bug report
    "brand": "VINDIJA",
    "name": None,
    "quantity": "1",
    "unit": "kom",
}
CP_ROWS = [
    {
        "id": 100,
        "chain_id": 28,
        "product_id": 7,
        "code": "SKU-STRIDON-100",
        "name": "MLIJEKO ZBREGOV 2.8% 1/5 VINDIJA",
        "brand": "VINDIJA",
        "category": None,
        "unit": "kom",  # the sales unit column, verbatim from the crawl
        "quantity": "1 L",
    }
]
CHAIN_ROWS = [{"id": 28, "code": "stridon"}]


@pytest.fixture()
def client_factory(monkeypatch):
    """Build a TestClient around the REAL v2 router with a swapped-in FakeDB."""
    from fastapi import FastAPI

    import service.routers.v2 as v2

    def _make(db: FakeDB) -> TestClient:
        monkeypatch.setattr(v2, "_v2db", lambda: db)
        app = FastAPI()
        app.include_router(v2.router, prefix="/v2")
        return TestClient(app)

    return _make


def _chain_row(client: TestClient):
    r = client.get(
        "/v2/products/3850108020601/", params={"date": CLAIM_DATE.isoformat()}
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert len(data["chains"]) == 1
    return data["chains"][0]


def test_milk_case_publishes_base_unit_with_unit_price(client_factory):
    # (a) THE bug: unit column "kom", quantity "1 L", unit_price per litre
    # (2.25 = 0.45 / 0.2). The published unit must be "L" — the unit
    # unit_price is per — not "kom". raw_unit keeps the crawled column.
    db = FakeDB(
        product=PRODUCT,
        cp_rows=CP_ROWS,
        latest_rows=[
            _latest_row(unit_price=Decimal("2.25"), regular=Decimal("0.45")),
            _latest_row(
                unit_price=Decimal("2.95"), regular=Decimal("0.59"), store_id=11
            ),
        ],
        chain_rows=CHAIN_ROWS,
    )
    row = _chain_row(client_factory(db))
    assert row["unit"] == "L"
    assert row["raw_unit"] == "kom"  # the crawled column, untouched
    assert row["unit_price_min"] == 2.25  # the per-litre prices still travel


def test_rows_without_unit_price_keep_sales_unit(client_factory):
    # (b) No unit_price anywhere: the previous behaviour stands — the sales
    # unit "kom" is published, because there is no unit price to pair it with.
    db = FakeDB(
        product=PRODUCT,
        cp_rows=CP_ROWS,
        latest_rows=[_latest_row(unit_price=None, regular=Decimal("1.85"))],
        chain_rows=CHAIN_ROWS,
    )
    row = _chain_row(client_factory(db))
    assert row["unit"] == "kom"
    assert row["unit_price_min"] is None


def test_per_piece_fallback_rows_keep_sales_unit(client_factory):
    # (b) unit_price == regular_price is the crawler's per-piece fallback
    # (measured: 10,000 stridon "1 L" rows). No per-base price to label —
    # keep "kom".
    db = FakeDB(
        product=PRODUCT,
        cp_rows=CP_ROWS,
        latest_rows=[_latest_row(unit_price=Decimal("1.85"), regular=Decimal("1.85"))],
        chain_rows=CHAIN_ROWS,
    )
    row = _chain_row(client_factory(db))
    assert row["unit"] == "kom"


def test_inconsistent_rows_are_not_relabeled(client_factory):
    # (c) unit_price != price but the implied pack (100.00 / 0.02 = 5000 L)
    # is outside the volume family's plausible range: a data error, not a
    # per-base price. Keep "kom".
    db = FakeDB(
        product=PRODUCT,
        cp_rows=CP_ROWS,
        latest_rows=[
            # implied = 100.00 / 0.02 = 5000 L — implausible for milk.
            _latest_row(unit_price=Decimal("0.02"), regular=Decimal("100.00")),
        ],
        chain_rows=CHAIN_ROWS,
    )
    row = _chain_row(client_factory(db))
    assert row["unit"] == "kom"


def test_cheapest_listings_own_unit_price_supplies_scale(client_factory):
    # The cheapest listing supplies its own scale, even when another
    # listing for this product has a different sales basis.
    cps = [
        dict(CP_ROWS[0], id=100),
        dict(CP_ROWS[0], id=101, name="MLIJEKO ZBREGOV 2.8% 1/5 VINDIJA Z"),
    ]
    db = FakeDB(
        product=PRODUCT,
        cp_rows=cps,
        latest_rows=[
            _latest_row(unit_price=Decimal("2.25"), regular=Decimal("0.45"), cp_id=100),
            _latest_row(
                unit_price=Decimal("1.85"),
                regular=Decimal("1.85"),
                cp_id=101,
                store_id=11,
            ),
        ],
        chain_rows=CHAIN_ROWS,
    )
    row = _chain_row(client_factory(db))
    assert row["unit"] == "L"
    assert row["base_quantity"] == pytest.approx(0.2)
    assert row["unit_price_min"] == pytest.approx(2.25)
