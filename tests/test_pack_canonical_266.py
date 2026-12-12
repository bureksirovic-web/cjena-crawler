"""Price and pack must describe the same offer (#266)."""

import datetime as dt
from decimal import Decimal

import pytest

from service.pack_size import canonicalise_pack
from service.routers.v2 import _aggregate_chains

# cjena-hr #801 round 2 (PR #251): the pivac supplier feed's EGG family fails
# closed (unit_price_min = null) when no supplier row's own unit price proves
# the price scale. These golden rows carry the documented placeholder shape
# (the #229-normalized "1" marker, or a NETO fraction) with no independent
# unit price, so the golden's price / base division is superseded for them.
# The proven "JAJA M 10 komada*PIKO/pak" row (own unit price 0.25 ≈ 2.45/10)
# still divides and is NOT listed here.
_EGG_FAILS_CLOSED = {
    ("pivac", "JAJA M 10/1"),
    ("pivac", "JAJA M 10 komada*PIKO"),
    ("pivac", "JAJA M 10 KOM*PERFA"),
    ("pivac", "JAJA M 30/1"),
}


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


def _price(price, unit_price=None, cp_id=1):
    amount = Decimal(price)
    return dict(
        chain_product_id=cp_id,
        store_id=cp_id,
        price_date=dt.date(2026, 12, 8),
        eff_price=amount,
        regular_price=amount,
        special_price=None,
        unit_price=Decimal(unit_price) if unit_price else None,
    )


@pytest.mark.parametrize(
    "chain,name,quantity,unit,price,up,base,unit_base,wholesale",
    [
        ("pivac", "JAJA M 10/1", "1", "KOM", "0.18", None, 1, "kom", False),
        (
            "pivac",
            "JAJA M 10 komada*PIKO",
            "0,07",
            "KOM",
            "0.18",
            "0.18",
            1,
            "kom",
            False,
        ),
        ("pivac", "JAJA M 10 KOM*PERFA", "0,07", "KOM", "0.17", None, 1, "kom", False),
        ("pivac", "JAJA M 30/1", "0,07", "KOM", "0.25", None, 1, "kom", False),
        (
            "pivac",
            "JAJA M 10 komada*PIKO/pak",
            "0,7",
            "PAK",
            "2.45",
            "0.25",
            10,
            "kom",
            False,
        ),
        (
            "konzum",
            "JAJA K PLUS M 10/1 GASTRO",
            "1.00 ko",
            "kom",
            "0.14",
            "0.14",
            1,
            "kom",
            False,
        ),
        (
            "konzum",
            "JAJA K PLUS M 10/1 GASTRO",
            "0,2",
            "kom",
            "0.14",
            "0.14",
            10,
            "kom",
            False,
        ),
        (
            "metro",
            "10/1 ARO JAJA A KL M",
            "11340 G",
            "kom",
            "44.04",
            None,
            11.34,
            "kg",
            True,
        ),
        (
            "metro",
            "10/1 ARO JAJA A KL L",
            "13140 G",
            "kom",
            "46.49",
            None,
            13.14,
            "kg",
            True,
        ),
        (
            "metro",
            "30/1 ARO JAJA A KL M",
            "11340 G",
            "kom",
            "39.00",
            None,
            11.34,
            "kg",
            True,
        ),
        ("roto", "Sol 2 g 1000/1 (15)", "2 G", "g", "9.78", "4890", 2, "kg", True),
        ("metro", "ULJE 1 L", "15 L", "L", "25.04", None, 15, "l", True),
        (
            "konzum",
            "Dukat 6 × 1 L",
            "5.988235294117647 L",
            "L",
            "5.09",
            None,
            6,
            "l",
            False,
        ),
        ("dukat", "Dukat 8 × 1 L", "1 L", "L", "5.99", None, 8, "l", False),
        ("lidl", "Milkland 1 L", "1,03", "l (1 L)", "0.39", None, 1, "l", False),
        ("kaufland", "Rosa 1 L", "1.031 L", "L", "0.75", None, 1, "l", False),
        ("kaufland", "Ecover 1 L", "1.1 L", "L", "9.59", None, 1, "l", False),
        ("konzum", "Ariel 2 L", "2.25 L", "L", "13.99", None, 2, "l", False),
        ("konzum", "Ledo grašak 2,5 kg", "1 KG", "kg", "3.30", None, 2.5, "kg", False),
        ("konzum", "Belje brašno 25 kg", "1 KG", "kg", "18", None, 25, "kg", False),
        (
            "studenac",
            "Brašno oštro 1/1 Ultra",
            "1 KG",
            "kg",
            "0.65",
            None,
            1,
            "kg",
            False,
        ),
        ("studenac", "Mlijeko 1 L", None, "kom", "0.66", None, 1, "l", False),
        (
            "inovine",
            "Dukat 2.8% vitamin D 200 mL",
            "1 KOM",
            "kom",
            "0.62",
            None,
            0.2,
            "l",
            False,
        ),
        (
            "spar",
            "Kava barcaffe &go 1 kg",
            "2 G",
            "kg",
            "39.99",
            "19995",
            1,
            "kg",
            False,
        ),
        (
            "konzum",
            "Cortado 16/1 3PACK",
            "0.3024 KG",
            "kg",
            "12.87",
            None,
            0.3024,
            "kg",
            False,
        ),
        (
            "konzum",
            "Franck 16.5 g",
            "408 KOM",
            "kom",
            "0.39",
            None,
            0.0165,
            "kg",
            False,
        ),
        ("spar", "Franck čaj 50 g", "2.5 G", "g", "3.25", None, 0.05, "kg", False),
        (
            "spar",
            "Kiselo mlijeko 200 g",
            "1 KOM",
            "kom",
            "0.65",
            None,
            0.2,
            "kg",
            False,
        ),
        ("lidl", "Suncokretovo ulje 1 L", "20 G", "g", "1.29", None, 1, "l", False),
        ("lidl", "Pampers Aqua 3×60", None, "kom", "5.99", None, 180, "kom", False),
        ("mueller", "Violeta 16 kom", None, "kom", "3.45", None, 16, "kom", False),
        ("spar", "Kruh", None, "KOM", "0.99", None, 1, "kom", False),
        # RC3-T1 (#283): the retail N/1 multiplies the measured name size.
        (
            "plodine",
            "PIVO OŽUJSKO 0,5 L 6/1",
            None,
            "kom",
            "6.99",
            None,
            3.0,
            "l",
            False,
        ),
    ],
)
def test_chain_pack_goldens(
    chain, name, quantity, unit, price, up, base, unit_base, wholesale
):
    row = _aggregate_chains(
        [_listing(name, quantity, unit)], [_price(price, up)], {1: chain}
    )[chain][0]

    assert row["base_quantity"] == pytest.approx(base)
    if (chain, name) in _EGG_FAILS_CLOSED:
        # #801 round 2: unproven pivac egg scale fails closed to null.
        assert row["unit_price_min"] is None
    else:
        assert row["unit_price_min"] == pytest.approx(float(price) / base)
    pack = row["canonical_pack"]
    assert pack["unit_base"] == unit_base
    assert pack["pack_count"] * pack["inner_quantity"] == pytest.approx(base)
    assert pack["evidence"]
    assert row["wholesale_case"] is wholesale
    if chain == "roto":
        assert (pack["pack_count"], pack["inner_quantity"]) == (1000, 0.002)


