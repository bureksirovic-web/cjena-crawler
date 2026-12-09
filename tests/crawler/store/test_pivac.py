"""Regression tests for cjena-crawler#228 (pivac piece-sold egg rows).

pivac publishes "JAJA M 10/1" (2026-12-08 source CSV, verbatim below) with
NETO_KOLIČINA "0,01" in KOM and no CIJENA_ZA_JEDINICU_MJERE: the price
0,18 is the per-piece price — consistent with the 0,25/egg unit price the
same chain publishes on the comparable "JAJA M 10 komada*PIKO/pak" row —
but the row read downstream as a purchasable 10-pack priced 0,18 (the
meal comparison /projekti/obrok). The adapter normalizes piece-sold rows
— JEDINICA_MJERE=KOM, a tray notation in the name ("N/1", "N komada"),
a placeholder NETO below 1, a published price below 1 EUR, and no
published unit price — to quantity "1": one purchasable piece at the
published price. The per-unit price is unchanged on every such row
(unit_price falls back to price either way); only the placeholder
quantity changes.

Rows with a published unit price, a non-KOM unit, no tray notation, a
published price at or above 1 EUR, or a quantity that is not a placeholder
fraction keep their published quantity.

The price gate is Luna's S2 finding (PR #229): the rule also matches rows
whose published price is for a whole pack — "JAJA M 20 komada*PIVAC" at
2,64 € (NETO 0,2); setting quantity "1" would claim one egg costs 2,64 €.
A scan of the 2026-12-08 source CSVs (190 store files, 1,775,360 rows)
shows the gate-matched rows split cleanly by price: per-piece 0,17–0,25 €
(eggs) and 0,02–0,90 € (non-egg, verified single-piece sold), vs. pack
totals 1,58–3,43 € (eggs) and 1,00–69,99 € (non-egg, not verified
single-piece). 1 EUR is the clean separator; rows at or above it keep
their published quantity so a pack total is never misread as one piece.

The rule is not egg-specific: the same shape appears on 109 non-egg
products; only the ones below 1 EUR normalize (Luna review, PR #229).

The CSV rows below are verbatim from the pivac.hr price list of
2026-12-08 (the same central list every store file publishes).
"""

import pytest

from decimal import Decimal

from crawler.store.pivac import PivacCrawler

HEADER = (
    "NAZIV;ŠIFRA;MARKA;NETO_KOLIČINA;JEDINICA_MJERE;MALOPRODAJNA_CIJENA;"
    "POSEBAN_OBLIK_PRODAJE;CIJENA_ZA_JEDINICU_MJERE;BARKOD;EAN_BARKOD;"
    "BAZNA_CIJENA"
)

