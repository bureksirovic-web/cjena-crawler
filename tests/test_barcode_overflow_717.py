"""Issue #717: over-length barcodes must still be skipped, but no longer
silently — each drop gets a WARNING naming the chain, product_id and the
barcode length, and the counter is surfaced in the import summary next to
the to_write/shortfall report. Behavior is unchanged: the row is skipped.
"""

import asyncio
import importlib
import logging

import pytest

# "import" is a keyword, so the module can't be imported with a statement
importer = importlib.import_module("service.db.import")

LONG_BARCODE = "1" * 51  # 51 chars > MAX_BARCODE_LENGTH (50)


class _FakeDatabase:
    def __init__(self, inserts_offset=0):
        self.eans = []
        self.chain_products = []
        # inserts_offset < 0 makes add_many_chain_products under-report, to
        # exercise the shortfall-warning path (issue #717).
        self.inserts_offset = inserts_offset

    async def get_product_barcodes(self):
        return {}

    async def get_chain_product_map(self, chain_id):
        return {p.code: i for i, p in enumerate(self.chain_products, 1)}

    async def get_chain_products(self, chain_id):
        return {
            p.code: p.to_dict() for p in self.chain_products if p.chain_id == chain_id
        }

    async def add_ean(self, ean):
        self.eans.append(ean)
        return len(self.eans)

    async def add_many_chain_products(self, products):
        self.chain_products.extend(products)
        return max(0, len(products) + self.inserts_offset)


@pytest.fixture
def db(monkeypatch):
    fake = _FakeDatabase()
    monkeypatch.setattr(importer, "db", fake)
    return fake


def _write_products(tmp_path):
    path = tmp_path / "products.csv"
    path.write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n"
        # Well-formed row: must import.
        "OK1,3182550728102,Royal Canin Chihuahua,,,KG,\n"
        # Over-length barcode: 51 digits, must be SKIPPED (behavior kept).
        f"BAD1,{LONG_BARCODE},Overlong internal code,,,KG,\n",
        encoding="utf-8",
    )
    return path


def test_overlong_barcode_row_still_skipped_and_logged(db, tmp_path, caplog):
    path = _write_products(tmp_path)

    with caplog.at_level(logging.WARNING, logger="importer"):
        product_map = asyncio.run(importer.process_products(path, 1, "testchain", {}))

    # Behavior unchanged: the over-length row is skipped, the good row lands.
    assert list(product_map) == ["OK1"]
    assert [p.code for p in db.chain_products] == ["OK1"]
    assert db.eans == ["3182550728102"]

    # Per-row WARNING names the chain, the product_id and the barcode length.
    per_row = [
        r
        for r in caplog.records
        if "skipped product" in r.message and "BAD1" in r.message
    ]
    assert per_row, f"no per-row skip warning logged; got: {caplog.text!r}"
    msg = per_row[0].message
    assert "testchain" in msg
    assert str(len(LONG_BARCODE)) in msg  # the truncated barcode length
    assert per_row[0].levelno == logging.WARNING

    # Summary: the counter is surfaced (1 skipped row) in the summary log.
    summary = [r for r in caplog.records if "skipped 1 product" in r.message]
    assert summary, f"summary does not reflect skipped counter; got: {caplog.text!r}"
    assert summary[0].levelno == logging.WARNING


def test_shortfall_warning_accounts_for_skipped_rows(monkeypatch, tmp_path, caplog):
    fake = _FakeDatabase(inserts_offset=-1)  # under-report inserts by one row
    monkeypatch.setattr(importer, "db", fake)
    path = _write_products(tmp_path)

    with caplog.at_level(logging.WARNING, logger="importer"):
        asyncio.run(importer.process_products(path, 1, "testchain", {}))

    shortfall = [
        r
        for r in caplog.records
        if "Expected to write" in r.message and "but" in r.message
    ]
    assert shortfall, f"no shortfall warning logged; got: {caplog.text!r}"
    # The shortfall warning must name the dropped rows (issue #717).
    assert "skipped earlier" in shortfall[0].message
    assert "1 row(s) were skipped" in shortfall[0].message


def test_no_skip_log_when_all_barcodes_fit(db, tmp_path, caplog):
    path = tmp_path / "products.csv"
    path.write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n"
        "OK1,3182550728102,Royal Canin Chihuahua,,,KG,\n",
        encoding="utf-8",
    )

    with caplog.at_level(logging.WARNING, logger="importer"):
        product_map = asyncio.run(importer.process_products(path, 1, "testchain", {}))

    assert list(product_map) == ["OK1"]
    assert "skipped" not in caplog.text.lower()