def test_retail_slash_multiplier_conflicts_only_on_unreadable_quantity():
    # RC3-T1 (#283): the retail "N/1" convention multiplies the measured
    # name size and flags pack_quantity_conflict only when a feed quantity
    # is present but unreadable (Astra amendment). An absent quantity and a
    # readable, non-contradicting one both leave the conflict flag off.
    plodine = _aggregate_chains(
        [_listing("PIVO OŽUJSKO 0,5 L 6/1", None, "kom")],
        [_price("6.99")],
        {1: "plodine"},
    )["plodine"][0]
    assert plodine["canonical_pack"]["pack_count"] == 6
    assert plodine["canonical_pack"]["inner_quantity"] == pytest.approx(0.5)
    assert plodine["canonical_pack"]["evidence"] == "name-slash"
    assert plodine["wholesale_case"] is False
    assert plodine["pack_quantity_conflict"] is False

    konzum = _aggregate_chains(
        [_listing("JAJA K PLUS M 10/1 GASTRO", "0,2", "kom")],
        [_price("0.14", "0.14")],
        {1: "konzum"},
    )["konzum"][0]
    assert konzum["pack_quantity_conflict"] is True
    assert konzum["canonical_pack"]["evidence"] == "name-slash"
    assert konzum["canonical_pack"]["inner_quantity"] == pytest.approx(10)


def test_cheapest_listing_supplies_the_pack_even_with_a_longer_alias():
    row = _aggregate_chains(
        [
            _listing("Mlijeko 1 L", "1 L", "L"),
            _listing("Mlijeko 6 × 1 L GASTRO", "6 L", "L", 2),
        ],
        [_price("0.90"), _price("5.99", cp_id=2)],
        {1: "konzum"},
    )["konzum"][0]

    assert row["code"] == "1"
    assert row["base_quantity"] == 1
    assert row["unit_price_min"] == 0.90


