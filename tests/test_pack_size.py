"""Unit tests for service.pack_size — cjena-hr issue #106, Phase 2 P4.

All fixtures are SYNTHETIC except where a test explicitly quotes a value
measured from the live cjena database (read-only, 2026-12-07): those are
labelled in the test docstring. The live data holds a single price_date
and 52,691 of 232,237 chain_products rows without quantity, so the
multi-size scenarios are synthetic by necessity. The tests are pure — no
database, no network, no clock — and must pass without any infrastructure.

Falsification (issue #106 AC3): with the comparison logic replaced by a
stub that always answers "first offer, comparable whenever there are two
offers", the tests below fail; with the real logic they all pass. Both
runs are recorded in evidence/pack-size/.
"""

from decimal import Decimal

from service.pack_size import (
    OfferEvaluation,
    PackComparison,
    ProductOffer,
    QuantityFamily,
    compare_pack_sizes,
)

# Synthetic stand-ins for crawled rows. Values are INVENTED except the
# unit strings "bez (1 kom.)", "g (1kg)", "ml (1 L)", "KG", "KOM", "ko",
# "L", "l", "LT", "PZ", which are quoted from the live unit distribution
# (measured 2026-12-07, read-only on cjena). product_id/code defaults
# stand in for the live stable identity fields (product_id is populated
# on 254,871/254,871 rows; code is NOT NULL — measured 2026-12-07).


def offer(
    price: str,
    quantity: str | None,
    unit: str | None,
    name: str = "MLIJEKO 2,8% DUKAT 1 l",
    product_id: int | None = 101,
    code: str | None = "SKU-101",
    brand: str | None = "DUKAT",
    chain: str | None = None,
) -> ProductOffer:
    return ProductOffer(
        name=name,
        price=Decimal(price),
        quantity=quantity,
        unit=unit,
        brand=brand,
        chain=chain,
        product_id=product_id,
        code=code,
    )


# --- the common case: bigger pack is cheaper per litre -----------------


def test_milk_1l_vs_2l_two_litre_is_cheaper_per_litre():
    one = offer("1.10", "1", "L")
    two = offer("1.99", "2", "L")
    result = compare_pack_sizes([one, two])
    assert result.comparable is True
    assert result.family is QuantityFamily.VOLUME
    assert result.best is two
    assert result.best_unit_price == Decimal("0.995")
    assert result.dearest is one
    assert result.dearest_unit_price == Decimal("1.10")
    assert result.saving_per_unit == Decimal("0.105")
    # 0.105 / 1.10 * 100 = 9.5454...% -> 9.55 (half-up, 2 decimals)
    assert result.saving_percent == Decimal("9.55")
    assert result.reason is None


def test_small_pack_costs_more_per_kg():
    small = offer("2.00", "250", "g")
    large = offer("3.50", "500", "g")
    result = compare_pack_sizes([small, large])
    assert result.comparable is True
    assert result.family is QuantityFamily.MASS
    assert result.best is large
    assert result.best_unit_price == Decimal("7")
    assert result.saving_per_unit == Decimal("1")
    assert result.saving_percent == Decimal("12.50")


def test_ml_is_converted_to_litre():
    half = offer("0.90", "500", "ml")
    litre = offer("1.60", "1", "l")
    result = compare_pack_sizes([half, litre])
    assert result.best is litre
    # 0.90 / 0.5 = 1.80 per litre vs 1.60 per litre
    assert result.best_unit_price == Decimal("1.60")
    assert result.saving_per_unit == Decimal("0.20")


def test_piece_family_multipack_is_cheaper_per_piece():
    single = offer("2.50", "1", "kom")
    multipack = offer("6.90", "3", "KOM")
    result = compare_pack_sizes([single, multipack])
    assert result.comparable is True
    assert result.family is QuantityFamily.PIECE
    assert result.best is multipack
    assert result.best_unit_price == Decimal("2.3")
    assert result.saving_percent == Decimal("8.00")


# --- crawling mess: commas, embedded units, casing, annotations --------


def test_croatian_decimal_comma_quantities():
    half = offer("0.60", "0,5", "L")
    whole = offer("1.05", "1,0", "l")
    result = compare_pack_sizes([half, whole])
    assert result.comparable is True
    assert result.best is whole
    assert result.best_unit_price == Decimal("1.05")


