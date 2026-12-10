"""RC3 refuter regressions for epic #266 (PR #270 canonical pack).

Two local refuters falsified two safety goals of head 9c68b54; every input
below is a refuter input, pinned at both levels:

Goal 1 — a priced piece-goods/kom row must ALWAYS end with a computed
unit_price_min (€/kom) when min_price > 0, never None:
  A: spar "POKLON VREĆICA SREĆA", quantity None, unit kom, €4.99 — a gift
     bag is piece goods but the sales-unit fallback excluded it, so the
     priced row published base_quantity None / unit_price_min None.
  B: unit kom + quantity "1,5 kg" + name "VLAGANE MARAMICE", €5.99 —
     contradictory evidence (declared piece unit vs mass quantity) fell
     through to an empty pack. The row is sold as one counted piece and
     the disagreement is flagged (pack_quantity_conflict), never dropped
     into a silent None.
  C: piece-goods name + quantity "0" (a published zero placeholder, which
     carries no quantity information) — same treatment as A.

Goal 2 — a case-format name on piece goods is a wholesale case:
  metro "PAMPERS 600*4 G", quantity None, unit kom, €24.00 — the case
     marker "600*4 G" was only tried when NOT piece goods, so the row fell
     through to the sales unit and published the FULL CASE PRICE (€24.00)
     as a retail-scale per-piece price. The marker is unambiguous
     regardless of is_piece_goods: 600 x 4 g = 2.4 kg, €/kg = 24/2.4 = 10,
     wholesale_case with the outer pack published.
  roto/gastro "12 x 0,5 L" style variants keep working on piece goods.

Fixture values are the refuter inputs verbatim. No database, no network,
no clock.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from service.pack_size import QuantityFamily, canonicalise_pack
from service.routers.v2 import _aggregate_chains


def _listing(name, quantity, unit, cp_id=1):
    return dict(
        id=cp_id,
        chain_id=1,
        code=str(cp_id),
        name=name,
        quantity=quantity,
        unit=unit,
        brand=None,
        category=None,
    )


def _price(price, cp_id=1):
    amount = Decimal(price)
    return dict(
        chain_product_id=cp_id,
        store_id=cp_id,
        price_date=dt.date(2026, 12, 8),
        eff_price=amount,
        regular_price=amount,
        special_price=None,
        unit_price=None,
    )


def _row(chain, name, quantity, unit, price):
    return _aggregate_chains(
        [_listing(name, quantity, unit)], [_price(price)], {1: chain}
    )[chain][0]


# ---------------------------------------------------------------------------
# Goal 1: a priced piece-goods row never ends with an empty pack
# ---------------------------------------------------------------------------


def test_refuter_a_priced_gift_bag_is_one_piece_per_kom():
    # Input A: is_piece_goods covers gift bags, but the sales-unit fallback
    # excluded _GIFT_BAG_RE rows — a €4.99 gift bag published no unit price.
    pack = canonicalise_pack(
        name="POKLON VREĆICA SREĆA", quantity=None, unit="kom", chain_code="spar"
    )
    assert pack.family is QuantityFamily.PIECE
    assert pack.size == Decimal(1)
    assert pack.trusted is True
    assert pack.disagreement is False

    row = _row("spar", "POKLON VREĆICA SREĆA", None, "kom", "4.99")
    assert row["base_quantity"] == 1
    assert row["unit"] == "kom"
    assert row["unit_price_min"] == pytest.approx(4.99)
    assert row["canonical_pack"]["evidence"] == "sales-unit"


def test_refuter_b_piece_unit_contradicted_by_mass_quantity_flags_conflict():
    # Input B: declared unit "kom" vs quantity "1,5 kg" on counted goods.
    # The honest projection: one counted sale unit (€/kom = €5.99) with the
    # disagreement flagged — never a silent None unit_price_min.
    pack = canonicalise_pack(
        name="VLAGANE MARAMICE", quantity="1,5 kg", unit="kom", chain_code="spar"
    )
    assert pack.family is QuantityFamily.PIECE
    assert pack.size == Decimal(1)
    assert pack.trusted is True
    assert pack.disagreement is True

    row = _row("spar", "VLAGANE MARAMICE", "1,5 kg", "kom", "5.99")
    assert row["base_quantity"] == 1
    assert row["unit"] == "kom"
    assert row["unit_price_min"] == pytest.approx(5.99)
    assert row["pack_quantity_conflict"] is True
    # The contradictory crawled quantity still travels with the row.
    assert row["quantity"] == "1,5 kg"


def test_refuter_c_zero_placeholder_quantity_is_still_one_piece():
    # Input C: a published zero carries no quantity information (the #222
    # measurement) — a priced piece-goods row with quantity "0" is one piece.
    pack = canonicalise_pack(name="VLAGANE MARAMICE", quantity="0", unit="kom")
    assert pack.family is QuantityFamily.PIECE
    assert pack.size == Decimal(1)
    assert pack.trusted is True
    assert pack.disagreement is False

    row = _row("spar", "VLAGANE MARAMICE", "0", "kom", "5.99")
    assert row["base_quantity"] == 1
    assert row["unit_price_min"] == pytest.approx(5.99)
    assert row["pack_quantity_conflict"] is False


def test_piece_goods_floor_does_not_fire_without_a_piece_sales_unit():
    # Guard: the floor is scoped to declared PIECE sales units — an unknown
    # unit on piece goods still fails closed (#482: unknown tokens never
    # guessed); the floor never fabricates a counted pack from other
    # evidence.
    p = canonicalise_pack(name="VLAGANE MARAMICE", quantity=None, unit="PZ")
    assert p.trusted is False

    p = canonicalise_pack(name="VLAGANE MARAMICE", quantity=None, unit=None)
    assert p.trusted is False


# ---------------------------------------------------------------------------
# Goal 2: case-format names on piece goods are wholesale cases
# ---------------------------------------------------------------------------


def test_refuter_pampers_case_marker_wins_over_piece_sales_unit():
    # The refuter input: metro, unit kom, no quantity, €24.00 for a case of
    # 600 x 4 g sachets. Before: base_quantity 1 and unit_price_min 24.00 —
    # the full case price published as a retail-scale per-piece price.
    pack = canonicalise_pack(
        name="PAMPERS 600*4 G", quantity=None, unit="kom", chain_code="metro"
    )
    assert pack.family is QuantityFamily.MASS
    assert pack.size == Decimal("2.4")
    assert pack.pack_count == 600
    assert pack.inner_quantity == Decimal("0.004")
    assert pack.wholesale_case is True

    row = _row("metro", "PAMPERS 600*4 G", None, "kom", "24.00")
    assert row["base_quantity"] == pytest.approx(2.4)
    assert row["unit"] == "kg"
    # 24.00 / 2.4 = 10.00 €/kg — never the full case price as the unit price.
    assert row["unit_price_min"] == pytest.approx(10.0)
    assert row["unit_price_min"] != row["min_price"]
    assert row["wholesale_case"] is True
    assert row["outer_pack_count"] == 600
    assert row["inner_pack_quantity"] == pytest.approx(0.004)


def test_refuter_roto_case_format_on_piece_goods_stays_a_case():
    # The "12 x 0,5 L" roto/gastro style on counted goods: 12 x 0.5 L = 6 L,
    # the unit price divides by the full case, and the wholesale flag holds.
    pack = canonicalise_pack(
        name="MARAMICE 12 x 0,5 L", quantity=None, unit="kom", chain_code="roto"
    )
    assert pack.family is QuantityFamily.VOLUME
    assert pack.size == Decimal(6)
    assert pack.pack_count == 12
    assert pack.wholesale_case is True

    row = _row("roto", "MARAMICE 12 x 0,5 L", None, "kom", "12.00")
    assert row["base_quantity"] == pytest.approx(6)
    assert row["unit"] == "L"
    assert row["unit_price_min"] == pytest.approx(2.0)
    assert row["wholesale_case"] is True
    assert row["outer_pack_count"] == 12


def test_refuter_gastro_case_format_on_piece_goods_stays_a_case():
    # A gastro title on a non-wholesale chain is a wholesale channel too.
    row = _row("spar", "TABLETE 6 x 330 ml GASTRO", None, "kom", "9.00")
    assert row["base_quantity"] == pytest.approx(1.98)
    assert row["unit"] == "L"
    assert row["unit_price_min"] == pytest.approx(9.00 / 1.98)
    assert row["wholesale_case"] is True


def test_piece_multipack_count_convention_untouched_by_the_case_marker():
    # Guard: "3X60" (no measured unit) stays the piece-multipack reading —
    # the case marker needs a unit alias, and the multipack convention is
    # checked first (#266 golden "Pampers Aqua 3×60" -> 180 kom).
    pack = canonicalise_pack(
        name="Pampers Aqua 3×60", quantity=None, unit="kom", chain_code="lidl"
    )
    assert pack.family is QuantityFamily.PIECE
    assert pack.size == Decimal(180)
    assert pack.wholesale_case is False
