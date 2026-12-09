"""Regression tests for cjena-crawler#228 (pivac piece-sold egg rows).

pivac publishes "JAJA M 10/1" (2026-12-08 source CSV, verbatim below) with
NETO_KOLIČINA "0,01" in KOM and no CIJENA_ZA_JEDINICU_MJERE: the price
0,18 is the per-piece price — consistent with the 0,25/egg unit price the
same chain publishes on the comparable "JAJA M 10 komada*PIKO/pak" row —
but the row read downstream as a purchasable 10-pack priced 0,18 (the
meal comparison /projekti/obrok). The adapter normalizes piece-sold EGG
rows — an egg word ("JAJA"/"JAJE") as a standalone token in the name
(#229: the tray notation alone also matches bulbs, oil cans, fuses and
wipes, whose quantities are real pack counts), JEDINICA_MJERE=KOM, a tray
notation in the name ("N/1", "N komada"), a placeholder NETO below 1, and
no published unit price — to quantity "1": one purchasable piece at the
published price. The per-unit price is unchanged on every such row
(unit_price falls back to price either way); only the placeholder quantity
changes.

Rows with a published unit price, a non-KOM unit, no tray notation, no egg
word in the name, or a quantity that is not a placeholder fraction keep
their published quantity.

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
    # Same shape, but the price is the pack total (1,58–3,43 €); the per-unit
    # price stays the published price, the placeholder quantity becomes 1.
    "JAJA M 20 komada*PIVAC;60062;;0,2;KOM;2,64;NE;;3858884994949;;2,64",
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
    # #229 guard rows: NON-egg products that pass the pre-#229 gate (KOM,
    # tray notation, placeholder NETO, no published unit price). Their
    # published quantity is a real pack count, not a placeholder. Verbatim
    # from the 2026-12-08 source CSVs.
    # Bulb, 2-piece blister.
    "ŽARULJA MI3 12V 1,2W 2/1;00110;;0,01;KOM;1,1;NE;;3858888353353;;1,1",
    # Oil can.
    "ULJE ROWE HIGHTEC MULTI FORMULA 5W-40 1/1;00215;;0,001;KOM;8,0;NE;;4049339103958;;8,0",
    # Fuses, 10-piece blister ("10 KOM" notation).
    "OSIGURAČI MINI-GAR-BLISTER 10 KOM;00104;;0,01;KOM;6,9;NE;;3858888353377;;6,9",
    # Vape-adjacent: IQOS cleaning sticks.
    "ŠTAPIĆI ZA ČIŠĆENJE 10/1 IQOS;64567;;0,01;KOM;9,99;NE;;5410706851458;;9,99",
    # "SJAJILA" contains the letters JAJ but is not the egg word: the egg
    # gate must be word-boundaried.
    "UNIQUE BOUTIQUE SET SJAJILA ZA USNE 5/1 U KUTIJI*KB;69680;KB;0,01;KOM;6,5;NE;;5056289425497;;6,5",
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


def test_pack_price_rows_keep_their_price_and_get_quantity_one(products):
    # "JAJA M 20 komada*PIVAC": the published 2,64 is the pack total, but
    # the placeholder NETO 0,2 is junk; the row becomes one purchasable
    # unit at the published price. The per-unit price is unchanged from
    # main (unit_price fell back to price before and after).
    product = products["60062"]
    assert product.quantity == "1"
    assert product.price == Decimal("2.64")
    assert product.unit_price == Decimal("2.64")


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


# ---------------------------------------------------------------------------
# #229 — non-egg rows keep their published quantity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "product_id,quantity",
    [
        # Bulb: "ŽARULJA MI3 12V 1,2W 2/1" is a 2-piece blister.
        ("00110", "0,01"),
        # Oil can: "ULJE ROWE HIGHTEC ... 1/1".
        ("00215", "0,001"),
        # Fuses: "OSIGURAČI MINI-GAR-BLISTER 10 KOM".
        ("00104", "0,01"),
        # Vape-adjacent: "ŠTAPIĆI ZA ČIŠĆENJE 10/1 IQOS".
        ("64567", "0,01"),
        # "SJAJILA" contains JAJ but is not the egg word.
        ("69680", "0,01"),
    ],
)
def test_non_egg_rows_keep_their_quantity(products, product_id, quantity):
    # cjena-crawler#229: every one of these rows passes the pre-#229 gate
    # (KOM, tray notation in the name, placeholder NETO below 1, no
    # published unit price), so before the fix they were rewritten to
    # quantity "1" and read downstream as single pieces at the pack price.
    # Their published quantity is a real pack count — the egg-word gate
    # keeps it. Measured over the 2026-12-08 source: 118 distinct rows
    # passed the pre-#229 gate, 109 of them non-egg.
    product = products[product_id]
    assert product.quantity == quantity
    assert product.unit == "KOM"
    # Prices untouched either way.
    assert product.price is not None
    assert product.unit_price == product.price
