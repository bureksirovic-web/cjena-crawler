"""Regression tests for cjena-hr #610 (S2).

The bug, per the issue's evidence: `canonicalise_pack` (service/pack_size.py)
returns `trusted=False` whenever a product NAME carries no size token
("BANANA", "JABUKA", "KRUH BIJELI"). `_aggregate_chains` then fell through to
the #45 evidence gate, and `_unit_price_base_unit` returns None when the
published unit is ALREADY in the head quantity's family ("already published
in the right family"). The caller treated that None as a gate failure and
wiped `unit_price_min` to None — so weighable produce sold per kg lost its
€/kg even though the chain published a clean unit price.

The fix (service/routers/v2.py, `_aggregate_chains`): distinguish "already in
the right family" (keep the minimum POSITIVE crawled unit_price) from "gate
failed" (unit_price_min stays None — fail closed, #482 semantics).

These tests call `_aggregate_chains` directly (pure function, no DB, no
network, no clock). Fixture values are SYNTHETIC; the unit/quantity shapes
follow the issue's evidence (size-less names, per-kg produce rows).
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

CHECK_DATE = dt.date(2026, 12, 7)  # synthetic, pinned


def _cp(name: str, unit: str, quantity: str, *, cp_id: int = 1, chain_id: int = 1):
    return {
        "id": cp_id,
        "chain_id": chain_id,
        "product_id": 10,
        "code": f"CODE-{cp_id}",
        "name": name,
        "brand": None,
        "category": None,
        "unit": unit,
        "quantity": quantity,
    }


def _row(unit_price, regular: str, *, cp_id: int = 1, store_id: int = 1):
    """One latest-price row shaped like _LATEST_PRICES_SQL output."""
    return {
        "chain_product_id": cp_id,
        "store_id": store_id,
        "price_date": CHECK_DATE,
        "eff_price": Decimal(regular),
        "regular_price": Decimal(regular),
        "special_price": None,
        "unit_price": Decimal(unit_price) if unit_price is not None else None,
        "anchor_price": None,
        "anchor_price_date": None,
        "special_sale_type": None,
        "best_price_30": None,
    }


def _chain_rows(name: str, unit: str, quantity: str, rows):
    from service.routers.v2 import _aggregate_chains

    cp = _cp(name, unit, quantity)
    out = _aggregate_chains([cp], rows, {1: "agg610"})
    assert "agg610" in out
    assert len(out["agg610"]) == 1
    return out["agg610"][0]


# ---------------------------------------------------------------------------
# The premise the issue cites: size-less names are untrusted (#482)
# ---------------------------------------------------------------------------


def test_size_less_name_is_untrusted():
    from service.pack_size import canonicalise_pack

    # "BANANA" with a per-kg quantity: the NAME carries no size token, so
    # the canonical pack is untrusted (pack_size.py step 5 — the quantity
    # string alone is never trusted evidence).
    assert canonicalise_pack(name="BANANA", quantity="1 KG", unit="kg").trusted is False
    assert (
        canonicalise_pack(name="JABUKA", quantity="0,5 KG", unit="kg").trusted is False
    )
    assert (
        canonicalise_pack(name="KRUH BIJELI", quantity="1 L", unit="kom").trusted
        is False
    )
    # A name WITH a size token is still trusted (unchanged #482 behaviour).
    assert (
        canonicalise_pack(name="BANANA 1 KG", quantity="1 KG", unit="kg").trusted
        is True
    )


# ---------------------------------------------------------------------------
# The fix: right family -> the valid unit_price_min survives
# ---------------------------------------------------------------------------


def test_size_less_produce_in_mass_family_keeps_unit_price_min():
    # THE bug: "BANANA" sold per kg, name has no size token, the chain
    # publishes unit_price == price (its per-kg price). Before #610 this was
    # wiped to None; it must now survive, with the unit unchanged ("kg").
    row = _chain_rows("BANANA", "kg", "1 KG", [_row(unit_price="1.89", regular="1.89")])
    assert row["unit"] == "kg"
    assert row["unit_price_min"] == 1.89
    assert row["min_price"] == 1.89


def test_size_less_produce_volume_family_keeps_unit_price_min():
    row = _chain_rows("JABUKA", "L", "1 L", [_row(unit_price="2.99", regular="2.99")])
    assert row["unit"] == "L"
    assert row["unit_price_min"] == 2.99


def test_keeps_minimum_across_stores():
    # min-of-mins over the chain's stores: the smallest positive unit_price
    # survives, not the first row's.
    row = _chain_rows(
        "BANANA",
        "kg",
        "1 KG",
        [
            _row(unit_price="2.10", regular="2.10", store_id=1),
            _row(unit_price="1.59", regular="1.59", store_id=2),
            _row(unit_price="1.89", regular="1.89", store_id=3),
        ],
    )
    assert row["unit_price_min"] == 1.59


def test_zero_unit_price_not_preserved():
    # A published 0 is "no unit price", not a price (#45 gate semantics):
    # the positive-value guard still publishes None.
    row = _chain_rows("BANANA", "kg", "1 KG", [_row(unit_price="0", regular="1.89")])
    assert row["unit_price_min"] is None
    assert row["unit"] == "kg"


# ---------------------------------------------------------------------------
# The guard must NOT over-preserve: genuine ambiguity still fails closed
# ---------------------------------------------------------------------------


def test_ambiguous_size_less_name_still_publishes_no_unit_price():
    # "KRUH BIJELI": size-less name, unit "kom" but quantity "1 L" — the
    # families differ, and unit_price == regular_price is the crawler's
    # per-piece fallback, so the #45 row check fails closed. unit_price_min
    # stays None (trusted=False path preserved).
    row = _chain_rows(
        "KRUH BIJELI", "kom", "1 L", [_row(unit_price="0.99", regular="0.99")]
    )
    assert row["unit"] == "kom"
    assert row["unit_price_min"] is None


def test_unknown_quantity_token_still_publishes_no_unit_price():
    # Quantity token unknown -> family not determinable -> the gate cannot
    # prove anything -> None (unchanged).
    row = _chain_rows(
        "BANANA", "kom", "1 pak", [_row(unit_price="1.89", regular="1.89")]
    )
    assert row["unit_price_min"] is None


def test_cross_family_relabel_unaffected():
    # The #45 milk case (cross-family relabel) must behave exactly as before
    # the #610 guard: unit "kom" + quantity "1 L" + per-litre unit_price
    # 2.25 (= 0.45 / 0.2) relabels to "L" with unit_price_min 2.25.
    row = _chain_rows(
        "MLIJEKO ZBREGOV 2.8% 1/5 VINDIJA",
        "kom",
        "1 L",
        [_row(unit_price="2.25", regular="0.45")],
    )
    assert row["unit"] == "L"
    assert row["unit_price_min"] == 2.25


def test_no_unit_price_rows_keep_previous_behaviour():
    # Rows without any unit_price: unit_price_min stays None (unchanged).
    row = _chain_rows("BANANA", "kg", "1 KG", [_row(unit_price=None, regular="1.89")])
    assert row["unit"] == "kg"
    assert row["unit_price_min"] is None
