from datetime import date
from decimal import Decimal

import pytest

from service.routers.v2 import _aggregate_chains


@pytest.fixture
def chain_row():
    def aggregate(name, raw_unit, quantity, price, *, chain="lidl", unit_price=None):
        cp = {
            "id": 1,
            "chain_id": 1,
            "code": "SKU-1",
            "name": name,
            "brand": None,
            "category": None,
            "unit": raw_unit,
            "quantity": quantity,
        }
        latest = {
            "chain_product_id": 1,
            "store_id": 1,
            "eff_price": Decimal(price) if price is not None else None,
            "unit_price": Decimal(unit_price) if unit_price is not None else None,
            "price_date": date(2026, 12, 6),
        }
        return _aggregate_chains([cp], [latest], {1: chain})[chain][0]

    return aggregate


@pytest.mark.parametrize(
    ("name", "raw_unit", "quantity", "price", "unit", "size", "display_price"),
    [
        ("Ledo grašak smrznuti XXL", "g (1kg)", "0,7", "2.39", "kg", 0.7, "3.41"),
        ("ABC UHT Mlijeko 2,8%", "l (1 L)", "1", "0.89", "L", 1, "0.89"),
        ("Pahulje", "kom", "1,0000", "1.99", "kom", 1, "1.99"),
        ("Kava", "g", "250", "4.40", "kg", 0.25, "17.60"),
    ],
)
def test_167_known_pack_gets_unit_price(
    chain_row, name, raw_unit, quantity, price, unit, size, display_price
):
    row = chain_row(name, raw_unit, quantity, price)
    assert row["raw_unit"] == raw_unit
    assert (row["quantity"], row["unit"]) == (quantity, unit)
    assert row["base_quantity"] == size
    assert row["unit_price_min"] == pytest.approx(row["min_price"] / size)
    assert f"{row['unit_price_min']:.2f}" == display_price


def test_167_known_pack_without_price(chain_row):
    row = chain_row("Mlijeko", "l (1 L)", "1", None)
    assert row["base_quantity"] == 1
    assert row["unit_price_min"] is None


@pytest.mark.parametrize(
    ("chain", "name", "raw_unit", "quantity", "price", "count"),
    [
        (
            "kaufland",
            "Pampers premium pelene VP maxi 52/1",
            "KOM",
            "1,550",
            "23.29",
            52,
        ),
        (
            "konzum",
            "PEL PAMPERS PREMIUM MAXI 4 7-18KG 52/1",
            "ko",
            "52.00",
            "15.99",
            52,
        ),
        ("bipa", "PAMPERS PREMIUM CARE MAXI PLUS 52KOM 4+", "ST", None, "20.25", 52),
        ("konzum", "VL MARAMICE PAMPERS SENS 5X52", "ko", "260.42 ko", "7.85", 260),
        ("spar", "JAJA 10/1", "kom", "0,01", "2.45", 10),
        ("ntl", "PELENE DJEČJE 11-18 kg 52 kom", "kom", "52", "13.99", 52),
        ("kaufland", "Becutan Maramice vlažne 3x48 kom", "KOM", "0,742", "3.35", 144),
        (
            "kaufland",
            "Violeta Pelene AirDry5 11-25kg 104/1_OC",
            "KOM",
            "3,630",
            "19.99",
            104,
        ),
        ("plodine", "NATREEN TABLETE 32 G 500 KOM", "KOM", "0,032 KG", "4.99", 500),
    ],
)
def test_173_named_piece_count_wins(
    chain_row, chain, name, raw_unit, quantity, price, count
):
    row = chain_row(name, raw_unit, quantity, price, chain=chain)
    assert row["unit"] == "kom"
    assert row["base_quantity"] == count
    assert row["unit_price_min"] == pytest.approx(row["min_price"] / count)


@pytest.mark.parametrize(
    ("name", "raw_unit", "quantity"),
    [
        ("Violeta Baby pelene Maxi 4 (7-18kg)", "kom (1 kom)", "2,101"),
        ("Pelene Violeta Maxi", "kom", "2,101"),
        ("TABLETE ZA PRANJE POSUĐA", "g (1kg)", "1,02"),
        ("CERESIT STOP VLAZI REFILL TBL.2X450G", "GR", None),
        ("POKLON VREĆICA AC 24X20 cm", "kom", None),
    ],
)
def test_173_missing_count_does_not_use_weight_or_dimensions(
    chain_row, name, raw_unit, quantity
):
    row = chain_row(name, raw_unit, quantity, "4.99")
    assert (row["quantity"], row["unit"]) == (None, "kom")
    assert row["raw_unit"] == raw_unit
    assert row["base_quantity"] is None
    assert row["unit_price_min"] is None


def test_173_reliable_retailer_piece_count_is_published(chain_row):
    row = chain_row("Pelene Violeta Maxi", "kom (1 kom)", "52", "15.99")
    assert (row["quantity"], row["unit"]) == ("52", "kom")
    assert row["base_quantity"] == 52
    assert row["unit_price_min"] == pytest.approx(15.99 / 52)


def test_173_egg_dye_still_has_unit_price_by_weight(chain_row):
    row = chain_row("Boja za jaja,12g,u kapsulama", "KOM", "0,018", "0.94")
    assert row["unit"] == "kg"
    assert row["base_quantity"] == 0.012
    assert row["unit_price_min"] == pytest.approx(0.94 / 0.012)