def test_quantity_without_leading_digit():
    # the live data contains ",2" (measured 2026-12-07)
    small = offer("0.40", ",2", "l")
    large = offer("1.60", "1", "l")
    result = compare_pack_sizes([small, large])
    assert result.comparable is True
    # 0.40 / 0.2 = 2.00 per litre vs 1.60 per litre
    assert result.best is large
    assert result.best_unit_price == Decimal("1.6")
    assert result.evaluations[0].unit_price == Decimal("2")


def test_quantity_with_embedded_unit_suffix():
    # live quantity forms like "1.00 l" (measured 2026-12-07)
    a = offer("1.10", "1.00 l", "L")
    b = offer("1.99", "2", "L")
    result = compare_pack_sizes([a, b])
    assert result.comparable is True
    assert result.best is b


def test_quantity_unit_disagrees_with_unit_field_is_excluded():
    # quantity says "1.00 l" but the unit field says "ml": the two crawl
    # fields contradict each other; the module must refuse to pick a side
    # (the reviewer reproduced a 1100 EUR/l nonsense result without this)
    good = offer("1.99", "2", "L")
    contradiction = offer("1.10", "1.00 l", "ml")
    result = compare_pack_sizes([good, contradiction])
    assert result.comparable is False
    excluded = [e for e in result.evaluations if e.excluded_reason]
    assert len(excluded) == 1
    assert excluded[0].excluded_reason == "quantity unit 'l' disagrees with unit 'ml'"


def test_unit_casing_variants_land_in_the_same_family():
    # live units include KG/kg, L/l/LT, KOM/ko (measured 2026-12-07)
    a = offer("2.00", "1", "KG")
    b = offer("3.50", "2", "kg")
    result = compare_pack_sizes([a, b])
    assert result.comparable is True
    assert result.family is QuantityFamily.MASS
    assert result.best is b


def test_punctuated_units_are_split_off():
    # "kom." is the punctuated form the reviewer verified was previously
    # dropped; punctuation now splits like whitespace
    a = offer("2.50", "1", "kom.")
    b = offer("6.90", "3", "KOM")
    result = compare_pack_sizes([a, b])
    assert result.comparable is True
    assert result.family is QuantityFamily.PIECE
    assert result.best is b


def test_punctuated_unit_with_suffix_token():
    # "g/1kg": the leading token "g" resolves; the trailing "1kg" is a
    # suffix annotation, not a contradiction (same family, different
    # spelling of the same base unit is allowed inside annotations)
    a = offer("2.00", "1", "g/1kg")
    b = offer("3.50", "2", "kg")
    result = compare_pack_sizes([a, b])
    assert result.comparable is True
    assert result.family is QuantityFamily.MASS


def test_metric_prefixes_dag_dl_mg_are_known():
    # dag/dl/mg occur 0 times in today's crawl (measured 2026-12-07) but
    # are standard metric prefixes; they must resolve, not be guessed
    dag = offer("3.00", "100", "dag")  # 100 dag = 1 kg -> 3.00 EUR/kg
    kg = offer("2.00", "1", "kg")  # 2.00 EUR/kg
    result = compare_pack_sizes([dag, kg])
    assert result.comparable is True
    assert result.best is kg
    assert result.evaluations[0].unit_price == Decimal("3")
    dl = offer("1.50", "10", "dl")  # 10 dl = 1 l
    litre = offer("1.20", "1", "l")
    assert compare_pack_sizes([dl, litre]).best is litre
    mg = offer("0.50", "1000", "mg")  # 1000 mg = 1 g
    assert compare_pack_sizes([mg, offer("2.00", "1", "g")]).comparable is True


def test_annotated_live_unit_strings_are_normalised():
    # "bez (1 kom.)", "g (1kg)", "ml (1 L)" occur in the live data
    # (measured 2026-12-07; "bez (1 kom.)" alone occurs 7,164 times)
    a = offer("2.50", "1", "bez (1 kom.)")
    b = offer("6.90", "3", "bez (1 kom.)")
    result = compare_pack_sizes([a, b])
    assert result.comparable is True
    assert result.family is QuantityFamily.PIECE
    assert result.best is b


