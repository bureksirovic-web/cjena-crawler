"""Pack-size / unit-price regression tests — cjena-hr #598 (S2).

The issue: on the 54b733c family-test build, grocery packs displayed pack
sizes and unit-price dimensions that contradict the product name — "500 g
klara toast" showed 500 kg and €4.40/kom, "250 g Gloria" showed 250 kg,
"375 ml Opal" showed 375 l, and a 2 l Z'bregov milk showed "pakiranje
2000 l". The gram/ml pack tokens were mis-scaled to kg/l and the unit-price
dimension (€/kg vs €/kom) was wrong.

Root cause and where the fix lives (measured, read-only, 2026-12-08):

  * The mis-scaling and the €/kom mislabel were real on the family-test
    build, which pinned a crawler commit from BEFORE cjena-hr #482
    (92b3c0e, "one canonical pack per product — name-first, never a wrong
    label", merged 2026-12-07 21:37). The running family-test uvicorn
    (:8125) started 2026-12-07 19:54 — before that merge — so it served the
    old pre-#482 router, which published the crawled sales unit ("kom") and
    the crawled quantity verbatim: a "375 ML" quantity became
    base_quantity 375.0 under a litre label ("375 l"), and rows whose sales
    unit was "kom" carried per-kg/per-l unit prices rendered as "€/kom".

  * #482 is the crawler-side root-cause fix and it is ALREADY on main.
    `service.pack_size.canonicalise_pack` scales gram/ml tokens to the
    family base unit (500 g → 0.5 kg, 375 ml → 0.375 l) and the router
    publishes the family's base unit with unit_price_min = price / size, so
    the label is €/kg, €/l or €/kom (count only) by construction. A
    4,000-row sweep of live chain_products with pack tokens in the name
    (evidence/packunit-598/sweep_current_code.py) found ZERO sub-scale
    base_quantity rows under a kg/l label and ZERO €/kom mislabels (the one
    flagged row is a genuine piece-family pack priced per piece).

These tests LOCK that fix in so a stale or regressed build cannot silently
re-introduce the issue. They are the issue's own examples, quoted from the
issue text and the live crawl (read-only on cjena, 2026-12-08).

Two layers:
  1. Pure `canonicalise_pack` — the gram/ml scaling and family choice.
  2. Router-level (FakeDB + TestClient, no database, no network, no clock) —
     the canonical pack reaches the HTTP response with the right unit,
     base_quantity and unit_price_min, on BOTH the chain row and the
     product-level pack (the issue's product-detail header case).

No database, no network, no clock.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

CLAIM_DATE = dt.date(2026, 12, 8)  # synthetic "checked day", pinned clock


# ---------------------------------------------------------------------------
# Pure-function tests: canonicalise_pack scales gram/ml tokens correctly
# ---------------------------------------------------------------------------


def test_klara_toast_500g_is_half_a_kilo_not_500_kg():
    # THE issue case: "500G KLARA TOAST CLASSIC", quantity "500 G", unit
    # "KG". Before: base_quantity 500.0 under a kg label ("500 kg"). After:
    # mass 0.5 kg, trusted — the gram token scales to the family base unit.
    from service.pack_size import QuantityFamily, canonicalise_pack

    pack = canonicalise_pack(
        name="500G KLARA TOAST CLASSIC", quantity="500 G", unit="KG"
    )
    assert pack.family is QuantityFamily.MASS
    assert pack.size == Decimal("0.5")
    assert pack.trusted is True


def test_gloria_coffee_250g_is_a_quarter_kilo():
    # "250G GLORIA MLJEVENA KAVA VRE", quantity "250 G", unit "KG": mass
    # 0.25 kg — not 250 kg.
    from service.pack_size import QuantityFamily, canonicalise_pack

    pack = canonicalise_pack(
        name="250G GLORIA MLJEVENA KAVA VRE", quantity="250 G", unit="KG"
    )
    assert pack.family is QuantityFamily.MASS
    assert pack.size == Decimal("0.25")
    assert pack.trusted is True


def test_opal_detergent_375ml_is_litres_not_375():
    # "375ML OPAL KREM DETERDŽENT", quantity "375 ML", unit "KOM" (the sales
    # unit column says kom). The name's ml token scales to volume 0.375 l —
    # not 375 l, and the family is VOLUME even though the unit column says
    # kom.
    from service.pack_size import QuantityFamily, canonicalise_pack

    pack = canonicalise_pack(
        name="375ML OPAL KREM DETERDŽENT", quantity="375 ML", unit="KOM"
    )
    assert pack.family is QuantityFamily.VOLUME
    assert pack.size == Decimal("0.375")
    assert pack.trusted is True


def test_fit_kruh_420g_is_kg_not_kom():
    # Virovitica example: "FIT KRUH 420g", quantity "0,42 kg", unit "KOMAD".
    # mass 0.42 kg, trusted from name+quantity.
    from service.pack_size import QuantityFamily, canonicalise_pack

    pack = canonicalise_pack(name="FIT KRUH 420g", quantity="0,42 kg", unit="KOMAD")
    assert pack.family is QuantityFamily.MASS
    assert pack.size == Decimal("0.42")
    assert pack.trusted is True


def test_two_litre_milk_is_two_litres_not_2000():
    # "pakiranje 2000 l" case: a 2 l Z'bregov milk. The name's "2L" token is
    # 2 litres (volume), whether the quantity is the bare "2" (unit kom) or
    # the millilitre form "2000 ML". Neither may become 2000.
    from service.pack_size import QuantityFamily, canonicalise_pack

    p = canonicalise_pack(name="MLIJEKO 2L ZBREGOV VINDIJA", quantity="2", unit="KOM")
    assert (p.family, p.size, p.trusted) == (QuantityFamily.VOLUME, Decimal("2"), True)

    p = canonicalise_pack(
        name="MLIJEKO 2L ZBREGOV VINDIJA", quantity="2000 ML", unit="L"
    )
    assert (p.family, p.size, p.trusted) == (QuantityFamily.VOLUME, Decimal("2"), True)


def test_piece_pack_stays_piece_not_kg():
    # The count family is the ONLY one that may carry €/kom: a piece pack
    # stays PIECE with its count as the size.
    from service.pack_size import QuantityFamily, canonicalise_pack

    p = canonicalise_pack(name="JAJA M 10/1", quantity="0,01", unit="kom")
    assert (p.family, p.size, p.trusted) == (QuantityFamily.PIECE, Decimal("10"), True)


# ---------------------------------------------------------------------------
# Router-level tests: the canonical pack reaches the HTTP response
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


PRODUCT: dict[str, Any] = {
    "id": 37742,
    "ean": "3858881320017",  # the live klara-toast EAN from the issue
    "brand": None,
    "name": None,
    "quantity": None,
    "unit": None,  # products.unit is NULL on every row (measured)
}
CHAIN_ROWS = [{"id": 28, "code": "metro"}]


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


def _detail(client: TestClient, ean: str):
    r = client.get(f"/v2/products/{ean}/", params={"date": CLAIM_DATE.isoformat()})
    assert r.status_code == 200, r.text
    return r.json()


def test_klara_toast_detail_is_per_kg_not_per_kom(client_factory):
    # THE issue case end to end: klara toast 500 g at €2.20 must render
    # 0.5 kg and €4.40/kg (2.20 / 0.5), never "500 kg" and "€4.40/kom". The
    # crawled unit_price is deliberately the per-piece value (== price) to
    # prove the canonical path recomputes the per-kg dimension and does NOT
    # trust the crawler's kom-scale unit_price.
    cp_rows = [
        {
            "id": 190068,
            "chain_id": 28,
            "product_id": 37742,
            "code": "3858881320017",
            "name": "500G KLARA TOAST CLASSIC",
            "brand": None,
            "category": None,
            "unit": "KG",
            "quantity": "500 G",
        }
    ]
    db = FakeDB(
        product=PRODUCT,
        cp_rows=cp_rows,
        latest_rows=[
            # crawled unit_price == price: the crawler's per-piece fallback,
            # which would mislabel as €/kom if trusted.
            _latest_row(
                unit_price=Decimal("2.20"), regular=Decimal("2.20"), cp_id=190068
            ),
        ],
        chain_rows=CHAIN_ROWS,
    )
    body = _detail(client_factory(db), PRODUCT["ean"])
    row = body["chains"][0]
    assert row["unit"] == "kg"
    assert row["base_quantity"] == pytest.approx(0.5)
    assert row["unit_price_min"] == pytest.approx(2.20 / 0.5)  # 4.40 €/kg
    # The product-level pack travels with the canonical one (the issue's
    # product-detail header case): kg + 0.5, not kom.
    assert body["unit"] == "kg"
    assert body["base_quantity"] == pytest.approx(0.5)


def test_opal_detergent_detail_is_per_litre(client_factory):
    # "375ML OPAL" at €2.49 must render 0.375 l and €6.64/l (2.49 / 0.375),
    # never "375 l". The sales unit column says KOM; the canonical volume
    # family wins and the label is €/l.
    product = dict(PRODUCT, id=4727, ean="3859890222156")
    cp_rows = [
        {
            "id": 4727,
            "chain_id": 28,
            "product_id": 4727,
            "code": "OPAL-375",
            "name": "375ML OPAL KREM DETERDŽENT",
            "brand": None,
            "category": None,
            "unit": "KOM",
            "quantity": "375 ML",
        }
    ]
    db = FakeDB(
        product=product,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(
                unit_price=Decimal("2.49"), regular=Decimal("2.49"), cp_id=4727
            ),
        ],
        chain_rows=CHAIN_ROWS,
    )
    row = _detail(client_factory(db), str(product["ean"]))["chains"][0]
    assert row["unit"] == "L"
    assert row["base_quantity"] == pytest.approx(0.375)
    assert row["unit_price_min"] == pytest.approx(2.49 / 0.375)  # 6.64 €/l


def test_two_litre_milk_detail_is_two_litres_not_2000(client_factory):
    # The "pakiranje 2000 l" case: a 2 l Z'bregov milk. The name's 2L token
    # is the pack; base_quantity is 2 l and the label is €/l — never 2000.
    product = dict(PRODUCT, id=38443, ean="3850108020656")
    cp_rows = [
        {
            "id": 724678,
            "chain_id": 28,
            "product_id": 38443,
            "code": "ZBREGOV-2L",
            "name": "MLIJEKO 0,9%mm+KALCIJ 2L ZBREGOV VINDIJA",
            "brand": "VINDIJA",
            "category": None,
            "unit": "KOM",
            "quantity": "2",
        }
    ]
    db = FakeDB(
        product=product,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(
                unit_price=Decimal("1.15"), regular=Decimal("2.30"), cp_id=724678
            ),
        ],
        chain_rows=CHAIN_ROWS,
    )
    row = _detail(client_factory(db), str(product["ean"]))["chains"][0]
    assert row["unit"] == "L"
    assert row["base_quantity"] == pytest.approx(2)
    # unit_price_min = min(effs) / size = 2.30 / 2 = 1.15 €/l.
    assert row["unit_price_min"] == pytest.approx(1.15)


def test_piece_pack_label_is_per_kom(client_factory):
    # The count family is the ONLY one that may carry €/kom: a 10-piece egg
    # pack labels €/kom with unit_price_min = price / 10. This guards the
    # "€/kom piece only" half of the issue from over-firing.
    #
    # This fixture's chain is metro (retail): the #482/#173 name-first
    # doctrine trusts the name token, so the division stands and
    # unit_price_min publishes. (#801's placeholder fail-closed is scoped to
    # the pivac supplier feed — see _scale_unproven and
    # tests/test_fix_801_scale.py — not retail rows.) The #598 label
    # semantics under test — unit "kom" and base_quantity 10 for the count
    # family — are unchanged.
    product = dict(PRODUCT, id=1, ean="385600123004")
    cp_rows = [
        {
            "id": 1,
            "chain_id": 28,
            "product_id": 1,
            "code": "JAJA-10",
            "name": "JAJA M 10/1",
            "brand": None,
            "category": None,
            "unit": "kom",
            "quantity": "0,01",  # the crawler's per-piece fraction (#222)
        }
    ]
    db = FakeDB(
        product=product,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(unit_price=None, regular=Decimal("4.50"), cp_id=1),
        ],
        chain_rows=CHAIN_ROWS,
    )
    row = _detail(client_factory(db), str(product["ean"]))["chains"][0]
    assert row["unit"] == "kom"
    assert row["base_quantity"] == pytest.approx(10)
    assert row["min_price"] == pytest.approx(4.50)
    assert row["unit_price_min"] == pytest.approx(0.45)  # 4.50 / 10 €/kom
