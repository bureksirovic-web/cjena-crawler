"""Regression fixtures for the search and notebook cases in cjena-hr #986."""

from decimal import Decimal

import pytest

from service.listing_queries import fold_name, listing_rules
from service.pack_size import QuantityFamily, canonicalise_pack, is_notebook


@pytest.mark.parametrize(
    ("query", "accepted", "rejected"),
    [
        ("televizor", "LED televizor 55", ["Teleće tripice.", "Nosač za televizor"]),
        (
            "brisač za auto",
            "Brisač vjetrobrana Bosch 550 mm",
            [
                "Spužva za auto",
                "Brisač poda 55 cm",
                "Brisač za bijelu ploču",
                "Brisač magnetni",
            ],
        ),
        (
            "bicikl",
            "Bicikl Dinamic ženski ruž. košarica",
            [
                "Lokot za bicikl",
                "Bicikl multi tool",
                "Mala lutka na biciklu",
                "Evi i bicikl 7151",
                "A je to biciklisti",
            ],
        ),
        ("bicikl", "Viento Balans bicikl cijan", []),
        (
            "sveska",
            "BILJ. A5/B S LINE 1 52 L",
            ["Podravka Alpska juha", "Svet 24", "Biljni napitak"],
        ),
        ("biljeznica", "Bilježnica A4 kocke 60L", ["Svemir", "Svinjska lopatica"]),
    ],
)
def test_986_listing_intent(query, accepted, rejected):
    rules = listing_rules(query)
    assert rules.anchor
    assert rules.anchor in fold_name(accepted)
    assert rules.accepts(accepted, None)
    assert all(not rules.accepts(name, None) for name in rejected)


@pytest.mark.parametrize(
    ("name", "quantity"),
    [
        ("BILJ. A5/B S LINE 1 52 L", "1.52 L"),
        ("BILJ. A4/D S-LINE 2 52 L", "52 L"),
        ("BILJEŽNICA A5/B S LINE 1,52L, P10/120", "1.52 L"),
        ("BILJEŽNICA A-5 52L KARO MAR-MAR OTP", "52 L"),
    ],
)
def test_986_notebook_sheet_counts_are_priced_per_notebook(name, quantity):
    from service.routers.v2 import _aggregate_chains, _product_payload

    cp = {
        "id": 1,
        "chain_id": 1,
        "product_id": 1,
        "code": "001",
        "name": name,
        "quantity": quantity,
        "unit": "L",
        "brand": None,
        "category": None,
    }
    from test_packunit598 import _latest_row

    latest = _latest_row(regular=Decimal("0.66"), unit_price=Decimal("0.434"), cp_id=1)
    (row,) = _aggregate_chains([cp], [latest], {1: "ntl"})["ntl"]
    product = _product_payload(
        dict(cp, ean="3831119440121", quantity=Decimal("52")), [row]
    )
    assert (row["unit"], row["base_quantity"], row["unit_price_min"]) == (
        "kom",
        1.0,
        0.66,
    )
    assert row["quantity"] is None
    assert (product["unit"], product["quantity"]) == ("kom", None)


def test_986_preserves_explicit_notebook_multipacks_and_beverage_volume():
    notebooks = canonicalise_pack("Bilježnica A4 52 L 5 kom", "52 L", "L")
    drink = canonicalise_pack("Mlijeko 1 L", "1 L", "L")
    assert (notebooks.family, notebooks.size) == (QuantityFamily.PIECE, Decimal(5))
    assert (drink.family, drink.size) == (QuantityFamily.VOLUME, Decimal(1))


# rev-207 Luna finding: "120 L" on a multipack is an explicit pack total,
# not sheets in one notebook. Reading it as a sheet count would reduce the
# pack to a single notebook and misprice it; the honest degradation is an
# untrusted pack (no unit-price label) until real evidence arrives.
@pytest.mark.parametrize(
    "name",
    ["BILJEŽNICA A4 120 L", "Bilježnica 120L multipack", "BILJEŽNICA 120 L"],
)
def test_986_multipack_litre_total_is_not_a_sheet_count(name):
    cp = canonicalise_pack(name, None, None)
    assert (cp.family, cp.size) != (QuantityFamily.PIECE, Decimal(1))
    assert not cp.trusted


# The observed sheet-count formats still reduce to one notebook: 40/52/60/100
# sheets (tests/fixtures/skolska_knjiga/ online CSV, "60L" and the joined
# "1,52L" import form).
@pytest.mark.parametrize(
    "name",
    [
        "BILJEŽNICA A5 52 L K",
        "BILJEŽNICA A4 100 L VK TU",
        "Bilježnica A4 kocke 60L",
        "BILJEŽNICA A5/B S LINE 1,52L",
    ],
)
def test_986_real_sheet_counts_still_reduce_to_one_notebook(name):
    cp = canonicalise_pack(name, None, None)
    assert (cp.family, cp.size, cp.trusted) == (
        QuantityFamily.PIECE,
        Decimal(1),
        True,
    )


# rev-207 S2: the bare "bilj." alternative over-matched Croatian retailer
# abbreviations for non-notebook goods (BILJ.ULJ., ZAČ.BILJ., BILJ.PRIP., ...),
# corrupting the pack-display contract. The lookahead must block those while
# keeping real notebooks ("BILJ. " dot+space, "bilježnica", "biljezn.").
_BILJ_ABBREVIATION_JUNK = [
    "TUNA EVA STEAK BILJ.ULJ.160 g",
    "ZAČ.BILJ.LOVOR LIST ŠAFRAM 50g",
    "1KG BILJ.PRIP.OKUS CHEDD SLICE",
    "BILJ.KRE.KUH.VEGG.SOJA 200 ml",
    "AVEO SAPUN S BILJ.ULJEM 100 g",
    "Alpenbauer eko bilj.bomboni mix 90 g",
    "PRIP.TEK.BILJ.MAST SB 500 ml",
]
_REAL_NOTEBOOK_NAMES = [
    "BILJ. A5/B S LINE 1 52 L",
    "Bilježnica A4 kocke 60L",
    "BILJEŽNICA A5/B S LINE 1,52L",
]


@pytest.mark.parametrize("name", _BILJ_ABBREVIATION_JUNK)
def test_986_bilj_abbreviation_is_not_a_notebook(name):
    assert not is_notebook(name)
    assert not listing_rules("biljeznica").accepts(name, None)


@pytest.mark.parametrize("name", _REAL_NOTEBOOK_NAMES)
def test_986_real_notebook_names_still_match(name):
    assert is_notebook(name)
    assert listing_rules("biljeznica").accepts(name, None)