# Verbatim source rows (2026-12-08 pivac price list).
ROWS = [
    # Piece-sold rows: tray notation in the name, placeholder NETO, no unit
    # price. The price is per piece.
    "JAJA M 10/1;60071;;0,01;KOM;0,18;NE;;3859890611158;;0,18",
    "JAJA M 30/1;60074;;0,07;KOM;0,25;NE;;;;0,25",
    "JAJA M 10 komada*PIKO;60079;;0,07;KOM;0,18;NE;;3859889711180;;0,18",
    "JAJA M 10 KOM*PERFA;60012;;0,07;KOM;0,17;NE;;;;0,17",
    # Same shape, but the price is the pack total (1,58–3,43 €): the price
    # gate keeps the published quantity instead of claiming one piece.
    "JAJA M 20 komada*PIVAC;60062;;0,2;KOM;2,64;NE;;3858884994949;;2,64",
    # Non-egg piece-sold rows (Luna review, PR #229): the same rule shape also
    # matches unrelated products. Each is sold as a single purchasable unit
    # (one can, one blister, one pack) at the published price, with a
    # placeholder NETO. quantity "1" is correct for these too.
    # Oil can sold per unit (5/1 kantica).
    "INA SUPER 5 15W 40 5/1 KANTICA;00316;;0,01;KOM;32,0;NE;;3850388020087;;30,0",
    # Bulb blister sold per unit (2/1).
    "ŽARULJA MI3 12V 10W BA15S 2/1;00111;;0,01;KOM;1,1;NE;;3858888353278;;1,1",
    # IQOS cleaning sticks sold per pack (10/1).
    "ŠTAPIĆI ZA ČIŠĆENJE 10/1 IQOS;64567;;0,01;KOM;9,99;NE;;5410706851458;;9,99",
    # Condom pack sold per unit (3/1), on special.
    "DUREX EXTRA SAFE 3/1;65014;DUREX;0,01;KOM;1,09;DA;;5010232968028;;2,9",
    # Kitchen towel roll; NETO 0,8 is the roll's weight, not a fractional
    # purchasable amount — the roll is sold as one piece.
    "KUHINJSKI UBRUS 1/1 800g*F;62208;EXPERTO;0,8;KOM;4,1;NE;;3870410000993;;2,87",
    # Single candy sold per piece (1 KOM).
    "TROLLI BOMB KISS 1 KOM;69847;;0,1;KOM;0,5;NE;;;;0,5",
    # Guard rows: must keep their published quantity and prices.
    # Real pack row with a published unit price.
    "JAJA M 10 komada*PIKO/pak;60090;PIKO;0,7;PAK;2,45;NE;0,25;3859889711616;;2,4",
    # KOM row with a tray notation but a published unit price.
    "SVINJSKA CRIJEVA 38/40 10/1 ;509102;;0,13;KOM;2,5;NE;19,23;3858890180299;;2,5",
    # Meat row with a real published weight and unit price.
    "TIROLSKA 400g*PIVAC;40479;;0,4;KOM;2,42;NE;6,05;;;2,42",
    # KG row: the unit gate never fires outside KOM.
    "DALMATINSKA PEČENICA cca 400g VP- PIVAC;471045;PIVAC;1,0;KG;17,9;NE;;;;15,88",
    # KOM row, placeholder NETO, no unit price, but no tray notation.
    "BUREK OD SIRA ZVRK MALI*PEČJAK;30569;PIVAC;0,08;KOM;0,45;NE;;;;0,45",
]


@pytest.fixture(scope="module")
def products():
    crawler = PivacCrawler()
    content = HEADER + "\n" + "\n".join(ROWS) + "\n"
    by_id = {}
    for product in crawler.parse_csv(content, delimiter=";"):
        by_id[product.product_id] = product
    return by_id


# ---------------------------------------------------------------------------
# #228 — piece-sold rows normalize to quantity 1
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "product_id,price",
    [
        ("60071", Decimal("0.18")),
        ("60074", Decimal("0.25")),
        ("60079", Decimal("0.18")),
        ("60012", Decimal("0.17")),
    ],
)
def test_piece_sold_rows_get_quantity_one(products, product_id, price):
    product = products[product_id]
    # The row must say: one purchasable piece at the published price.
    assert product.quantity == "1"
    assert product.unit == "KOM"
    # The price and the unit price are untouched; with no published unit
    # price the base falls unit_price back to price (per base unit).
    assert product.price == pytest.approx(price)
    assert product.unit_price == pytest.approx(price)


def test_pack_price_row_keeps_published_quantity(products):
    # "JAJA M 20 komada*PIVAC" (Luna S2 finding, PR #229): the published
    # 2,64 is the pack total for 20 eggs, NETO 0,2 is a placeholder, and
    # there is no unit price. Normalizing this row to quantity "1" would
    # claim one egg costs 2,64 €. The price gate (>= 1 EUR keeps its
    # published quantity) leaves quantity "0,2" untouched; downstream can
    # still derive a per-unit price as price/quantity.
    product = products["60062"]
    assert product.quantity == "0,2"
    assert product.price == Decimal("2.64")
    assert product.unit_price == Decimal("2.64")


