"""Falsifiable tests for cjena-hr issue #187 (two S2 back-review findings).

Every test that targets a CHANGED behaviour fails against the pre-fix
module (recorded in evidence/pack-size-187/prefix-run.log) and passes
after the fix; the two regression guards ("genuinely different products
still refused", "same pack with equal quantities still compares") pass
against both versions.

Live-shaped fixtures: names and product ids follow spellings measured on
the live cjena database (2026-12-07, read-only, sudo -u postgres psql):

* product_id=530 (Duracell Basic AA) spans six display names WITHOUT
  size tokens, with quantities 4 / 1 / 0,096 kom — the 4-vs-1 gap is a
  data error under one SKU (pre-fix it was accepted and recommended).
* "Kuhinjsko pomagalo" rows (chain 5) share one generic name across
  distinct product_ids with NO size tokens — identity not confirmable.
* Size-carrying names like "COCA COLA 0,5 L PET", "KARLOVAČKO PIVO
  0.33L", "ULJE SUNCOKRET 1L ZVIJEZDA" are the live spelling pattern of
  pack sizes; a 1 l and a 2 l pack carry DIFFERENT product_ids because
  product_id identifies the SKU (issue #187 finding 1).

The tests are pure — no database, no network, no clock.
"""

from decimal import Decimal

from service.pack_size import (
    ProductOffer,
    QuantityFamily,
    compare_pack_sizes,
)


def offer(
    name: str | None,
    price: str,
    quantity: str | None,
    unit: str | None,
    product_id: int | None = None,
    code: str | None = None,
    brand: str | None = None,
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


# --- finding 1: the identity gate must not block real comparisons -------


def test_same_sku_different_pack_sizes_now_compare():
    """A 1 l and a 2 l pack carry different product_ids (SKU-level ids)
    but are the same product at different sizes — the pre-fix gate
    refused them as "different product ids". The names corroborate one
    product at two sizes (shared stem + two distinct size tokens)."""
    half = offer("COCA COLA 0,5 L PET", "1.20", "0.5", "L", product_id=3701, chain="6")
    one_and_a_half = offer(
        "COCA COLA 1,5 L PET", "2.70", "1.5", "L", product_id=3702, chain="7"
    )
    result = compare_pack_sizes([half, one_and_a_half])
    assert result.comparable is True, result.reason
    assert result.family is QuantityFamily.VOLUME
    # 2.70 / 1.5 = 1.80 EUR/l beats 1.20 / 0.5 = 2.40 EUR/l
    assert result.best is one_and_a_half
    assert result.best_unit_price == Decimal("1.80")
    assert result.dearest is half
    assert result.dearest_unit_price == Decimal("2.40")


def test_legitimate_100g_vs_5kg_not_refused():
    """100 g vs 5 kg are legitimate pack sizes (issue #187 finding 2):
    different product_ids, size tokens in the names -> the comparison
    runs. Pre-fix this group was refused (identity gate on differing
    product_ids; and even with a shared id the flat 10x rule refused a
    factor-50 spread)."""
    small = offer(
        "BRAŠNO TIP 420 100 g",
        "0.80",
        "100",
        "g",
        product_id=2101,
        chain="6",
    )
    large = offer(
        "BRAŠNO TIP 420 5 kg",
        "12.50",
        "5",
        "kg",
        product_id=2102,
        chain="7",
    )
    result = compare_pack_sizes([small, large])
    assert result.comparable is True, result.reason
    assert result.family is QuantityFamily.MASS
    # 12.50 / 5 = 2.50 EUR/kg beats 0.80 / 0.1 = 8.00 EUR/kg
    assert result.best is large
    assert result.best_unit_price == Decimal("2.5")


def test_legitimate_1_vs_12_pieces_not_refused():
    """1 vs 12 pieces (the issue's second "too strict" example): a
    single and a 12-pack under corroborated different product_ids must
    compare, not be refused as "quantity inconsistency"."""
    single = offer("JAJA 1 kom", "0.30", "1", "kom", product_id=3101, chain="6")
    pack = offer("JAJA 12 kom", "2.90", "12", "KOM", product_id=3102, chain="7")
    result = compare_pack_sizes([single, pack])
    assert result.comparable is True, result.reason
    assert result.family is QuantityFamily.PIECE
    # 2.90 / 12 = 0.241666... -> 0.2417 EUR/piece beats 0.30
    assert result.best is pack
    assert result.best_unit_price == Decimal("0.2417")


# --- finding 2: the flat 10x ratio is replaced --------------------------


def test_same_product_id_quantity_gap_is_data_error():
    """The live Duracell shape (product_id=530, measured 2026-12-07):
    offers sharing ONE product_id are the same pack at different
    chains, so a 4-vs-1 kom gap is a DATA ERROR, not a pack size.
    Pre-fix the flat 10x rule accepted it and recommended a bogus
    ~73% "saving"."""
    four = offer(
        "BAT.DURACELL BASIC AA 4/1 DURAL",
        "6.89",
        "4",
        "kom",
        product_id=530,
        chain="6",
    )
    one = offer(
        "BATERIJE DURACELL BASIC AA K4",
        "6.39",
        "1",
        "kom",
        product_id=530,
        chain="7",
    )
    result = compare_pack_sizes([four, one])
    assert result.comparable is False
    assert "quantity inconsistency" in (result.reason or "")


# --- regression guards: still refused / still compared ------------------


def test_genuinely_different_products_still_refused():
    """Different product_ids whose names share no stem are genuinely
    different products and must stay refused (issue #187 required
    behaviour 1: "keep refusing genuinely different products")."""
    bags = offer("KESA ZA SMEĆE 60 l", "3.50", "60", "L", product_id=4101)
    milk = offer("MLIJEKO CJELOVITO 1 l", "1.10", "1", "L", product_id=4102)
    result = compare_pack_sizes([bags, milk])
    assert result.comparable is False
    assert "different product ids" in (result.reason or "")


def test_generic_name_without_size_tokens_still_refused():
    """The live demo-B shape (chain 5, measured 2026-12-07): rows share
    one generic display name across distinct product_ids and carry no
    size tokens — a display name alone never confirms identity, so the
    group stays refused."""
    a = offer(
        "Kuhinjsko pomagalo",
        "1.99",
        "0,261",
        "bez (1 kom.)",
        product_id=15352,
        chain="5",
    )
    b = offer(
        "Kuhinjsko pomagalo",
        "2.49",
        "0,608",
        "bez (1 kom.)",
        product_id=15372,
        chain="5",
    )
    result = compare_pack_sizes([a, b])
    assert result.comparable is False
    assert "different product ids" in (result.reason or "")


def test_same_product_id_same_quantity_still_compares():
    """Guard: one product_id, identical quantities, different chains —
    the classic cross-chain unit-price comparison still works after the
    fix (pre-fix behaviour unchanged for this shape)."""
    a = offer("MLEKO BARICA 1 l", "1.10", "1", "L", product_id=101, chain="6")
    b = offer("MLEKO BARICA 1 l", "1.60", "1", "L", product_id=101, chain="7")
    result = compare_pack_sizes([a, b])
    assert result.comparable is True
    assert result.best is a
    assert result.best_unit_price == Decimal("1.10")