def test_annotated_g_1kg_quantity_is_already_in_kg():
    # Codex P2-1: for "g (1kg)" rows the crawl's quantity column is
    # ALREADY expressed in kg (service/routers/v2.py:204-207, verified
    # on live lidl rows). The head token "g" must NOT apply a 0.001
    # multiplier — that inflated unit prices 1000x.
    small = offer("3.50", "1", "g (1kg)")
    large = offer("6.00", "2", "g (1kg)")
    result = compare_pack_sizes([small, large])
    assert result.comparable is True
    assert result.family is QuantityFamily.MASS
    # 3.50 and 3.00 EUR/kg — NOT 3500/3000 EUR/kg
    assert result.best_unit_price == Decimal("3")
    assert result.dearest_unit_price == Decimal("3.5")


def test_annotated_ml_1L_quantity_is_already_in_litres():
    # Codex P2-1: same rule for "ml (1 L)" rows — quantity in litres
    half = offer("0.90", "0.5", "ml (1 L)")
    litre = offer("1.60", "1", "ml (1 L)")
    result = compare_pack_sizes([half, litre])
    assert result.comparable is True
    # 1.80 and 1.60 EUR/l — NOT 1800/1600 EUR/l
    assert result.best_unit_price == Decimal("1.60")
    assert result.dearest_unit_price == Decimal("1.80")


def test_conflicting_quantities_refuse_instead_of_recommending():
    # Codex P2-2: the live Duracell rows of product_id=530 carry
    # quantities 4, 1 and 0.096 kom (measured 2026-12-07); the 0.096
    # row alone produced a 66.5625 EUR/piece outlier and a 97.64%
    # "saving". Quantities of one confirmed product that differ by
    # more than a factor of 10 are recorded in different bases, not
    # sold in different pack sizes.
    a = offer("6.89", "4", "kom", product_id=530)
    b = offer("6.39", "1", "kom", product_id=530)
    c = offer("6.29", "0.096", "kom", product_id=530)
    result = compare_pack_sizes([a, b, c])
    assert result.comparable is False
    assert "quantity inconsistency" in (result.reason or "")
    # every offer still evaluated — no silent drops
    assert all(e.excluded_reason is None for e in result.evaluations)


def test_plausible_pack_size_spread_still_recommends():
    # quantities 1 vs 4 (factor 4, within the tolerance of 10) are
    # genuine pack sizes: the comparison proceeds
    single = offer("2.50", "1", "kom")
    multipack = offer("6.90", "4", "KOM")
    result = compare_pack_sizes([single, multipack])
    assert result.comparable is True
    assert result.best is multipack  # 1.725 EUR/piece < 2.50


def test_bare_bez_is_unknown_not_guessed():
    # bare "bez" occurs 0 times today (measured 2026-12-07); the module
    # resolves annotated "bez (1 kom.)" through the annotation but must
    # not guess the bare form
    good = offer("1.99", "2", "L")
    bare = offer("1.10", "1", "bez")
    result = compare_pack_sizes([good, bare])
    assert result.comparable is False
    excluded = [e for e in result.evaluations if e.excluded_reason]
    assert excluded[0].excluded_reason == "unknown unit 'bez'"


# --- edge cases: missing / zero / negative / unparseable ----------------


def test_missing_quantity_is_excluded_with_reason():
    good = offer("1.99", "2", "L")
    bad = offer("1.10", None, "L")
    result = compare_pack_sizes([good, bad])
    assert result.comparable is False
    assert "only one comparable offer" in (result.reason or "")
    excluded = [e for e in result.evaluations if e.excluded_reason]
    assert len(excluded) == 1
    assert excluded[0].excluded_reason == "missing quantity"
    assert excluded[0].unit_price is None


def test_missing_unit_is_excluded_with_reason():
    good = offer("1.99", "2", "L")
    bad = offer("1.10", "1", None)
    result = compare_pack_sizes([good, bad])
    assert result.comparable is False
    excluded = [e for e in result.evaluations if e.excluded_reason]
    assert excluded[0].excluded_reason == "missing unit"


