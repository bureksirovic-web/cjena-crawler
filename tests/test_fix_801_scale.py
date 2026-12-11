"""Regression tests for cjena-hr #801 (crawler-side, fail-closed scale gate).

#801 (S2): egg "JAJA M 10/1" (EAN 3859890611158, pivac) showed 0,18 € beside
2,45 € (Tommy, per-pack). The backend `_aggregate_chains` computed
unit_price_min = 0.18 / 10 = 0.018 — ASSERTING the 0,18 € is the pack price.
Per the 2026-12-09 diagnosis (fix-801-price-scale-report.md) that premise is
wrong for pivac "10/1"-style rows: pivac publishes no CIJENA_ZA_JEDINICU_MJERE
(the crawler falls unit_price back to price — the #45 per-piece signature) and
its NETO_KOLIČINA is a placeholder fraction ("0,01"), so 0,18 € is the
PER-EGG price (pack ≈ 1,80 €) and the division fabricates 0,018 €/kom.

The fix fails CLOSED: when no independent unit price proves the price scale
and the retailer's own quantity column is a placeholder (#222 shape) or
contradicted the name-derived pack, `_aggregate_chains` publishes the headline
min_price with unit_price_min = null — never a fabricated per-unit
normalisation, and never a multiplied-up pack total (that invents a price and
ripples into basket totals).

All `_aggregate_chains` calls below are PURE — no database, no network. The
import is deferred to a fixture for the same reason as tests/test_jaja_parse_222.py
(the module-level rate limiter must not be built during collection).
"""

import datetime as dt
from decimal import Decimal

import pytest


@pytest.fixture(scope="module")
def aggregate():
    from service.routers.v2 import _aggregate_chains

    return _aggregate_chains


def _cp(cp_id: int, name: str, quantity, unit: str, code: str | None = None):
    return {
        "id": cp_id,
        "chain_id": 1,
        "product_id": 1,
        "name": name,
        "brand": None,
        "category": None,
        "quantity": quantity,
        "unit": unit,
        "code": code or str(cp_id),
    }


def _row(cp_id: int, price: str, unit_price=None, store_id: int = 1):
    """One store's latest-price row; unit_price None or equal to the price
    reproduces the crawler's per-piece fallback (no published unit price)."""
    p = Decimal(price)
    return {
        "chain_product_id": cp_id,
        "store_id": store_id,
        "price_date": dt.date(2026, 12, 9),
        "eff_price": p,
        "regular_price": p,
        "special_price": None,
        "unit_price": Decimal(unit_price) if unit_price is not None else p,
        "anchor_price": None,
        "anchor_price_date": None,
        "special_sale_type": None,
        "best_price_30": None,
    }


def _run(aggregate, cp, row):
    out = aggregate([cp], [row], {1: "pivac"})
    return out["pivac"][0]


# ---------------------------------------------------------------------------
# #801 — the pivac egg family fails closed
# ---------------------------------------------------------------------------


def test_piece_sold_pivac_row_fails_closed_without_proof(aggregate):
    # The #229-normalised shape: quantity "1" (the adapter's per-piece
    # marker), no published unit price (unit_price falls back to the
    # price). cjena-hr #801 round 2 (PR #251, Luna finding 1): the
    # normalised "1" states NO pack size — publishing price / 1 would
    # preserve the misleading per-unit figure the issue is about (and
    # price / 10 off the name token the pre-fix fabrication). The egg
    # family fails closed unless a supplier row's own unit price proves
    # the scale; with only the fallback signature, unit_price_min = null.
    cp = _cp(60071, "JAJA M 10/1", "1", "KOM")
    row = _run(aggregate, cp, _row(60071, "0.18"))
    assert row["min_price"] == pytest.approx(0.18)
    assert row["base_quantity"] == pytest.approx(1)
    assert row["unit"] == "kom"
    assert row["unit_price_min"] is None