# ---------------------------------------------------------------------------
# #229 round 2/3 — the rule also matches non-egg piece-sold rows (Luna
# review, PR #229). Round 2 pinned them all at quantity "1"; Luna's S2
# finding (round 3) showed a price >= 1 EUR does not establish a per-piece
# price, so only the rows below the 1 EUR gate normalize. The >= 1 EUR
# rows below double as guards for the price condition: they keep their
# published quantity (main's behaviour) and must not silently normalize.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "product_id,price",
    [
        ("69847", Decimal("0.5")),  # candy, TROLLI 1 KOM — below the gate
    ],
)
def test_non_egg_piece_sold_below_gate_get_quantity_one(products, product_id, price):
    # Sold as a single purchasable unit at the published price with a
    # placeholder NETO, and the price is below the 1 EUR gate, so quantity
    # "1" is correct. The price and unit price are untouched; with no
    # published unit price the base falls unit_price back to price.
    product = products[product_id]
    assert product.quantity == "1"
    assert product.unit == "KOM"
    assert product.price == pytest.approx(price)
    assert product.unit_price == pytest.approx(price)


@pytest.mark.parametrize(
    "product_id,published_quantity",
    [
        ("00316", "0,01"),  # oil can, INA SUPER 5 5/1 KANTICA, 32,0 EUR
        ("00111", "0,01"),  # bulb blister, ŽARULJA 2/1, 1,1 EUR
        ("64567", "0,01"),  # IQOS cleaning sticks, 10/1, 9,99 EUR
        ("65014", "0,01"),  # condom pack, DUREX 3/1, 1,09 EUR (on special)
        ("62208", "0,8"),  # kitchen towel roll, 4,1 EUR (NETO 0,8 = weight)
    ],
)
def test_non_egg_piece_sold_at_or_above_gate_keep_quantity(
    products, product_id, published_quantity
):
    # Price >= 1 EUR: the source does not establish a per-piece price (the
    # price may be a pack or container total), so the published quantity is
    # kept — main's behaviour. Prices are untouched.
    product = products[product_id]
    assert product.quantity == published_quantity
    assert product.unit == "KOM"


def test_non_egg_on_special_row_keeps_special_price(products):
    # The DUREX row is on special (POSEBAN_OBLIK_PRODAJE=DA): the published
    # 1,09 is the sale price. At 1,09 EUR it is at/above the gate, so it
    # keeps its published quantity and special_price is undisturbed.
    product = products["65014"]
    assert product.quantity == "0,01"
    assert product.price == Decimal("1.09")
    assert product.special_price == Decimal("1.09")


# ---------------------------------------------------------------------------
# Guards — rows that must keep main's behaviour
# ---------------------------------------------------------------------------


def test_pack_row_with_unit_price_unchanged(products):
    product = products["60090"]
    assert product.quantity == "0,7"
    assert product.unit == "PAK"
    assert product.price == Decimal("2.45")
    assert product.unit_price == Decimal("0.25")


def test_kom_row_with_unit_price_unchanged(products):
    # Tray notation present, but the chain publishes a unit price.
    product = products["509102"]
    assert product.quantity == "0,13"
    assert product.unit_price == Decimal("19.23")


def test_meat_row_with_real_weight_unchanged(products):
    # Constraint: meat rows with real NETO weights keep their quantity.
    product = products["40479"]
    assert product.quantity == "0,4"
    assert product.unit_price == Decimal("6.05")


def test_kg_row_unchanged(products):
    product = products["471045"]
    assert product.quantity == "1,0"
    assert product.unit == "KG"
    assert product.unit_price == Decimal("17.9")


def test_kom_row_without_tray_notation_unchanged(products):
    # Placeholder NETO and no unit price, but no tray notation in the name:
    # the notation guard keeps the published quantity.
    product = products["30569"]
    assert product.quantity == "0,08"
    assert product.price == Decimal("0.45")
