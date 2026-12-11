"""Canonical pack tests — cjena-hr #482 (S1: wrong pack size / unit-price label).

The bug, measured live on :8123 (read-only, 2026-12-07): the owner searched
"čokolino" in Đakovo on the phone and saw "COKOLINO TOFFEE 330 G LINO ·
330 kg · 5,49 € · 16,64 €/kom · Kaufland" — the label said €/kom while the
unit_price was per kilogram, and base_quantity said "330 kg" for a 330 g
pack. Root cause: the API published the crawled sales unit ("kom") and the
crawled quantity as-is, and the unit label followed whichever column the
crawler happened to fill — never the product's own name.

The fix (issue text): one canonical pack per product — a dimension
(mass | volume | count) and a size in kg / l / pieces. The name is parsed
FIRST ("330 G", "1KG", "0,5 L", "10 kom"), the chain quantity second; on
disagreement the name wins and the disagreement is logged. Unit price =
price / size in kg or l, so the label is always €/kg, €/l or €/kom (count
only). If the size can't be trusted, unit_price is null and no label is
shown — never a wrong one.

Fixture values are quoted from the live crawl (measured 2026-12-07,
read-only on cjena, product 8410 / EAN 3856020290245 "ČOKOLINO TOFFEE
330 G LINO"): kaufland cp 229282 name "Čokolino Zobene pahulj.mix Toffee
330g" unit "KOM" quantity "0,330" price 5.49; boso cp 8411 name "HRANA
LINO 330 g ČOK.TOFFEE" unit "kg" quantity "330 G" price 5.99;
jadranka_trgovina cp 726851 quantity "3,03" (!) unit "KOM".

No database, no network, no clock.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from tests.crawler.store import test_pivac

CLAIM_DATE = dt.date(2026, 12, 6)  # synthetic "checked day", pinned clock
pivac_products = test_pivac.products


# ---------------------------------------------------------------------------
# Pure-function tests: canonicalise_pack
# ---------------------------------------------------------------------------


def test_cokolino_kaufland_case_name_wins_over_unit_field():
    # THE issue case: kaufland "Čokolino Zobene pahulj.mix Toffee 330g",
    # quantity "0,330" (no unit), unit field "KOM". The name says 330 g
    # (mass 0.33 kg); the unit field would say 0.33 pieces — a family
    # disagreement. The name wins: mass, 0.33 kg, trusted.
    from service.pack_size import QuantityFamily, canonicalise_pack

    pack = canonicalise_pack(
        name="Čokolino Zobene pahulj.mix Toffee 330g",
        quantity="0,330",
        unit="KOM",
        context="kaufland",
    )
    assert pack.family is QuantityFamily.MASS
    assert pack.size == Decimal("0.33")
    assert pack.trusted is True
    assert pack.source == "name"
    assert pack.disagreement is True  # logged, name won


def test_cokolino_boso_case_name_and_quantity_agree():
    # boso "HRANA LINO 330 g ČOK.TOFFEE", quantity "330 G", unit "kg":
    # name says mass 0.33 kg; the quantity "330 G" also says mass 0.33 kg
    # — they agree, the source is "name+quantity", no disagreement.
    from service.pack_size import QuantityFamily, canonicalise_pack

    pack = canonicalise_pack(
        name="HRANA LINO 330 g ČOK.TOFFEE",
        quantity="330 G",
        unit="kg",
        context="boso",
    )
    assert pack.family is QuantityFamily.MASS
    assert pack.size == Decimal("0.33")
    assert pack.trusted is True
    assert pack.source == "name+quantity"
    assert pack.disagreement is False


def test_cokolino_jadranka_case_name_wins_over_bogus_quantity():
    # jadranka_trgovina: name carries "330G", quantity "3,03" (!) with unit
    # "KOM" — the crawled quantity is bogus. The name wins: mass 0.33 kg,
    # disagreement logged.
    from service.pack_size import QuantityFamily, canonicalise_pack

    pack = canonicalise_pack(
        name="DJEČJA HRANA ČOKOLINO TOFFEE 330G LINO PODRAVKA",
        quantity="3,03",
        unit="KOM",
        context="jadranka_trgovina",
    )
    assert pack.family is QuantityFamily.MASS
    assert pack.size == Decimal("0.33")
    assert pack.trusted is True
    assert pack.disagreement is True


def test_issue_examples_all_normalise():
    # The issue's own examples: "330 G", "1KG", "0,5 L", "10 kom".
    from service.pack_size import QuantityFamily, canonicalise_pack

    p = canonicalise_pack(name="ČOKOLINO 330 G", quantity=None, unit=None)
    assert (p.family, p.size, p.trusted) == (QuantityFamily.MASS, Decimal("0.33"), True)

    p = canonicalise_pack(name="KAVA 1KG", quantity=None, unit=None)
    assert (p.family, p.size, p.trusted) == (QuantityFamily.MASS, Decimal("1"), True)

    p = canonicalise_pack(name="MLEKO 0,5 L", quantity=None, unit=None)
    assert (p.family, p.size, p.trusted) == (
        QuantityFamily.VOLUME,
        Decimal("0.5"),
        True,
    )

    p = canonicalise_pack(name="JAJA 10 kom", quantity=None, unit=None)
    assert (p.family, p.size, p.trusted) == (QuantityFamily.PIECE, Decimal("10"), True)


def test_slash_pack_convention_is_piece_count():
    # "JAJA M 10/1" is a 10-piece pack (the crawl's convention, #222).
    # A model number ("SVJETLO 230/1") is outside the 2..99 bounds and
    # stays untrusted rather than become a quantity.
    from service.pack_size import QuantityFamily, canonicalise_pack

    p = canonicalise_pack(name="JAJA M 10/1", quantity="0,01", unit="kom")
    assert (p.family, p.size, p.trusted) == (QuantityFamily.PIECE, Decimal("10"), True)

    p = canonicalise_pack(name="SVJETLO 230/1", quantity=None, unit=None)
    assert p.trusted is False


def test_slash_pack_with_trailing_brand_words():
    # Live row (tommy, jaja zagreb): "JAJA M RAZRED 10/1 KOKA TOMCRO".
    # The trailing brand words must not be mistaken for a unit annotation
    # whose strip would delete the "/1" the pack fallback needs.
    from service.pack_size import QuantityFamily, canonicalise_pack

    p = canonicalise_pack(
        name="JAJA M RAZRED 10/1 KOKA TOMCRO", quantity=None, unit="kom"
    )
    assert (p.family, p.size, p.trusted) == (QuantityFamily.PIECE, Decimal("10"), True)


def test_disagreement_is_logged(caplog):
    # Name "MLEKO 1 L" (volume) vs quantity "2" with unit "kom" (piece):
    # disagreement, the name wins, and the disagreement is logged on the
    # "pack_size" logger with the context attached.
    import logging

    from service.pack_size import QuantityFamily, canonicalise_pack

    with caplog.at_level(logging.WARNING, logger="pack_size"):
        pack = canonicalise_pack(
            name="MLEKO 1 L", quantity="2", unit="kom", context="stridon"
        )
    assert pack.family is QuantityFamily.VOLUME
    assert pack.size == Decimal("1")
    assert pack.trusted is True
    assert pack.disagreement is True
    warnings = [r for r in caplog.records if r.name == "pack_size"]
    assert warnings, "disagreement must be logged"
    assert "stridon" in warnings[0].getMessage()
    assert "using the name" in warnings[0].getMessage()


def test_quantity_with_declared_unit_establishes_a_pack():
    from service.pack_size import QuantityFamily, canonicalise_pack

    mass = canonicalise_pack(name="TEST PROIZVOD", quantity="0,5", unit="kg")
    assert (mass.family, mass.size, mass.source) == (
        QuantityFamily.MASS,
        Decimal("0.5"),
        "quantity",
    )

    pieces = canonicalise_pack(name=None, quantity="2", unit="kom")
    assert (pieces.family, pieces.size) == (QuantityFamily.PIECE, Decimal(2))


def test_name_annotation_makes_a_bare_quantity_trusted():
    # "SOK (1 L)" with a bare quantity "2": the trailing "(1 L)"
    # annotation names the family the quantity is expressed in, so the
    # quantity 2 reads as 2 litres — trusted, from the name's evidence.
    from service.pack_size import QuantityFamily, canonicalise_pack

    p = canonicalise_pack(name="SOK (1 L)", quantity="2", unit=None)
    assert (p.family, p.size, p.trusted) == (QuantityFamily.VOLUME, Decimal("2"), True)
    assert p.source == "name+quantity"


def test_unknown_units_are_never_guessed():
    # Chains dump category-ish text into the unit column ("PAKIRANA HRANA
    # I PIĆE", "PZ", "bez") — unknown tokens are never guessed.
    from service.pack_size import canonicalise_pack

    p = canonicalise_pack(name="PAKIRANA HRANA I PIĆE", quantity="1", unit="PZ")
    assert p.trusted is False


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
        if "FROM cjena.v_store_town" in sql:
            assert args == (1,)
            return [{"store_id": 10}]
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
        if "AS town_has_mapping" in sql:
            assert args == ("zagreb",)
            return {"id": 1, "town_has_mapping": True}
        if "WHERE ean = $1" in sql:
            return self.product if args == (self.product["ean"],) else None
        return None

    async def fetchval(self, sql, *args):
        return None


PRODUCT = {
    "id": 8410,
    "ean": "3856020290245",  # the live čokolino EAN from the issue
    "brand": "LINO",
    "name": None,
    "quantity": None,
    "unit": None,  # products.unit is NULL on every row (measured)
}
CHAIN_ROWS = [{"id": 28, "code": "kaufland"}]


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


def _detail(client: TestClient):
    r = client.get(
        "/v2/products/3856020290245/", params={"date": CLAIM_DATE.isoformat()}
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_cokolino_label_is_per_kg_not_per_kom(client_factory):
    # THE issue case at kaufland: name "…Toffee 330g", quantity "0,330",
    # unit "KOM", price 5.49. Before: unit "kom", base_quantity wrong,
    # label "16,64 €/kom". After: unit "kg", base_quantity 0.33, and
    # unit_price_min = 5.49 / 0.33 (the issue's formula) — never a wrong
    # label. raw_unit keeps the crawled column verbatim.
    cp_rows = [
        {
            "id": 229282,
            "chain_id": 28,
            "product_id": 8410,
            "code": "20960150",
            "name": "Čokolino Zobene pahulj.mix Toffee 330g",
            "brand": "LINO",
            "category": None,
            "unit": "KOM",  # the sales unit column, verbatim from the crawl
            "quantity": "0,330",
        }
    ]
    db = FakeDB(
        product=PRODUCT,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(
                unit_price=Decimal("16.64"), regular=Decimal("5.49"), cp_id=229282
            ),
        ],
        chain_rows=CHAIN_ROWS,
    )
    body = _detail(client_factory(db))
    row = body["chains"][0]
    assert row["unit"] == "kg"
    assert row["raw_unit"] == "KOM"  # the crawled column, untouched
    assert row["base_quantity"] == pytest.approx(0.33)
    assert row["unit_price_min"] == pytest.approx(5.49 / 0.33)
    # The product-level pack travels with the canonical one.
    assert body["base_quantity"] == pytest.approx(0.33)
    assert body["unit"] == "kg"


def test_boso_case_label_is_per_kg(client_factory):
    # boso: name "HRANA LINO 330 g ČOK.TOFFEE", quantity "330 G", unit
    # "kg", price 5.99 — before, base_quantity published 330.0 (the raw
    # "330 G" number) labelled kg. After: 0.33 kg and €/kg.
    cp_rows = [
        {
            "id": 8411,
            "chain_id": 28,
            "product_id": 8410,
            "code": "490245",
            "name": "HRANA LINO 330 g ČOK.TOFFEE",
            "brand": "LINO",
            "category": None,
            "unit": "kg",
            "quantity": "330 G",
        }
    ]
    db = FakeDB(
        product=PRODUCT,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(
                unit_price=Decimal("18.15"), regular=Decimal("5.99"), cp_id=8411
            ),
        ],
        chain_rows=CHAIN_ROWS,
    )
    row = _detail(client_factory(db))["chains"][0]
    assert row["unit"] == "kg"
    assert row["base_quantity"] == pytest.approx(0.33)
    assert row["unit_price_min"] == pytest.approx(5.99 / 0.33)


def test_count_products_label_per_kom(client_factory):
    # "JAJA M 10/1": a 10-piece pack. The label is €/kom (count only, per
    # the issue) and unit_price_min = price / 10 pieces. This fixture's
    # chain is kaufland (retail): the #482/#173 name-first doctrine trusts
    # the name token, so the division stands and unit_price_min publishes.
    # (#801's placeholder fail-closed is scoped to the pivac supplier feed —
    # see _scale_unproven and tests/test_fix_801_scale.py — not retail.)
    cp_rows = [
        {
            "id": 1,
            "chain_id": 28,
            "product_id": 8410,
            "code": "SKU-1",
            "name": "JAJA M 10/1",
            "brand": None,
            "category": None,
            "unit": "kom",
            "quantity": "0,01",  # the crawler's per-piece fraction (#222)
        }
    ]
    db = FakeDB(
        product=PRODUCT,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(unit_price=None, regular=Decimal("4.50"), cp_id=1),
        ],
        chain_rows=CHAIN_ROWS,
    )
    row = _detail(client_factory(db))["chains"][0]
    assert row["unit"] == "kom"
    assert row["base_quantity"] == pytest.approx(10)
    assert row["unit_price_min"] == pytest.approx(0.45)


@pytest.mark.parametrize(
    "product_id,chain,overrides,expected_count,publishes_unit_price",
    [
        # cjena-hr #801 round 2 (PR #251): the pivac EGG family fails closed
        # whenever the scale is unproven. The #229 adapter normalizes the
        # per-piece egg rows to quantity "1" — the normalized marker states
        # no pack size, so price / 1 (or price / 10 off the name token) is
        # an unproven division: unit_price_min = null. A row proves its
        # scale only when the supplier row itself carries an independent
        # unit price agreeing with the division (the 60090 row below).
        ("60071", "pivac", {}, 1, False),  # JAJA M 10/1, €0.18 (normalized)
        ("60074", "pivac", {}, 1, False),  # JAJA M 30/1, €0.25 (normalized)
        ("60079", "pivac", {}, 1, False),  # JAJA M 10 komada*PIKO (normalized)
        ("60012", "pivac", {}, 1, False),  # JAJA M 10 KOM*PERFA (normalized)
        # real PIKO pack, €2.45: its own unit price 0.25 ≈ 2.45/10 proves
        # the scale, so the division stands.
        ("60090", "pivac", {}, 10, True),
        # real PIVAC pack, €2.64 — #801 (PR #251): the count/100 encoding
        # with no published unit price leaves the per-egg vs per-pack scale
        # unproven, so unit_price_min fails closed to null.
        ("60062", "pivac", {}, 20, False),
        # Bypass shapes from Luna's round-2 finding: a positive quantity
        # (or a fallback-tolerance unit price, junk quantity, pack unit)
        # must not slip past the fail-closed gate on a pivac egg row.
        ("60071", "pivac", {"unit_price": None}, 1, False),
        ("60071", "pivac", {"unit_price": Decimal("0.17")}, 10, False),
        ("60071", "pivac", {"quantity": "0,01"}, 1, False),
        ("60071", "pivac", {"quantity": "1 kg"}, 10, False),
        ("60071", "pivac", {"unit": "PAK"}, 10, False),
        # cjena-hr #801 round 3 (PR #251, Luna finding): a quantity ABOVE 1
        # states a tray count, not the price scale — the feed's price column
        # is the per-egg price, so price / 10 is the same unproven division.
        ("60071", "pivac", {"quantity": "10"}, 10, False),
        # Retail rows keep the #482/#173 name-first doctrine: the gate is
        # scoped to the pivac supplier feed's egg family only.
        ("60071", "kaufland", {}, 1, True),
        ("61898", "pivac", {"quantity": "1"}, 10, True),  # ZEWA 10-roll pack (non-egg)
    ],
)
def test_pivac_egg_card_245(
    client_factory,
    pivac_products,
    product_id,
    chain,
    overrides,
    expected_count,
    publishes_unit_price,
):
    item = pivac_products[product_id]
    product = {**PRODUCT, "ean": item.barcode}
    cp = {
        "id": 1,
        "chain_id": 28,
        "product_id": product["id"],
        "code": item.product_id,
        "name": item.product,
        "brand": None,
        "category": None,
        "unit": overrides.get("unit", item.unit),
        "quantity": overrides.get("quantity", item.quantity),
    }
    db = FakeDB(
        product=product,
        cp_rows=[cp],
        latest_rows=[
            _latest_row(
                unit_price=overrides.get("unit_price", item.unit_price),
                regular=item.price,
                cp_id=cp["id"],
            )
        ],
        chain_rows=[{"id": 28, "code": chain}],
    )
    response = client_factory(db).get(
        f"/v2/products/{item.barcode}/",
        params={"town": "zagreb", "date": CLAIM_DATE.isoformat()},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    row = body["chains"][0]
    assert row["quantity"] == cp["quantity"]
    assert row["unit"] == "kom"
    assert row["min_price"] == float(item.price)
    assert row["base_quantity"] == body["base_quantity"] == expected_count
    if publishes_unit_price:
        assert row["unit_price_min"] == pytest.approx(
            float(item.price) / expected_count
        )
    else:
        assert row["unit_price_min"] is None


def test_issue_801_ean_3859890611158_fails_closed_when_scale_unproven(
    client_factory, pivac_products
):
    # cjena-hr #801 round 2 (PR #251, Luna finding 2): the ACTUAL
    # post-crawler row for EAN 3859890611158 — pivac "JAJA M 10/1" after
    # the #229 adapter normalization: quantity "1", unit KOM, and no
    # published unit price (unit_price falls back to the price, 0.18 €).
    # The name says 10/1 but nothing proves whether 0.18 € is per-egg or
    # per-pack, so the headline publishes with unit_price_min = null —
    # never price / 1 (the misleading per-unit figure the old fixture
    # preserved) and never price / 10 (the fabricated per-egg division).
    item = pivac_products["60071"]
    assert item.barcode == "3859890611158"
    assert item.quantity == "1"  # the adapter's normalized per-piece marker
    assert item.unit == "KOM"
    assert item.unit_price == item.price  # the #45 per-piece fallback
    product = {**PRODUCT, "ean": item.barcode}
    cp = {
        "id": 1,
        "chain_id": 28,
        "product_id": product["id"],
        "code": item.product_id,
        "name": item.product,
        "brand": None,
        "category": None,
        "unit": item.unit,
        "quantity": item.quantity,
    }
    db = FakeDB(
        product=product,
        cp_rows=[cp],
        latest_rows=[
            _latest_row(unit_price=item.unit_price, regular=item.price, cp_id=cp["id"])
        ],
        chain_rows=[{"id": 28, "code": "pivac"}],
    )
    response = client_factory(db).get(
        f"/v2/products/{item.barcode}/",
        params={"town": "zagreb", "date": CLAIM_DATE.isoformat()},
    )
    assert response.status_code == 200, response.text
    row = response.json()["chains"][0]
    assert row["min_price"] == pytest.approx(0.18)
    assert row["unit_price_min"] is None


def test_explicit_piece_sales_unit_supplies_missing_pack_size(client_factory):
    cp_rows = [
        {
            "id": 1,
            "chain_id": 28,
            "product_id": 8410,
            "code": "SKU-2",
            "name": "TEST PROIZVOD",
            "brand": None,
            "category": None,
            "unit": "kom",
            "quantity": None,
        }
    ]
    db = FakeDB(
        product=PRODUCT,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(unit_price=Decimal("1.85"), regular=Decimal("1.85"), cp_id=1),
        ],
        chain_rows=CHAIN_ROWS,
    )
    row = _detail(client_factory(db))["chains"][0]
    assert row["unit"] == "kom"
    assert row["base_quantity"] == 1
    assert row["unit_price_min"] == 1.85


def test_untrusted_name_falls_back_to_45_gate(client_factory):
    # The stridon milk case from #45: the name carries no trusted size
    # token ("2.8%" is a fat percentage, "1/5" is not a pack), so the
    # canonical pack is untrusted — the #45 unit_price evidence gate
    # still proves the per-litre label. The #482 change must not break
    # it: unit "L", unit_price_min 2.25.
    cp_rows = [
        {
            "id": 100,
            "chain_id": 28,
            "product_id": 7,
            "code": "SKU-STRIDON-100",
            "name": "MLIJEKO ZBREGOV 2.8% 1/5 VINDIJA",
            "brand": "VINDIJA",
            "category": None,
            "unit": "kom",
            "quantity": "1 L",
        }
    ]
    product = dict(PRODUCT, id=7, ean="3850108020601")
    db = FakeDB(
        product=product,
        cp_rows=cp_rows,
        latest_rows=[
            _latest_row(unit_price=Decimal("2.25"), regular=Decimal("0.45")),
        ],
        chain_rows=CHAIN_ROWS,
    )
    r = client_factory(db).get(
        "/v2/products/3850108020601/", params={"date": CLAIM_DATE.isoformat()}
    )
    assert r.status_code == 200, r.text
    row = r.json()["chains"][0]
    assert row["unit"] == "L"
    assert row["unit_price_min"] == pytest.approx(2.25)