def test_raw_placeholder_pivac_row_fails_closed(aggregate):
    # The pre-#229 / raw source shape: NETO_KOLIČINA "0,01" verbatim — a
    # placeholder fraction, not a size. Canonicalisation still resolves
    # the row to base_quantity 1 (the legacy per-piece identity), but
    # cjena-hr #801 round 2 (PR #251) extends the fail-closed rule to the
    # egg family BEFORE the identity exemption: the fraction states no
    # scale, so unit_price_min = null — no identity division, no
    # fabricated per-egg division.
    cp = _cp(60071, "JAJA M 10/1", "0,01", "KOM")
    row = _run(aggregate, cp, _row(60071, "0.18"))
    assert row["min_price"] == pytest.approx(0.18)
    assert row["base_quantity"] == pytest.approx(1)
    assert row["unit_price_min"] is None


def test_pack_row_with_count_over_100_neto_publishes_no_unit_price(aggregate):
    # "JAJA 10 komada*PIVAC" at 1,58 (NETO 0,1 = count/100): the encoding is
    # not a direct pack size and no unit price is published, so the per-egg
    # vs per-pack scale is unproven — fail closed like the rest of the family.
    # (The realistic reading is the pack one, 0,158 €/egg — but "realistic"
    # is not proof; the owner scale decision decides what gets published.)
    cp = _cp(60076, "JAJA 10 komada*PIVAC", "0,1", "KOM")
    row = _run(aggregate, cp, _row(60076, "1.58"))
    assert row["min_price"] == pytest.approx(1.58)
    assert row["base_quantity"] == pytest.approx(10)
    assert row["unit_price_min"] is None


# ---------------------------------------------------------------------------
# The gate must NOT fire where the scale is proven or uncontradicted
# ---------------------------------------------------------------------------


def test_quantity_above_one_on_pivac_egg_fails_closed_without_proof(aggregate):
    # cjena-hr #801 round 3 (PR #251, Luna finding): a quantity ABOVE 1 does
    # not prove the scale either. The pivac egg feed's price column is the
    # PER-EGG price (#45 fallback signature: unit_price falls back to the
    # price) and its NETO column is the placeholder encoding; a quantity of
    # 10 states a tray COUNT, not that the price covers the tray. price / 10
    # would fabricate the per-egg division just like price / 1 did — the two
    # readings ("10 eggs for 2.45 €" vs "2.45 € per egg") are indistinguishable
    # from the row alone. The tray notation proves the pack SIZE, never the
    # price SCALE: only the supplier row's own independent unit price proving
    # the division (the 60090 pattern, 0.25 ~= 2.45/10) proves it. So EVERY
    # pivac egg row fails closed unless such proof exists — quantity value
    # included, excluded, missing or agreeing with the name.
    cp = _cp(1, "JAJA M 10 komada*XYZ", "10", "KOM")
    row = _run(aggregate, cp, _row(1, "2.45"))
    assert row["min_price"] == pytest.approx(2.45)
    assert row["base_quantity"] == pytest.approx(10)
    assert row["unit_price_min"] is None


def test_missing_quantity_on_non_egg_row_keeps_name_first(aggregate):
    # The #482 name-first doctrine survives for rows WITHOUT egg tray
    # notation: a MISSING quantity is not a placeholder, the name alone is
    # trusted evidence, and the division proceeds (round-3 boundary: the
    # strict proof requirement is scoped to the pivac EGG family only).
    cp = _cp(1, "SPAGHETTE 3 KOM", None, "KOM")
    row = _run(aggregate, cp, _row(1, "4.50"))
    assert row["base_quantity"] == pytest.approx(3)
    assert row["unit_price_min"] == pytest.approx(1.5)


def test_independent_unit_price_agreeing_proves_scale(aggregate):
    # The chain publishes its own unit price (0,45 ≠ the 4,50 price — not the
    # fallback signature) and it AGREES with the division (4,50 / 10): the
    # retailer's own number proves the scale, the division stands even though
    # the quantity column contradicted the name.
    cp = _cp(1, "JAJA M 10/1", "1", "KOM")
    row = _run(aggregate, cp, _row(1, "4.50", unit_price="0.45"))
    assert row["unit_price_min"] == pytest.approx(0.45)


def test_independent_unit_price_contradicting_fails_closed(aggregate):
    # An independent unit price that agrees with NOTHING (neither the price
    # nor the division) contradicts the row: fail closed, never pick a side.
    cp = _cp(1, "JAJA M 10/1", "1", "KOM")
    row = _run(aggregate, cp, _row(1, "1.80", unit_price="0.90"))
    assert row["min_price"] == pytest.approx(1.80)
    assert row["unit_price_min"] is None