def test_zero_placeholder_does_not_win_minimum():
    row = _aggregate_chains(
        [_listing("Mlijeko 1 L", "1 L", "L")],
        [_price("0"), {**_price("0.90"), "store_id": 2}],
        {1: "konzum"},
    )["konzum"][0]
    assert row["min_price"] == row["unit_price_min"] == 0.90


def test_pack_arithmetic_over_price_count_and_inner_size_grid():
    for count in (1, 2, 6, 12, 180, 1000):
        for grams in (1, 2, 20, 200):
            for cents in (1, 17, 99, 1234, 19599):
                price = Decimal(cents) / 100
                row = _aggregate_chains(
                    [_listing(f"Sol {count} × {grams} g", None, "g")],
                    [_price(str(price))],
                    {1: "roto"},
                )["roto"][0]
                assert row["base_quantity"] == pytest.approx(count * grams / 1000)
                assert row["unit_price_min"] * row["base_quantity"] == pytest.approx(
                    float(price), rel=0.01
                )


def test_listing_without_count_uses_measured_count_from_its_ean():
    row = _aggregate_chains(
        [_listing("Vlažne maramice 99% vode", None, "bez (1 kom.)")],
        [_price("5.99", "5.99")],
        {1: "lidl"},
        product_name="PAMPERS VLAŽNE MARAMICE 99% VODA 3X60 K. 180 K.",
    )["lidl"][0]

    assert row["canonical_pack"] == {
        "pack_count": 3,
        "inner_quantity": 60,
        "unit_base": "kom",
        "evidence": "product-name",
    }
    assert row["base_quantity"] == 180
    assert row["unit_price_min"] == pytest.approx(5.99 / 180)
    assert not row["wholesale_case"]


def test_a_sales_unit_does_not_override_an_explicit_named_multipack():
    row = _aggregate_chains(
        [_listing("VL MARAMICE PAMPERS 99% WATER 3X60", "1.00 ko", "ko")],
        [_price("5.19", "5.19")],
        {1: "konzum"},
    )["konzum"][0]

    assert row["base_quantity"] == 180
    assert row["unit_price_min"] == pytest.approx(5.19 / 180)


def test_literal_quantity_takes_precedence_over_the_slash_convention():
    row = _aggregate_chains(
        [_listing("JAJA 10/1", "12 KOM", "KOM")],
        [_price("2.40")],
        {1: "spar"},
    )["spar"][0]

    assert row["base_quantity"] == 12
    assert row["unit_price_min"] == pytest.approx(0.20)
    assert row["pack_quantity_conflict"]


def test_case_title_and_conflict_keep_the_original_name_for_audit():
    row = _aggregate_chains(
        [_listing("1L ZVIJEZDA ULJE SUNCOKRET", "15 L", "L")],
        [_price("25.04")],
        {1: "metro"},
    )["metro"][0]

    assert row["raw_name"] == "1L ZVIJEZDA ULJE SUNCOKRET"
    assert row["name"] == "1L ZVIJEZDA ULJE SUNCOKRET (15 × 1 L)"
    assert row["pack_quantity_conflict"]
    assert row["wholesale_case"]


def test_product_title_size_wins_within_ten_percent_of_the_feed():
    # RC3-T2 (#284): the chain name carries no size; the EAN-level
    # product title's measured size in the same family within 10 %
    # resolves the fill-quantity drift (spar "1.03 L" vs "Mlijeko 1 L").
    row = _aggregate_chains(
        [_listing("Mlijeko trajno", "1.03 L", "L")],
        [_price("0.99")],
        {1: "spar"},
        product_name="Mlijeko 1 L",
    )["spar"][0]

    assert row["base_quantity"] == pytest.approx(1)
    assert row["unit_price_min"] == pytest.approx(0.99)
    assert row["canonical_pack"]["evidence"] == "product-name"
    assert row["canonical_pack"]["unit_base"] == "l"
    assert row["pack_quantity_conflict"] is True


def test_product_title_outside_ten_percent_keeps_the_feed():
    # Outside 10 % the feed stands unchanged (no title override).
    row = _aggregate_chains(
        [_listing("Mlijeko trajno", "1.5 L", "L")],
        [_price("1.20")],
        {1: "spar"},
        product_name="Mlijeko 1 L",
    )["spar"][0]

    assert row["base_quantity"] == pytest.approx(1.5)
    assert row["canonical_pack"]["evidence"] == "quantity"
    assert row["pack_quantity_conflict"] is False