def test_zero_quantity_is_excluded():
    good = offer("1.99", "2", "L")
    zero = offer("1.10", "0", "L")
    zero_comma = offer("1.10", "0,0", "l")
    result = compare_pack_sizes([good, zero, zero_comma])
    assert result.comparable is False
    reasons = [e.excluded_reason for e in result.evaluations]
    assert reasons.count("zero quantity") == 2


def test_negative_quantity_is_excluded():
    good = offer("1.99", "2", "L")
    bad = offer("1.10", "-1", "L")
    result = compare_pack_sizes([good, bad])
    assert result.comparable is False
    excluded = [e for e in result.evaluations if e.excluded_reason]
    assert excluded[0].excluded_reason == "negative quantity '-1'"


def test_non_numeric_quantity_is_excluded():
    good = offer("1.99", "2", "L")
    bad = offer("1.10", "oko 1", "L")
    result = compare_pack_sizes([good, bad])
    assert result.comparable is False
    excluded = [e for e in result.evaluations if e.excluded_reason]
    assert excluded[0].excluded_reason == "unparseable quantity 'oko 1'"


def test_missing_or_non_positive_price_is_excluded():
    good = offer("1.99", "2", "L")
    no_price = ProductOffer(
        name="MLIJEKO 2,8% DUKAT 1 l",
        price=None,
        quantity="1",
        unit="L",
        product_id=101,
        code="SKU-101",
    )
    zero_price = offer("0", "1", "L")
    result = compare_pack_sizes([good, no_price, zero_price])
    assert result.comparable is False
    reasons = [e.excluded_reason for e in result.evaluations]
    assert "missing price" in reasons
    assert "non-positive price" in reasons


def test_price_accepts_str_int_float_and_croatian_comma():
    # the reviewer verified float/str prices crashed with TypeError;
    # coercion must be lossless and honest
    good = offer("1.99", "2", "L")
    str_offer = ProductOffer(
        name="MLIJEKO 2,8% DUKAT 1 l",
        price="1,10",
        quantity="1",
        unit="L",
        product_id=101,
        code="SKU-101",
    )
    int_offer = ProductOffer(
        name="MLIJEKO 2,8% DUKAT 1 l",
        price=2,
        quantity="2",
        unit="L",
        product_id=101,
        code="SKU-101",
    )
    float_offer = ProductOffer(
        name="MLIJEKO 2,8% DUKAT 1 l",
        price=1.1,
        quantity="1",
        unit="L",
        product_id=101,
        code="SKU-101",
    )
    result = compare_pack_sizes([good, str_offer])
    assert result.comparable is True
    assert result.evaluations[1].unit_price == Decimal("1.10")
    assert compare_pack_sizes([good, int_offer]).comparable is True
    assert compare_pack_sizes([good, float_offer]).comparable is True


def test_unknown_unit_is_excluded_not_guessed():
    # "PZ" occurs 560 times in the live data but is undocumented
    # (measured 2026-12-07); the module must not guess its meaning.
    good = offer("1.99", "2", "L")
    pz = offer("1.10", "1", "PZ")
    result = compare_pack_sizes([good, pz])
    assert result.comparable is False
    excluded = [e for e in result.evaluations if e.excluded_reason]
    assert excluded[0].excluded_reason == "unknown unit 'PZ'"


def test_all_offers_excluded():
    result = compare_pack_sizes([offer("1.10", None, "L"), offer("1.99", "0", "kg")])
    assert result.comparable is False
    assert result.reason == "no offer has a usable price, quantity and unit"
    assert result.best is None
    assert result.saving_per_unit is None


def test_empty_input():
    result = compare_pack_sizes([])
    assert result.comparable is False
    assert result.reason == "no offers supplied"
    assert result.evaluations == ()


def test_single_offer_is_not_a_comparison():
    result = compare_pack_sizes([offer("1.99", "2", "L")])
    assert result.comparable is False
    assert result.best is None
    # the lone offer still gets its unit price reported
    assert result.evaluations[0].unit_price == Decimal("0.995")
    assert result.evaluations[0].compared is False


# --- product identity: name alone is never enough -----------------------


