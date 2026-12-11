"""Metro case-quantity regression tests — cjena-crawler #217 (S2).

The bug, measured live on :8123 (read-only, 2026-12-09): the Metro rows
for EAN 3850171710119 (code 184724, quantity "10 L") and EAN
3858882210034 (code 12801, quantity "15 L") published unit="L",
base_quantity=1.0 and unit_price_min == min_price (€15.75 / €25.04) —
the #45 "no pack established" signature — even though the retailer's
quantity string carries the case size. The #482 canonicalisation
trusted the product NAME ("1L TENA SUNCOKRETOVO ULJE", "1L ZVIJEZDA
ULJE SUNCOKRET" — one unit of the case) instead of the retailer
quantity, so the API published the whole case price as the per-litre
price: €15.75/L (9.94x the Zagreb cohort median) and €25.04/L (15.80x).
Expected: €1.58/L and €1.67/L at cent precision.

The fix: when the retailer quantity string parses to a positive size
whose OWN embedded unit is in the same family as the display ``unit``
field, that quantity is the authoritative source for the size sold and
wins over a contradicting name token; the router then publishes
unit_price_min = min_price / size. Failing closed stays the behaviour
when no quantity evidence exists (bare quantity, unknown unit, another
family) — the #482 name-first rule is unchanged for those.

Fixture values are quoted from the live crawl (measured 2026-12-09,
read-only on cjena via :8123): metro cp code 184724 name "1L TENA
SUNCOKRETOVO ULJE" unit "L" raw_unit "L" quantity "10 L" price 15.75
(10 stores, price_date 2026-12-06); metro cp code 12801 name "1L
ZVIJEZDA ULJE SUNCOKRET" unit "L" raw_unit "L" quantity "15 L" price
25.04. Both rows' crawled unit_price equals the price — the crawler's
per-piece fallback, the #45 signature that published the case price as
the litre price.

No database, no network, no clock.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

CLAIM_DATE = dt.date(2026, 12, 6)  # synthetic "checked day", pinned clock


# ---------------------------------------------------------------------------
# Pure-function tests: canonicalise_pack
# ---------------------------------------------------------------------------


def test_metro_10l_case_quantity_wins_over_name_token():
    # THE issue case, EAN 3850171710119 (metro code 184724): the name
    # "1L TENA SUNCOKRETOVO ULJE" carries a 1 L token, but the retailer
    # quantity string "10 L" parses to a positive size whose own embedded
    # unit (L) is in the same family as the display unit (L) — the
    # retailer quantity is the authoritative case size and wins.
    from service.pack_size import QuantityFamily, canonicalise_pack

    pack = canonicalise_pack(
        name="1L TENA SUNCOKRETOVO ULJE",
        quantity="10 L",
        unit="L",
        context="metro",
    )
    assert pack.family is QuantityFamily.VOLUME
    assert pack.size == Decimal(10)
    assert pack.trusted is True
    assert pack.source == "quantity"
    assert pack.disagreement is True  # logged, retailer quantity won


def test_metro_15l_case_quantity_wins_over_name_token():
    # EAN 3858882210034 (metro code 12801): same shape, "15 L" case.
    from service.pack_size import QuantityFamily, canonicalise_pack

    pack = canonicalise_pack(
        name="1L ZVIJEZDA ULJE SUNCOKRET",
        quantity="15 L",
        unit="L",
        context="metro",
    )
    assert pack.family is QuantityFamily.VOLUME
    assert pack.size == Decimal(15)
    assert pack.trusted is True
    assert pack.source == "quantity"
    assert pack.disagreement is True


def test_retailer_quantity_override_is_logged(caplog):
    # The override logs on the "pack_size" logger with the context and
    # names the winning side, like the #482 disagreement log.
    import logging

    from service.pack_size import canonicalise_pack

    with caplog.at_level(logging.WARNING, logger="pack_size"):
        canonicalise_pack(
            name="1L TENA SUNCOKRETOVO ULJE",
            quantity="10 L",
            unit="L",
            context="metro",
        )
    warnings = [r for r in caplog.records if r.name == "pack_size"]
    assert warnings, "the #217 override must be logged"
    assert "metro" in warnings[0].getMessage()
    assert "using the retailer quantity" in warnings[0].getMessage()


def test_name_still_wins_when_quantity_carries_no_own_unit():
    # Guard: the #482 name-first rule is unchanged when the quantity
    # string has no embedded unit — the unit field alone never overrides
    # the name (the #482 milk case).
    from service.pack_size import QuantityFamily, canonicalise_pack

    pack = canonicalise_pack(
        name="MLEKO 1 L", quantity="2", unit="kom", context="stridon"
    )
    assert pack.family is QuantityFamily.VOLUME
    assert pack.size == Decimal(1)
    assert pack.trusted is True
    assert pack.source == "name"
    assert pack.disagreement is True


def test_name_still_wins_when_quantity_family_differs_from_display():
    # Guard: the override needs the quantity's OWN unit in the DISPLAY
    # unit's family. "10 kom" (piece) against a litre product (display
    # unit L) does not override the name's 0.5 L token.
    from service.pack_size import QuantityFamily, canonicalise_pack

    pack = canonicalise_pack(
        name="SPUTINE 0,5 L", quantity="10 kom", unit="L", context="metro"
    )
    assert pack.family is QuantityFamily.VOLUME
    assert pack.size == Decimal("0.5")
    assert pack.trusted is True
    assert pack.source == "name"
    assert pack.disagreement is True


def test_notebook_sheet_litre_quantity_does_not_override():
    # cjena-hr #986 x cjena-crawler #217 interaction (PR #220 CI): on
    # notebook rows the retailer quantity "52 L" is the SHEET count,
    # not a volume. The name's own candidate is PIECE (sheet fallback
    # or "N kom"), so the #217 same-family override must not fire and
    # the name wins — otherwise the notebook multipack is published as
    # VOLUME 52 instead of the per-notebook pack, losing unit_price_min.
    from service.pack_size import QuantityFamily, canonicalise_pack

    pack = canonicalise_pack(
        name="BILJEŽNICA A-5 52L KARO MAR-MAR OTP",
        quantity="52 L",
        unit="L",
        context="ntl",
    )
    assert pack.family is QuantityFamily.PIECE
    assert pack.size == Decimal(1)
    assert pack.trusted is True
    assert pack.source == "name"
    assert pack.disagreement is True  # logged, the name won

    multipack = canonicalise_pack(
        name="Bilježnica A4 52 L 5 kom",
        quantity="52 L",
        unit="L",
        context="ntl",
    )
    assert (multipack.family, multipack.size) == (
        QuantityFamily.PIECE,
        Decimal(5),
    )
    assert multipack.trusted is True


def test_no_quantity_evidence_still_fails_closed():
    # Guard: with no quantity evidence the pack stays untrusted — the
    # fix must not invent a size from the name alone beyond #482, and a
    # bare unknown unit never becomes a pack.
    from service.pack_size import canonicalise_pack

    p = canonicalise_pack(name="TEST PROIZVOD", quantity="0,5", unit="PAKIRANA HRANA")
    assert p.trusted is False

    p = canonicalise_pack(name="1L TEST PROIZVOD", quantity=None, unit=None)
    assert (p.trusted, p.size) == (True, Decimal(1))  # name token alone, as #482


# ---------------------------------------------------------------------------
# Router-level tests: the case price no longer travels as the litre price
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


METRO_CHAIN = [{"id": 31, "code": "metro"}]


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


def _metro_db(ean: str, cp_id: int, name: str, code: str, quantity: str, price):
    """The live Metro row shape: crawled unit_price == price (#45 signature)."""
    return FakeDB(
        product={
            "id": cp_id,
            "ean": ean,
            "brand": None,
            "name": None,
            "quantity": None,
            "unit": None,
        },
        cp_rows=[
            {
                "id": cp_id,
                "chain_id": 31,
                "product_id": cp_id,
                "code": code,
                "name": name,
                "brand": None,
                "category": None,
                "unit": "L",
                "quantity": quantity,
            }
        ],
        latest_rows=[
            _latest_row(unit_price=Decimal(price), regular=Decimal(price), cp_id=cp_id),
        ],
        chain_rows=METRO_CHAIN,
    )


def test_metro_10l_case_publishes_per_litre_price(client_factory):
    # EAN 3850171710119: €15.75 for a 10 L case. Before: unit_price_min
    # 15.75 == min_price (the whole case price as the litre price).
    # After: base_quantity 10 and unit_price_min = 15.75 / 10 = 1.575
    # (€1.58/L at cent precision) — never equal to min_price.
    db = _metro_db(
        "3850171710119", 901, "1L TENA SUNCOKRETOVO ULJE", "184724", "10 L", "15.75"
    )
    r = client_factory(db).get(
        "/v2/products/3850171710119/", params={"date": CLAIM_DATE.isoformat()}
    )
    assert r.status_code == 200, r.text
    row = r.json()["chains"][0]
    assert row["unit"] == "L"
    assert row["min_price"] == pytest.approx(15.75)
    assert row["base_quantity"] == pytest.approx(10)
    assert row["unit_price_min"] == pytest.approx(1.575)
    assert row["unit_price_min"] != row["min_price"]
    # The product-level pack travels with the canonical one.
    body = r.json()
    assert body["base_quantity"] == pytest.approx(10)
    assert body["unit"] == "L"


def test_metro_15l_case_publishes_per_litre_price(client_factory):
    # EAN 3858882210034: €25.04 for a 15 L case. After: base_quantity 15
    # and unit_price_min = 25.04 / 15 ≈ 1.6693 (€1.67/L at cent precision).
    db = _metro_db(
        "3858882210034", 902, "1L ZVIJEZDA ULJE SUNCOKRET", "12801", "15 L", "25.04"
    )
    r = client_factory(db).get(
        "/v2/products/3858882210034/", params={"date": CLAIM_DATE.isoformat()}
    )
    assert r.status_code == 200, r.text
    row = r.json()["chains"][0]
    assert row["unit"] == "L"
    assert row["min_price"] == pytest.approx(25.04)
    assert row["base_quantity"] == pytest.approx(15)
    assert row["unit_price_min"] == pytest.approx(25.04 / 15)
    assert row["unit_price_min"] != row["min_price"]
