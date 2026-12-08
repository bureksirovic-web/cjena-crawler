"""Regression tests for the central prices.csv dedupe (issue #65).

prices.csv must carry at most one row per (store_id, product_id): the first
row in add order wins, matching the importer's ON CONFLICT DO NOTHING, so
the file row count equals the DB row count (gate rule 7 import_fidelity).
"""

import csv
from decimal import Decimal

import pytest

from crawler.store.models import Product, Store
from crawler.store.output import PRICE_COLUMNS, ChainWriter


def _product(product_id: str, price: str, **kwargs) -> Product:
    return Product(
        product="Mlijeko",
        product_id=product_id,
        brand="Dukat",
        quantity="1",
        unit="l",
        price=Decimal(price),
        unit_price=Decimal(price),
        barcode="3850102030405",
        category="Mlijeko",
        **kwargs,
    )


def _store(store_id: str, items: list[Product]) -> Store:
    return Store(
        chain="testchain",
        store_id=store_id,
        name=f"Store {store_id}",
        store_type="supermarket",
        city="Osijek",
        street_address="Ulica 1",
        items=items,
    )


def _read_prices(path) -> list[list[str]]:
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    assert rows[0] == PRICE_COLUMNS
    return rows[1:]


def test_identical_duplicate_rows_collapse_to_one(tmp_path):
    # (a) The same product listed twice with identical values: one row out.
    writer = ChainWriter(tmp_path / "testchain")
    writer.add(_store("030", [_product("1", "1.29"), _product("1", "1.29")]))
    writer.finish()

    rows = _read_prices(tmp_path / "testchain" / "prices.csv")
    assert len(rows) == 1
    assert rows[0][1] == "1"  # product_id column
    assert writer.n_prices == 1
    assert writer.n_dups_identical == 1
    assert writer.n_dups_differing == 0


def test_value_differing_duplicate_rows_collapse_first_wins(tmp_path):
    # (b) The same product_id twice with different values: the FIRST row
    # added wins, as ON CONFLICT DO NOTHING does at import.
    writer = ChainWriter(tmp_path / "testchain")
    writer.add(
        _store(
            "030",
            [_product("1068", "2.49"), _product("1068", "2.09")],
        )
    )
    writer.finish()

    rows = _read_prices(tmp_path / "testchain" / "prices.csv")
    assert len(rows) == 1
    assert rows[0][2] == "2.49"  # price column: the first row's value
    assert writer.n_prices == 1
    assert writer.n_dups_identical == 0
    assert writer.n_dups_differing == 1


def test_duplicate_across_two_adds_of_same_store_id_first_wins(tmp_path):
    # The same store_id added twice (two part files): the first occurrence
    # of the key wins, matching file order at import.
    writer = ChainWriter(tmp_path / "testchain")
    writer.add(_store("030", [_product("1", "1.29")]))
    writer.add(_store("030", [_product("1", "0.99"), _product("2", "2.50")]))
    writer.finish()

    rows = _read_prices(tmp_path / "testchain" / "prices.csv")
    assert len(rows) == 2
    by_product = {row[1]: row for row in rows}
    assert by_product["1"][2] == "1.29"  # first add wins
    assert by_product["2"][2] == "2.50"
    assert writer.n_prices == 2
    assert writer.n_dups_differing == 1
    assert writer.n_dups_identical == 0


def test_no_duplicate_archive_passes_through_unchanged(tmp_path):
    # (c) Clean input: every row kept, in the same order, no dupes counted.
    writer = ChainWriter(tmp_path / "testchain")
    writer.add(
        _store(
            "030", [_product("3", "3.00"), _product("1", "1.00"), _product("2", "2.00")]
        )
    )
    writer.finish()

    rows = _read_prices(tmp_path / "testchain" / "prices.csv")
    # Sorted by product ID, as before the dedupe change.
    assert [row[1] for row in rows] == ["1", "2", "3"]
    assert [row[2] for row in rows] == ["1.00", "2.00", "3.00"]
    assert writer.n_prices == 3
    assert writer.n_dups_identical == 0
    assert writer.n_dups_differing == 0


def test_dedupe_is_deterministic(tmp_path):
    # (d) Same input written twice: byte-identical prices.csv.
    def items():
        return [
            _product("1", "1.29"),
            _product("1", "1.29"),  # identical dupe
            _product("2", "2.09"),
            _product("2", "2.49"),  # value-differing dupe
            _product("3", "3.00"),
        ]

    first = tmp_path / "run1" / "testchain"
    second = tmp_path / "run2" / "testchain"
    for path in (first, second):
        writer = ChainWriter(path)
        writer.add(_store("030", items()))
        writer.finish()

    assert (first / "prices.csv").read_bytes() == (second / "prices.csv").read_bytes()

    rows = _read_prices(first / "prices.csv")
    assert [row[1] for row in rows] == ["1", "2", "3"]
    assert rows[0][2] == "1.29"  # first of the identical pair
    assert rows[1][2] == "2.09"  # first of the value-differing pair


def test_dropped_dupes_are_logged(tmp_path, caplog):
    writer = ChainWriter(tmp_path / "testchain")
    writer.add(
        _store(
            "030", [_product("1", "1.29"), _product("1", "1.29"), _product("1", "0.99")]
        )
    )
    with caplog.at_level("INFO", logger="crawler.store.output"):
        writer.finish()

    message = caplog.text
    assert "duplicate (store_id, product_id) rows" in message
    assert "1 identical" in message
    assert "1 value-differing" in message


def test_products_csv_has_one_row_per_product_even_with_dupes(tmp_path):
    # products.csv is keyed by product_id already; dupes must not duplicate it.
    writer = ChainWriter(tmp_path / "testchain")
    writer.add(_store("030", [_product("1", "1.29"), _product("1", "0.99")]))
    writer.finish()

    with open(
        tmp_path / "testchain" / "products.csv", newline="", encoding="utf-8"
    ) as f:
        rows = list(csv.reader(f))
    assert len(rows) == 2  # header + one product
    assert rows[1][0] == "1"
    assert writer.n_products == 1


@pytest.mark.parametrize("price_a,price_b", [("1.29", "1.29"), ("2.49", "2.09")])
def test_first_wins_regardless_of_value_difference(tmp_path, price_a, price_b):
    # Whatever the values, the first row for a key is the one kept.
    writer = ChainWriter(tmp_path / "testchain")
    writer.add(_store("030", [_product("1", price_a), _product("1", price_b)]))
    writer.finish()

    rows = _read_prices(tmp_path / "testchain" / "prices.csv")
    assert len(rows) == 1
    assert rows[0][2] == price_a
