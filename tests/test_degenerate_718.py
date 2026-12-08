"""Issue #718 (S3): degenerate rows (no product_id, non-GTIN raw barcode)
must NOT keep the raw string as a GLOBAL cross-chain key.

A row whose barcode is not ":"-prefixed and not a valid GTIN shape
(``len >= 8 and isdigit``) fell through ``clean_barcode`` to
``f"{chain_code}:{product_id}"`` — but only when ``product_id`` was
non-empty. With an empty ``product_id`` the row was returned UNCHANGED:
the raw string ("", "N/A", "0000", a name fragment, ...) survived as the
barcode, flowed through ``product_map_key`` unscoped (``is_restricted``
is False for such strings) and landed in ``db.add_ean`` (UNIQUE on
``products.ean``). The SAME raw string at TWO chains resolved to ONE
global products row, merging unrelated goods.

The fix chain-scopes such barcodes in ``clean_barcode``
(``f"{chain_code}:{barcode}"``, the same synthetic convention restricted
codes get in #35) and logs a warning (the cjena-hr#717 logging pattern:
never silent). Empty barcodes keep the pre-#718 "no barcode" warning
path — the issue's proposed fix scopes only NON-empty degenerate values.

These tests are OFFLINE and DB-free: the wiring test monkeypatches
``importer.db`` with a fake that models the ``UNIQUE(products.ean)``
constraint in memory — the pattern tests/test_barcodes_restricted.py
uses. No live DB, no network, no skip markers.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
from pathlib import Path

import pytest

# "import" is a keyword, so the module can't be imported with a statement
importer = importlib.import_module("service.db.import")

# A genuine EAN-13: must keep its GLOBAL resolution (control case).
GENUINE = "3856003919491"


# ---------------------------------------------------------------------------
# Fake db: stand-in for the importer's db calls; models UNIQUE(products.ean).
# ---------------------------------------------------------------------------


class FakeDb:
    def __init__(self):
        self.products: dict[str, int] = {}
        self.added_eans: list[str] = []
        self.chain_product_rows: list = []
        self._next_id = 1000

    async def get_chain_product_map(self, chain_id: int) -> dict[str, int]:
        return {}

    async def get_chain_products(self, chain_id: int) -> dict:
        return {}

    async def add_ean(self, ean: str) -> int:
        self.added_eans.append(ean)
        if ean not in self.products:  # ON CONFLICT (ean): existing row wins
            self._next_id += 1
            self.products[ean] = self._next_id
        return self.products[ean]

    async def add_many_chain_products(self, rows) -> int:
        self.chain_product_rows.extend(rows)
        return len(rows)


def _write_products_csv(path: Path, rows: list[dict[str, str]]) -> None:
    header = "product_id,barcode,name,brand,category,unit,quantity"
    lines = [header]
    for r in rows:
        lines.append(
            ",".join(
                r.get(col, "")
                for col in (
                    "product_id",
                    "barcode",
                    "name",
                    "brand",
                    "category",
                    "unit",
                    "quantity",
                )
            )
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. The core regression proof: the same degenerate raw string at two chains
#    must NOT merge into one global product.
# ---------------------------------------------------------------------------


# "111111111111111" is 15 digits: longer than any valid GTIN (GTIN-14), so it
# is NOT a valid GTIN shape and must be treated as degenerate. Chosen over
# e.g. "123456789012345" because the latter's digits[1:3]="23" would be
# misread as a restricted-circulation prefix by common.barcodes._is_restricted
# (which classifies GTIN-14+ by the embedded GTIN-13, skipping the indicator).
@pytest.mark.parametrize(
    "degenerate", ["N/A", "0000", "ABC123", "12345", "111111111111111"]
)
def test_degenerate_barcode_not_merged_across_chains(tmp_path, monkeypatch, degenerate):
    fake = FakeDb()
    monkeypatch.setattr(importer, "db", fake)
    barcodes = fake.products  # the map _import shares across chains

    # Two chains, each with a row that has NO product_id and the SAME
    # degenerate raw barcode — unrelated goods that must stay separate.
    spar_csv = tmp_path / "spar_products.csv"
    _write_products_csv(
        spar_csv,
        [{"product_id": "", "barcode": degenerate, "name": "Spar good X"}],
    )
    konzum_csv = tmp_path / "konzum_products.csv"
    _write_products_csv(
        konzum_csv,
        [{"product_id": "", "barcode": degenerate, "name": "Konzum good Y"}],
    )

    asyncio.run(importer.process_products(spar_csv, 1, "spar", barcodes))
    asyncio.run(importer.process_products(konzum_csv, 2, "konzum", barcodes))

    # (a) the bare raw string never reaches add_ean as a global key
    #     (pre-fix bug: it did).
    assert degenerate not in fake.added_eans, (
        "degenerate raw barcode resolved through the bare global key (pre-fix bug)"
    )
    # (b) each chain got its OWN chain-scoped product.
    assert fake.added_eans.count(f"spar:{degenerate}") == 1
    assert fake.added_eans.count(f"konzum:{degenerate}") == 1

    spar_rows = [r for r in fake.chain_product_rows if r.chain_id == 1]
    konzum_rows = [r for r in fake.chain_product_rows if r.chain_id == 2]
    assert len(spar_rows) == 1 and len(konzum_rows) == 1
    assert spar_rows[0].product_id != konzum_rows[0].product_id, (
        "the two chains' degenerate rows were merged into one product"
    )
    # names stay chain-local (no mixed identity)
    assert spar_rows[0].name == "Spar good X"
    assert konzum_rows[0].name == "Konzum good Y"
    # the chain-scoped keys are what products.ean stores
    assert fake.products[f"spar:{degenerate}"] == spar_rows[0].product_id
    assert fake.products[f"konzum:{degenerate}"] == konzum_rows[0].product_id


def test_genuine_ean_with_empty_product_id_still_merges_globally(tmp_path, monkeypatch):
    # Control: the fix must NOT over-scope. A genuine GTIN with no
    # product_id keeps its global resolution (one product, shared id).
    fake = FakeDb()
    monkeypatch.setattr(importer, "db", fake)
    barcodes = fake.products

    spar_csv = tmp_path / "spar_products.csv"
    _write_products_csv(
        spar_csv, [{"product_id": "", "barcode": GENUINE, "name": "Real good"}]
    )
    konzum_csv = tmp_path / "konzum_products.csv"
    _write_products_csv(
        konzum_csv, [{"product_id": "", "barcode": GENUINE, "name": "Real good"}]
    )

    asyncio.run(importer.process_products(spar_csv, 1, "spar", barcodes))
    asyncio.run(importer.process_products(konzum_csv, 2, "konzum", barcodes))

    assert fake.added_eans.count(GENUINE) == 1, "genuine EAN lost global resolution"
    spar_rows = [r for r in fake.chain_product_rows if r.chain_id == 1]
    konzum_rows = [r for r in fake.chain_product_rows if r.chain_id == 2]
    assert spar_rows[0].product_id == konzum_rows[0].product_id


def test_empty_barcode_keeps_no_barcode_warning_path(tmp_path, monkeypatch, caplog):
    # Boundary: an EMPTY barcode with no product_id keeps the pre-#718
    # "Product has no barcode" warning path (the issue's proposed fix
    # scopes only NON-empty degenerate values).
    fake = FakeDb()
    monkeypatch.setattr(importer, "db", fake)
    barcodes = fake.products

    csv_path = tmp_path / "x_products.csv"
    _write_products_csv(csv_path, [{"product_id": "", "barcode": "", "name": "Junk"}])

    with caplog.at_level(logging.WARNING, logger="importer"):
        asyncio.run(importer.process_products(csv_path, 1, "spar", barcodes))

    assert "Product has no barcode" in caplog.text
    # the row is still imported (non-destructive), keyed "" as before
    assert fake.added_eans == [""]
    assert len(fake.chain_product_rows) == 1


def test_degenerate_row_logs_warning_not_silent(tmp_path, monkeypatch, caplog):
    # cjena-hr#717 logging pattern: a degenerate barcode is never handled
    # silently — the chain-scoping is logged with the raw value and target.
    fake = FakeDb()
    monkeypatch.setattr(importer, "db", fake)
    barcodes = fake.products

    csv_path = tmp_path / "x_products.csv"
    _write_products_csv(csv_path, [{"product_id": "", "barcode": "N/A", "name": "X"}])

    with caplog.at_level(logging.WARNING, logger="importer"):
        asyncio.run(importer.process_products(csv_path, 1, "spar", barcodes))

    assert "degenerate barcode" in caplog.text
    assert "chain-scoping" in caplog.text, "degenerate barcode handling was silent"


def test_degenerate_with_product_id_keeps_chain_code_key(tmp_path, monkeypatch):
    # Unchanged behaviour: a degenerate barcode WITH a product_id keeps the
    # existing chain:product_id scoping (the fix only touches the empty
    # product_id fall-through).
    fake = FakeDb()
    monkeypatch.setattr(importer, "db", fake)
    barcodes = fake.products

    csv_path = tmp_path / "x_products.csv"
    _write_products_csv(csv_path, [{"product_id": "77", "barcode": "N/A", "name": "X"}])

    asyncio.run(importer.process_products(csv_path, 1, "spar", barcodes))

    assert fake.added_eans == ["spar:77"]