def test_other_store_unit_price_cannot_prove_cheapest_row_scale(aggregate):
    # Luna review FIX on PR #251 (#801 round 2): the scale proof is tied to
    # the row that SUPPLIED min_price. Store 1 is the cheapest row (0,18 €)
    # and publishes no unit price (per-piece fallback); store 2's row
    # (1,80 €) publishes an independent unit price 0,018 that matches
    # 0,18 / 10. Store 2's unit price says nothing about how store 1 prices
    # the row (store 1 may be per-egg while store 2 is per-pack), so it
    # must NOT prove or alter the cheapest row's scale. The cheapest row
    # resolves to base_quantity 1 (the normalised per-piece marker), and
    # the #801 round-2 egg rule fails it closed: unit_price_min = null —
    # store 2's 0,018 cannot leak into it, and neither can the identity
    # division that would preserve store 1's misleading per-unit figure.
    cp = _cp(60071, "JAJA M 10/1", "1", "KOM")
    rows = [
        _row(60071, "0.18", store_id=1),
        _row(60071, "1.80", unit_price="0.018", store_id=2),
    ]
    out = aggregate([cp], rows, {1: "pivac"})
    row = out["pivac"][0]
    assert row["min_price"] == pytest.approx(0.18)
    assert row["base_quantity"] == pytest.approx(1)
    assert row["unit_price_min"] is None


def test_supplier_row_own_unit_price_still_proves_scale(aggregate):
    # Positive control for the tie: when the row that supplied min_price
    # itself carries the matching independent unit price, the proof stands
    # even though other rows exist (their unit prices are irrelevant).
    cp = _cp(1, "JAJA M 10/1", "1", "KOM")
    rows = [
        _row(1, "4.50", unit_price="0.45", store_id=1),
        _row(1, "5.20", store_id=2),
    ]
    out = aggregate([cp], rows, {1: "pivac"})
    row = out["pivac"][0]
    assert row["min_price"] == pytest.approx(4.50)
    assert row["unit_price_min"] == pytest.approx(0.45)


def test_missing_quantity_on_pivac_egg_fails_closed(aggregate):
    # Round-3 extension of the strict proof requirement: even a MISSING
    # quantity fails an egg row closed. The name's tray notation states the
    # pack size but not the price scale (the feed prices eggs per piece), so
    # price / 10 off the name token is the same unproven division as before.
    # (The #801 family always publishes a NETO value, so this shape is
    # hypothetical; the doctrine for NON-egg rows is pinned by
    # test_missing_quantity_on_non_egg_row_keeps_name_first above.)
    cp = _cp(1, "JAJA M 10/1", None, "KOM")
    row = _run(aggregate, cp, _row(1, "4.50"))
    assert row["base_quantity"] == pytest.approx(10)
    assert row["unit_price_min"] is None


def test_mass_fractions_are_not_placeholders(aggregate):
    # Weight/volume fractions are real (0,005 kg spice sales are measured):
    # the placeholder gate is kom-only, so a mass row keeps its normalisation.
    cp = _cp(2, "ČOKOLINO 330 G", "0,33", "KG")
    row = _run(aggregate, cp, _row(2, "2.00"))
    assert row["unit"] == "kg"
    assert row["base_quantity"] == pytest.approx(0.33)
    assert row["unit_price_min"] == pytest.approx(2.0 / 0.33)


def test_metro_case_rows_survive_the_gate(aggregate):
    # cjena-crawler #217: the retailer quantity string ("10 L") is the
    # authoritative source (source == "quantity"), not a placeholder — the
    # case rows keep unit_price_min = min_price / size even with the
    # unit_price == price fallback signature.
    cp = {
        "id": 901,
        "chain_id": 31,
        "product_id": 901,
        "name": "1L TENA SUNCOKRETOVO ULJE",
        "brand": None,
        "category": None,
        "quantity": "10 L",
        "unit": "L",
        "code": "184724",
    }
    out = aggregate([cp], [_row(901, "15.75")], {31: "metro"})
    row = out["metro"][0]
    assert row["unit"] == "L"
    assert row["base_quantity"] == pytest.approx(10)
    assert row["unit_price_min"] == pytest.approx(1.575)