def test_ambiguous_identity_different_product_ids_refuse():
    # THE ambiguous-identity case: the same generic display name can be
    # shared by different products (the live demo's "Kuhinjsko pomagalo"
    # spans 22 rows with ambiguous quantity semantics). Same name, two
    # product_ids -> refuse to recommend, do not report a saving.
    a = offer("1.10", "1", "L", name="KUHINJSKO POMAGALO")
    b = offer("1.99", "2", "L", name="KUHINJSKO POMAGALO", product_id=202)
    result = compare_pack_sizes([a, b])
    assert result.comparable is False
    assert "different product ids" in (result.reason or "")
    assert result.best is None
    assert result.saving_percent is None


def test_brand_mismatch_refuses():
    a = offer("1.10", "1", "L", brand="DUKAT")
    b = offer("1.99", "2", "L", brand="PLODOC")  # same product_id...
    # ...but different brands: identity not confirmed
    result = compare_pack_sizes([a, b])
    assert result.comparable is False
    assert "different brands" in (result.reason or "")


def test_missing_identity_refuses():
    # no product_id and no code anywhere: a name alone cannot confirm
    # that these rows are pack sizes of one product
    a = offer("1.10", "1", "L", product_id=None, code=None)
    b = offer("1.99", "2", "L", product_id=None, code=None)
    result = compare_pack_sizes([a, b])
    assert result.comparable is False
    assert "display name alone" in (result.reason or "")


def test_partial_product_id_refuses():
    a = offer("1.10", "1", "L")  # has product_id
    b = offer("1.99", "2", "L", product_id=None)  # missing it
    result = compare_pack_sizes([a, b])
    assert result.comparable is False
    assert "product_id missing" in (result.reason or "")


def test_code_fallback_confirms_identity_within_one_chain():
    # no product_id anywhere, but every row carries the same code AND
    # comes from the same chain: code is chain-local (import.py:172), so
    # the fallback only holds within one chain (Codex P2-3)
    a = offer("1.10", "1", "L", product_id=None, code="EAN123", chain="6")
    b = offer("1.99", "2", "L", product_id=None, code="EAN123", chain="6")
    result = compare_pack_sizes([a, b])
    assert result.comparable is True
    assert result.best is b


def test_code_fallback_across_chains_refuses():
    # Codex P2-3: equal codes across chains do NOT confirm identity —
    # service/db/import.py:172 maps each feed's chain-local product_id
    # to ChainProduct.code, so two chains can reuse a code for different
    # products
    a = offer("1.10", "1", "L", product_id=None, code="EAN123", chain="6")
    b = offer("1.99", "2", "L", product_id=None, code="EAN123", chain="7")
    result = compare_pack_sizes([a, b])
    assert result.comparable is False
    assert "chain-local" in (result.reason or "")


def test_code_fallback_without_chain_refuses():
    # same code but no chain recorded anywhere: the shared-chain
    # requirement cannot be verified, so identity is not confirmed
    a = offer("1.10", "1", "L", product_id=None, code="EAN123")
    b = offer("1.99", "2", "L", product_id=None, code="EAN123")
    result = compare_pack_sizes([a, b])
    assert result.comparable is False
    assert "chain-local" in (result.reason or "")


def test_different_codes_refuse():
    a = offer("1.10", "1", "L", product_id=None, code="AAA")
    b = offer("1.99", "2", "L", product_id=None, code="BBB")
    result = compare_pack_sizes([a, b])
    assert result.comparable is False
    assert "different product codes" in (result.reason or "")


def test_missing_product_name_does_not_crash():
    # the reviewer verified name=None crashed with AttributeError; it
    # must not raise — identity is confirmed via product_id and the
    # comparison proceeds
    a = ProductOffer(
        name=None,
        price=Decimal("1.10"),
        quantity="1",
        unit="L",
        product_id=101,
        code="SKU-101",
    )
    b = ProductOffer(
        name=None,
        price=Decimal("1.99"),
        quantity="2",
        unit="L",
        product_id=101,
        code="SKU-101",
    )
    result = compare_pack_sizes([a, b])
    assert result.comparable is True  # identity confirmed via product_id


def test_different_names_tolerated_when_identity_confirmed():
    # the live reality: every chain spells the same product differently
    # (measured: product_id=530 carries six display names). When the
    # stable FK confirms identity, differing names must NOT refuse.
    a = offer("6.89", "4", "kom", name="BAT.DURACELL BASIC AA 4/1 DURAL")
    b = offer("6.29", "4,0000", "kom", name="BATERIJE DURACELL BASIC AA K4")
    result = compare_pack_sizes([a, b])
    assert result.comparable is True
    assert result.family is QuantityFamily.PIECE


