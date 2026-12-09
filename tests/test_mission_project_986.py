"""Regression fixtures for the search and notebook cases in cjena-hr #986."""

from decimal import Decimal

import pytest

from service.listing_queries import fold_name, listing_rules
from service.pack_size import QuantityFamily, canonicalise_pack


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