def test_product_title_resolves_mass_fill_drift():
    row = _aggregate_chains(
        [_listing("Brašno tip 400", "1.05 kg", "kg")],
        [_price("2.10")],
        {1: "spar"},
        product_name="Brašno 1 kg",
    )["spar"][0]

    assert row["base_quantity"] == pytest.approx(1)
    assert row["canonical_pack"]["evidence"] == "product-name"
    assert row["pack_quantity_conflict"] is True


def test_product_title_in_another_family_keeps_the_feed():
    row = _aggregate_chains(
        [_listing("Kava barcaffe", "0.25 kg", "kg")],
        [_price("3.00")],
        {1: "spar"},
        product_name="Kava 1 L",
    )["spar"][0]

    assert row["base_quantity"] == pytest.approx(0.25)
    assert row["canonical_pack"]["evidence"] == "quantity"


def test_product_title_without_a_size_keeps_the_feed():
    row = _aggregate_chains(
        [_listing("Mlijeko trajno", "1.03 L", "L")],
        [_price("0.99")],
        {1: "spar"},
        product_name="Mlijeko punomasno",
    )["spar"][0]

    assert row["base_quantity"] == pytest.approx(1.03)
    assert row["canonical_pack"]["evidence"] == "quantity"


def test_promotion_uses_the_price_of_its_own_canonical_pack():
    promoted = {**_price("3.00", "6.00"), "eff_price": Decimal("2.50")}
    row = _aggregate_chains(
        [_listing("Mlijeko 500 mL", "0.5 L", "L")], [promoted], {1: "spar"}
    )["spar"][0]

    assert row["min_price"] == 2.50
    assert row["base_quantity"] == 0.5
    assert row["unit_price_min"] == 5.00


def test_wholesale_case_marker_pins_the_dataclasses_replace_branch():
    """Regression pin for the pack_size.py wholesale N/1 branch (#266).

    The case-marker branch returns ``replace(named, pack_count=count,
    source="case-marker", wholesale_case=True)``. Asserting the evidence
    string pins that this branch executes and the ``dataclasses.replace``
    import resolves; a missing import would raise NameError here instead of
    shipping silently.
    """
    row = _aggregate_chains(
        [_listing("Sol 2 g 1000/1 (15)", "2 G", "g")],
        [_price("9.78", "4890")],
        {1: "roto"},
    )["roto"][0]

    assert row["wholesale_case"] is True
    assert row["canonical_pack"]["evidence"] == "case-marker"
    assert row["canonical_pack"]["pack_count"] == 1000


@pytest.mark.parametrize(
    "quantity,quote,expected_mass",
    [
        ("0.30 kg", "42.90", 0.30),
        ("0.3024 kg", "42.56", 0.3024),
        ("302.4 g", "42.56", 0.3024),
        ("0.30 kg", "44.187", 0.30),  # Exactly 3% high.
        ("0.30 kg", "44.19", None),
        ("0.30 kg", "0.804", None),
        ("0.30 kg", None, None),
        ("0.30 kg", "0", None),
        ("0.30 kg", "12.87", None),
        ("0.30", "42.90", None),
        ("0 kg", "42.90", None),
        (None, None, None),
    ],
)
def test_multipack_mass_requires_its_own_corroborating_quote(
    quantity, quote, expected_mass
):
    row = _aggregate_chains(
        [_listing("KAVA DOLCE GUS CORTADO 16/1 3PACK", quantity, "ko")],
        [_price("12.87", quote)],
        {1: "konzum"},
    )["konzum"][0]

    if expected_mass is None:
        assert row["unit"] == "kom"
        assert row["base_quantity"] == 16
        if quote in (None, "0.804"):
            assert row["unit_price_min"] == pytest.approx(12.87 / 16)
    else:
        assert row["unit"] == "kg"
        assert row["base_quantity"] == pytest.approx(expected_mass)
        assert row["unit_price_min"] == pytest.approx(12.87 / expected_mass)
        assert row["canonical_pack"]["evidence"] == "quantity"
        assert row["wholesale_case"] is False


@pytest.mark.parametrize(
    "quote,unit,expected",
    [
        pytest.param("40.00", "kg", 40, id="promoted"),
        pytest.param(None, "kom", 12 / 16, id="no-rate"),
        pytest.param("42.90", "kom", None, id="regular-scale"),
    ],
)
def test_corroborating_mass_uses_the_payable_promotion_and_winning_listing(
    quote, unit, expected
):
    name = "KAVA DOLCE GUS CORTADO 16/1 3PACK"
    products = [
        _listing(name, "0.30 kg", "ko"),
        _listing(name, "0.30 kg", "ko", 2),
    ]
    ordinary = _price("12.87", "42.90", 2)
    promoted = {
        **_price("12.87", quote),
        "eff_price": Decimal("12.00"),
        "special_price": Decimal("12.00"),
    }
    row = _aggregate_chains(products, [promoted, ordinary], {1: "konzum"})["konzum"][0]

    assert row["code"] == "1"
    assert row["min_price"] == 12
    assert row["unit"] == unit
    assert row["unit_price_min"] == expected