def test_different_names_without_identity_refuse():
    # no product_id/code anywhere: differing names plus a generic name
    # cannot confirm pack sizes of one product
    a = offer("1.00", "1", "L", name="MLIJEKO", product_id=None, code=None)
    b = offer("2.00", "2", "L", name="KAVA", product_id=None, code=None)
    result = compare_pack_sizes([a, b])
    assert result.comparable is False
    assert "display name alone" in (result.reason or "")


# --- family discipline ---------------------------------------------------


def test_kg_and_litre_never_cross_compare():
    flour = offer("2.00", "1", "kg", name="BRAŠNO 500")
    milk = offer("1.10", "1", "L", name="BRAŠNO 500")
    result = compare_pack_sizes([flour, milk])
    assert result.comparable is False
    assert "only one comparable offer" in (result.reason or "")
    # both still carry their unit price, neither is compared
    assert result.evaluations[0].unit_price == Decimal("2")
    assert result.evaluations[1].unit_price == Decimal("1.1")
    assert all(not e.compared for e in result.evaluations)


def test_family_with_most_offers_wins_and_others_are_marked():
    mass_a = offer("5.00", "1", "kg")
    mass_b = offer("9.00", "2", "kg")
    volume = offer("3.00", "1", "L")
    result = compare_pack_sizes([mass_a, mass_b, volume])
    assert result.comparable is True
    assert result.family is QuantityFamily.MASS
    assert result.best is mass_b
    compared = [e for e in result.evaluations if e.compared]
    assert len(compared) == 2
    volume_eval = result.evaluations[2]
    assert volume_eval.compared is False
    assert volume_eval.unit_price == Decimal("3")


def test_family_parameter_restricts_comparison():
    # caller knows the dimension: only volume offers are compared, the
    # mass offers keep their unit price but are excluded, not dropped
    mass_a = offer("5.00", "1", "kg")
    mass_b = offer("9.00", "2", "kg")
    volume = offer("3.00", "1", "L")
    result = compare_pack_sizes([mass_a, mass_b, volume], family=QuantityFamily.VOLUME)
    assert result.comparable is False
    assert "only 1 comparable offer" in (result.reason or "")
    assert result.evaluations[0].excluded_reason is not None
    assert "different unit family" in result.evaluations[0].excluded_reason


def test_all_equal_unit_prices_is_not_a_better_buy():
    # the reviewer verified best is dearest with saving 0.00 was reported
    # as comparable; identical unit prices mean no better buy exists
    a = offer("1.00", "1", "L")
    b = offer("2.00", "2", "L")
    result = compare_pack_sizes([a, b])
    assert result.comparable is False
    assert result.best is None
    assert "same unit price" in (result.reason or "")
    # both offers still carry their unit price
    assert result.evaluations[0].unit_price == Decimal("1")
    assert result.evaluations[1].unit_price == Decimal("1")


def test_ties_on_the_best_resolve_to_the_first_offer():
    # a real tie-break test: three offers, two share the cheapest price
    a = offer("1.00", "1", "L")  # 1.00 EUR/l
    b = offer("3.00", "2", "L")  # 1.50 EUR/l (dearest)
    c = offer("2.00", "2", "L")  # 1.00 EUR/l (ties with a)
    result = compare_pack_sizes([a, b, c])
    assert result.comparable is True
    assert result.best is a  # first of the tied cheapest, not c
    assert result.dearest is b
    assert result.saving_per_unit == Decimal("0.50")


# --- result shape --------------------------------------------------------


def test_result_types_and_evaluation_completeness():
    result = compare_pack_sizes([offer("1.10", "1", "L"), offer("1.99", "2", "L")])
    assert isinstance(result, PackComparison)
    assert all(isinstance(e, OfferEvaluation) for e in result.evaluations)
    assert len(result.evaluations) == 2
    for evaluation in result.evaluations:
        assert evaluation.excluded_reason is None
        assert evaluation.unit_price is not None
        assert evaluation.family is QuantityFamily.VOLUME
        assert evaluation.compared is True
