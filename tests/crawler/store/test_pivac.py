"""Regression tests for cjena-crawler#228 (pivac piece-sold egg rows).

pivac publishes "JAJA M 10/1" (2026-12-08 source CSV, verbatim below) with
NETO_KOLIČINA "0,01" in KOM and no CIJENA_ZA_JEDINICU_MJERE: the price
0,18 is the per-piece price — consistent with the 0,25/egg unit price the
same chain publishes on the comparable "JAJA M 10 komada*PIKO/pak" row —
but the row read downstream as a purchasable 10-pack priced 0,18 (the
meal comparison /projekti/obrok). The adapter normalizes EGG piece-sold
rows — name contains JAJA/JAJE as a word, JEDINICA_MJERE=KOM, a tray
notation in the name ("N/1", "N komada"), a placeholder NETO below 1,
and no published unit price — to quantity "1": one purchasable piece at
the published price. The per-unit price is unchanged on every such row
(unit_price falls back to price either way); only the placeholder
quantity changes.

Round 6 (Luna, PR #229) narrowed the normalization to egg rows only: the
same broad shape also matches non-egg products (a 10-pack of IQOS
sticks, a 3-pack of condoms, oil cans) where "N/1" or "N komada"
describes the pack contents rather than a single purchasable item.
Issue #228 is about egg pricing, so every NON-egg row keeps its
published quantity (main's behaviour, untouched); only egg rows are
normalized.

Egg pack-total rows keep their published quantity (Luna's S2 finding):
"JAJA M 20 komada*PIVAC" at 2,64 € (NETO 0,2) is a whole 20-pack, and
setting quantity "1" would claim one egg costs 2,64 €. On such rows
pivac encodes the pack count into NETO as count/100 (10→0,1; 20→0,2;
30→0,3), so the discriminator is NETO*100 equal to the integer count in
the tray notation (count >= 2), not the published price. A scan of the
2026-12-08 source CSVs (190 store files, 1,775,360 rows) confirms it:
of the 118 rows matching the broad shape, exactly the 9 egg rows reach
the discriminator — the 5 egg *PIVAC packs match count/100 and keep
their quantity, the 4 per-piece egg rows normalize to "1". The other 109
broad-shape rows are non-egg and keep their published quantity untouched.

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
    # Egg pack-total rows (Luna S2, PR #229): the published price is the
    # whole pack's total and NETO is count/100 (10 -> 0,1; 20 -> 0,2;
    # 30 -> 0,3). These egg rows keep their published quantity instead of
    # claiming one piece. Note the 10-pack egg row is "JAJA 10
    # komada*PIVAC" (no size letter), unlike the 20/30-pack rows.
    "JAJA 10 komada*PIVAC;60076;;0,1;KOM;1,58;NE;;3859890611196;;1,58",
    "JAJA M 20 komada*PIVAC;60062;;0,2;KOM;2,64;NE;;3858884994949;;2,64",
    "JAJA M 30 komada*PIVAC;60057;;0,3;KOM;3,43;NE;;;;3,43",
    "JAJA S 20 komada*PIVAC;60072;;0,2;KOM;2,24;NE;;3858884994932;;2,24",
    "JAJA S 30 komada*PIVAC;60067;;0,3;KOM;3,3;NE;;;;3,3",
    # Non-egg rows (Luna round-6 narrowing, PR #229): the broad piece-sold
    # shape also matches these, but issue #228 is about egg pricing, so
    # they keep their published quantity (main's behaviour, untouched).
    # ZEWA 10-roll toilet-paper pack: NETO 0,1 is 10/100 and the 3,3 € is
    # the pack total (comparable 10-roll packs publish ~0,3 €/roll with a
    # unit price) — kept because it is non-egg, not via the discriminator.
    "ZEWA DELUXE TP 3SL PURE WHITE 10/1;61898;;0,1;KOM;3,3;NE;;7322541171746;;3,3",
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
# #228 — egg piece-sold rows normalize to quantity 1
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


@pytest.mark.parametrize(
    "product_id,published_quantity,price",
    [
        # The egg *PIVAC pack rows the count/100 discriminator KEEPS on the
        # 2026-12-08 source (fix lane's measured scan; re-verified
        # independently): exactly these 5 egg rows match count/100. The
        # 10-pack egg row is "JAJA 10 komada*PIVAC" — no size letter. The
        # non-egg ZEWA 10-roll pack also matches count/100, but under the
        # round-6 narrowing it never reaches the discriminator (tested in
        # test_non_egg_rows_keep_published_quantity).
        ("60076", "0,1", Decimal("1.58")),  # JAJA 10 komada*PIVAC
        ("60062", "0,2", Decimal("2.64")),  # JAJA M 20 komada*PIVAC
        ("60057", "0,3", Decimal("3.43")),  # JAJA M 30 komada*PIVAC
        ("60072", "0,2", Decimal("2.24")),  # JAJA S 20 komada*PIVAC
        ("60067", "0,3", Decimal("3.3")),  # JAJA S 30 komada*PIVAC
    ],
)
def test_pack_total_rows_keep_published_quantity(
    products, product_id, published_quantity, price
):
    # Egg pack-total rows (Luna S2, PR #229): the published price is the
    # whole pack's total and NETO is count/100, so the row keeps its
    # published quantity. Normalizing to "1" would claim one piece costs
    # the pack total. Downstream can still derive a per-unit price as
    # price/quantity.
    product = products[product_id]
    assert product.quantity == published_quantity
    assert product.price == price
    assert product.unit_price == price


# The complete set of rows that keep their published quantity, pinned from
# the fix lane's measured scan of the 2026-12-08 source (190 store files,
# 1,775,360 rows). Under the round-6 egg-only narrowing the kept set has
# two mechanisms: the 5 egg *PIVAC packs keep via the count/100
# pack-total discriminator, and the non-egg ZEWA 10-roll pack keeps via
# main's untouched behaviour (non-egg rows are never normalized). Only
# the 4 per-piece egg rows normalize to "1". Evidence lives in the diff,
# not only in PR comments (Luna round-4 FIX).
KEPT_PACK_TOTAL_NAMES = {
    "60076": "JAJA 10 komada*PIVAC",
    "60062": "JAJA M 20 komada*PIVAC",
    "60057": "JAJA M 30 komada*PIVAC",
    "60072": "JAJA S 20 komada*PIVAC",
    "60067": "JAJA S 30 komada*PIVAC",
    "61898": "ZEWA DELUXE TP 3SL PURE WHITE 10/1",
}


def test_full_enumeration_of_kept_pack_total_rows(products):
    # Every kept row is the verbatim source row above and keeps its
    # published quantity (never normalized to "1").
    assert set(KEPT_PACK_TOTAL_NAMES) <= set(products)
    for product_id, name in KEPT_PACK_TOTAL_NAMES.items():
        product = products[product_id]
        assert product.product == name
        assert product.quantity != "1"
    # Only the egg piece-sold rows normalize (round-6 narrowing); every
    # non-egg row keeps its published quantity, gate-matched or not.
    normalized = {
        product_id
        for product_id, product in products.items()
        if product.quantity == "1"
    }
    assert normalized == {
        "60071",
        "60074",
        "60079",
        "60012",
    }
    assert not normalized & set(KEPT_PACK_TOTAL_NAMES)


# ---------------------------------------------------------------------------
# #229 round 6 — Luna's scope narrowing: normalization is limited to egg
# rows (issue #228 is about egg pricing). The broad piece-sold shape also
# matches non-egg products (IQOS sticks, condoms, oil cans) where "N/1"
# or "N komada" describes pack contents, not a single purchasable item;
# those rows keep main's published quantity untouched. Only egg rows are
# normalized, and within eggs the count/100 discriminator still protects
# pack-total rows (tested above).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "product_id,published_quantity,price",
    [
        # ZEWA 10-roll pack: 3,3 € is the pack total, NETO 0,1 = 10/100.
        # Non-egg, so kept by main's untouched behaviour — not via the
        # discriminator, which egg rows only reach.
        ("61898", "0,1", Decimal("3.3")),
        # Oil can (5/1 kantica), bulb blister (2/1), IQOS cleaning sticks
        # (10/1), condom pack (3/1, on special), kitchen-towel roll (NETO
        # 0,8 = weight), candy (1 KOM): all non-egg, all keep published.
        ("00316", "0,01", Decimal("32.0")),
        ("00111", "0,01", Decimal("1.1")),
        ("64567", "0,01", Decimal("9.99")),
        ("65014", "0,01", Decimal("1.09")),
        ("62208", "0,8", Decimal("4.1")),
        ("69847", "0,1", Decimal("0.5")),
    ],
)
def test_non_egg_rows_keep_published_quantity(
    products, product_id, published_quantity, price
):
    # Round-6 narrowing (Luna, PR #229): normalization is limited to egg
    # rows, so every non-egg row keeps its published quantity even when it
    # matches the broad piece-sold shape. Luna's IQOS/condom concern: a
    # "10/1" IQOS pack classified as quantity 1 at the full pack price —
    # no longer normalized, no longer a risk. The price and unit price are
    # untouched; with no published unit price the base falls unit_price
    # back to price.
    product = products[product_id]
    assert product.quantity == published_quantity
    assert product.unit == "KOM"
    assert product.price == pytest.approx(price)
    assert product.unit_price == pytest.approx(price)


def test_non_egg_on_special_row_keeps_special_price(products):
    # The DUREX row is on special (POSEBAN_OBLIK_PRODAJE=DA): the published
    # 1,09 is the sale price. Non-egg rows keep their published quantity
    # (round-6 narrowing), so quantity stays "0,01" and special_price is
    # undisturbed.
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


# ---------------------------------------------------------------------------
# #229 round 10 — Luna: restrict the pack-total discriminator to the *PIVAC
# family. The count/100 discriminator could keep a genuine piece-sold egg
# row that happens to carry a matching placeholder NETO; the exception is
# now limited to rows whose name is in the *PIVAC product family. Source
# scan of the 2026-12-08 price list (190 store files, 1,775,360 rows):
# exactly 950 egg rows match the count/100 discriminator shape, ALL are
# *PIVAC (5 distinct names), and zero non-PIVAC rows match — so the
# restriction is source-backed with zero regression.
# ---------------------------------------------------------------------------


def test_non_pivac_egg_row_with_matching_neto_normalizes_to_one():
    # Round-10 (Luna, PR #229): a genuine piece-sold egg row OUTSIDE the
    # *PIVAC family whose NETO happens to equal count/100 must still
    # normalize to "1". Before the fix the count/100 discriminator kept it
    # as a pack total (quantity "0,1"); after the fix the family check
    # gates the exception and the row falls through to "1".
    crawler = PivacCrawler()
    row = "JAJA M 10 komada*XYZ;99001;;0,1;KOM;0,18;NE;;9900100000001;;0,18"
    content = HEADER + "\n" + row + "\n"
    product = crawler.parse_csv(content, delimiter=";")[0]
    # One purchasable piece at the published price, not a kept pack total.
    assert product.quantity == "1"
    assert product.unit == "KOM"
    assert product.price == pytest.approx(Decimal("0.18"))
    assert product.unit_price == pytest.approx(Decimal("0.18"))


def test_pivac_egg_row_with_matching_neto_keeps_published_quantity():
    # The *PIVAC twin of the row above: same shape, same NETO=count/100,
    # but the name is in the *PIVAC family, so the discriminator still
    # fires and the row keeps its published quantity (a genuine pack total).
    crawler = PivacCrawler()
    row = "JAJA M 10 komada*PIVAC;99002;;0,1;KOM;1,58;NE;;9900200000002;;1,58"
    content = HEADER + "\n" + row + "\n"
    product = crawler.parse_csv(content, delimiter=";")[0]
    assert product.quantity == "0,1"
    assert product.price == pytest.approx(Decimal("1.58"))