def test_corroborated_multipack_mass_keeps_plain_kilogram_pricing():
    row = _aggregate_chains(
        [_listing("KAVA 1 KG", "1 kg", "kg")],
        [_price("12.87", "12.87")],
        {1: "konzum"},
    )["konzum"][0]

    assert row["unit"] == "kg"
    assert row["base_quantity"] == 1
    assert row["unit_price_min"] == 12.87


def test_explicit_fallback_flag_disqualifies_a_populated_mass_quote():
    pack = canonicalise_pack(
        "KAVA DOLCE GUS CORTADO 16/1 3PACK",
        "0.30 kg",
        "ko",
        chain_code="konzum",
        unit_price_missing_or_fallback=True,
        price_row=_price("12.87", "42.90"),
    )

    assert pack.unit_base == "kom"
    assert pack.size == 16


@pytest.mark.parametrize(
    "chain,name,unit",
    [
        ("spar", "KAVA DOLCE GUS CORTADO 16/1 3PACK", "kg"),
        ("roto", "KAVA DOLCE GUS CORTADO 16/1 3PACK", "kom"),
        ("konzum", "KAVA DOLCE GUS CORTADO 16/1 3PACK GASTRO", "kom"),
        ("konzum", "KAVA DOLCE GUS CORTADO 16/1", "kom"),
        ("konzum", "KAVA DOLCE GUS CORTADO 16/1 1PACK", "kom"),
        ("konzum", "KAVA DOLCE GUS CORTADO 16/1 " + "9" * 5000 + "PACK", "kom"),
    ],
)
def test_confirmed_mass_only_applies_to_retail_multipacks(chain, name, unit):
    row = _aggregate_chains(
        [_listing(name, "0.30 kg", "ko")], [_price("12.87", "42.90")], {1: chain}
    )[chain][0]

    assert row["unit"] == unit


@pytest.mark.parametrize(
    "title_mass,quantity,rate,base,pack_count",
    [
        ("480g", "0.48 kg", "26.8125", 0.48, 1),
        ("480g", "0.483 kg", "26.70", 0.483, 1),
        ("465.6g", "0.48 kg", "27.20", 0.48, 1),  # At the 3% title/NETO limit.
        ("450g", "0.48 kg", "26.8125", 0.45, 1),  # Title conflicts with NETO.
        ("485g", "0.48 kg", "27.60", 7.76, 16),  # Rate confirms NETO only.
        ("475g", "0.48 kg", "27.70", 7.60, 16),  # Rate confirms the title only.
        ("480g", "0.48 kg", "0.804", 7.68, 16),  # A per-piece quote proves no mass.
        ("480g 100g", "0.48 kg", "26.8125", 7.68, 16),
        ("480g 0.5 L", "0.48 kg", "26.8125", 7.68, 16),
        ("3 × 160g", "0.48 kg", "26.8125", 0.48, 3),
    ],
)
def test_multipack_title_mass_requires_a_single_corroborated_measure(
    title_mass, quantity, rate, base, pack_count
):
    row = _aggregate_chains(
        [_listing(f"KAVA DG AU LAIT 16/1 3PACK {title_mass}", quantity, "ko")],
        [_price("12.87", rate)],
        {1: "konzum"},
    )["konzum"][0]

    assert row["unit"] == "kg"
    assert row["base_quantity"] == pytest.approx(base)
    assert row["canonical_pack"]["pack_count"] == pack_count
    if base in (0.48, 0.483):
        assert row["unit_price_min"] == pytest.approx(12.87 / base)
    else:
        assert row["unit_price_min"] is None


@pytest.mark.parametrize(
    "price,rate",
    [
        ("12.87", "1e1000002"),
        ("1e1000002", "42.90"),
        ("12.87", "NaN"),
        ("12.87", "Infinity"),
    ],
)
def test_outlandish_price_cannot_confirm_multipack_mass(price, rate):
    pack = canonicalise_pack(
        "KAVA DOLCE GUS CORTADO 16/1 3PACK 300g",
        "0.30 kg",
        "ko",
        chain_code="konzum",
        price_row={"eff_price": price, "unit_price": rate},
    )

    assert pack.unit_base == "kg"
    assert pack.size == Decimal("4.80")
    assert pack.source == "name-slash"
