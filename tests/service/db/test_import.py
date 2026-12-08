import asyncio
import importlib
from datetime import date, datetime
from decimal import Decimal

import pytest

from service.db.models import ChainProduct

# "import" is a keyword, so the module can't be imported with a statement
importer = importlib.import_module("service.db.import")

OLD_HEADER = (
    "store_id,product_id,price,unit_price,best_price_30,anchor_price,special_price"
)
NEW_HEADER = OLD_HEADER + ",available,special_sale_type,anchor_price_date"


class _FakeDatabase:
    def __init__(self):
        self.prices = []
        self.eans = []
        self.chain_products = []

    async def add_many_prices(self, prices):
        self.prices.extend(prices)
        return len(prices)

    async def get_product_barcodes(self):
        return {}

    async def get_chain_product_map(self, chain_id):
        return {p.code: i for i, p in enumerate(self.chain_products, 1)}

    async def get_chain_products(self, chain_id):
        # Mirrors PostgresDatabase.get_chain_products: {code: row-dict} of the
        # stored chain_products for this chain (issue #43 new-or-changed check).
        return {
            p.code: p.to_dict() for p in self.chain_products if p.chain_id == chain_id
        }

    async def add_ean(self, ean):
        self.eans.append(ean)
        return len(self.eans)

    async def add_many_chain_products(self, products):
        self.chain_products.extend(products)
        return len(products)


@pytest.fixture
def db(monkeypatch):
    fake = _FakeDatabase()
    monkeypatch.setattr(importer, "db", fake)
    return fake


def _import(tmp_path, *lines):
    path = tmp_path / "prices.csv"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return asyncio.run(
        importer.process_prices(
            date(2026, 11, 17),
            path,
            chain_id=1,
            store_map={"S1": 10},
            chain_product_map={"P1": 20, "P2": 21, "P3": 22},
        )
    )


def test_new_columns_are_imported(db, tmp_path):
    _import(
        tmp_path,
        NEW_HEADER,
        "S1,P1,1.29,1.29,,1.19,0.99,1,Akcija,2025-05-02",
        "S1,P2,2.49,2.49,,,,0,,",
        "S1,P3,3.99,3.99,,,,,,",
    )

    p1, p2, p3 = db.prices
    assert (p1.available, p1.special_sale_type, p1.anchor_price_date) == (
        True,
        "Akcija",
        date(2025, 5, 2),
    )
    assert p1.anchor_price == Decimal("1.19")
    assert (p2.available, p2.special_sale_type, p2.anchor_price_date) == (
        False,
        None,
        None,
    )
    assert (p3.available, p3.special_sale_type, p3.anchor_price_date) == (
        None,
        None,
        None,
    )


def test_archives_without_new_columns_still_import(db, tmp_path):
    _import(tmp_path, OLD_HEADER, "S1,P1,1.29,1.29,,1.19,0.99")

    [price] = db.prices
    assert price.special_price == Decimal("0.99")
    assert (price.available, price.special_sale_type, price.anchor_price_date) == (
        None,
        None,
        None,
    )


def test_product_with_a_too_long_barcode_is_skipped(db, tmp_path, caplog):
    # ZooCity, 2026-11-26: the product name in the code column, no barcode
    name = "Hunter oprsnica za pse Aalborg Mixed tamnosmeđa/siva"
    path = tmp_path / "products.csv"
    path.write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n"
        "10045,3182550728102,Royal Canin Chihuahua,,,KG,\n"
        f"{name},zoocity:{name},{name},Hunter,,,\n",
        encoding="utf-8",
    )

    with caplog.at_level("WARNING", logger=importer.logger.name):
        product_map = asyncio.run(importer.process_products(path, 1, "zoocity", {}))

    assert list(product_map) == ["10045"]
    assert db.eans == ["3182550728102"]
    # refs cjena-hr#717: the drop is never silent — per-row + total warnings.
    assert any("dropped" in r.message.lower() for r in caplog.records)


def test_barcode_at_exactly_50_chars_is_kept(db, tmp_path, caplog):
    # Boundary: a cleaned barcode of exactly MAX_BARCODE_LENGTH (50) fits
    # products.ean VARCHAR(50) and must be imported, not dropped. A barcode
    # containing ":" is returned verbatim by clean_barcode, so its length is
    # what we control here.
    code50 = "z" * 49 + ":"  # 50 chars, contains ":" -> kept verbatim
    assert len(code50) == 50
    path = tmp_path / "products.csv"
    path.write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n"
        f"p1,{code50},Prod,,,KG,\n",
        encoding="utf-8",
    )

    with caplog.at_level("WARNING", logger=importer.logger.name):
        product_map = asyncio.run(importer.process_products(path, 1, "zoo", {}))

    assert list(product_map) == ["p1"]
    assert db.eans == [code50]
    assert not any("dropped" in r.message.lower() for r in caplog.records)


def test_barcode_at_51_chars_is_dropped_with_warning(db, tmp_path, caplog):
    # Boundary: one char over MAX_BARCODE_LENGTH (51) cannot be stored and is
    # dropped, with a per-row + total warning (refs cjena-hr#717).
    code51 = "z" * 50 + ":"  # 51 chars, contains ":" -> kept verbatim, too long
    assert len(code51) == 51
    path = tmp_path / "products.csv"
    path.write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n"
        f"p1,{code51},Prod,,,KG,\n",
        encoding="utf-8",
    )

    with caplog.at_level("WARNING", logger=importer.logger.name):
        product_map = asyncio.run(importer.process_products(path, 1, "zoo", {}))

    assert list(product_map) == []
    assert db.eans == []
    assert any(
        "51 chars" in r.message or "over the 50-char limit" in r.message
        for r in caplog.records
    )


def test_stale_duplicate_row_does_not_overwrite_stored_row(db, tmp_path):
    """Issue #100 P2: the within-file dedupe must run BEFORE the
    unchanged-row filter, not after.

    The file carries code P1 twice: a STALE earlier row (B, different name
    and barcode) and a LATER row (A) identical to what is already stored.
    Last-row-wins dedupe must pick A; the filter must then see A as
    unchanged and write nothing, leaving the stored row untouched.

    With the pre-fix order (filter first, dedupe last) the stale B row
    passed the filter (it differs from stored A) and the dedupe then kept
    it, so B was written OVER the stored A — persisting stale product
    metadata. Falsification: on the pre-fix code B is written and the
    assertions below fail.
    """
    # Stored row A: barcode 1234567890123 -> global product 42.
    stored = ChainProduct(
        chain_id=1,
        product_id=42,
        code="P1",
        name="Mlijeko whole full 1L",
        brand="Vindi",
        category="Mlijeko",
        unit="L",
        quantity="1",
    )
    db.chain_products.append(stored)
    barcodes = {"1234567890123": 42}

    path = tmp_path / "products.csv"
    path.write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n"
        # B: stale earlier row — different barcode AND different metadata.
        "P1,9999999999999,Stara markacija,Brenda,stara,komp,0.5\n"
        # A: later row — identical to the stored row (same barcode, same
        # metadata). This is the row the last-row-wins dedupe must keep.
        "P1,1234567890123,Mlijeko whole full 1L,Vindi,Mlijeko,L,1\n",
        encoding="utf-8",
    )

    asyncio.run(importer.process_products(path, 1, "testchain", barcodes))

    # Nothing may be written: the winning row A is unchanged, so the stale
    # B row must never reach add_many_chain_products (pre-fix: B is written).
    assert len(db.chain_products) == 1, (
        "stale duplicate row was written over the stored row; wrote: "
        f"{db.chain_products[1:]!r}"
    )
    assert db.chain_products[0] is stored
    assert db.eans == [], f"stale row registered a new EAN: {db.eans!r}"


def test_duplicate_code_last_row_wins_is_written(db, tmp_path):
    """Companion to the #100 P2 test: when the file carries the same code
    twice and BOTH rows differ from the stored row, the LAST row must be
    the one written (last-row-wins dedupe, issue #65 territory). Passes on
    the pre-fix code too — it pins the semantics the reorder must preserve.
    """
    stored = ChainProduct(
        chain_id=1,
        product_id=7,
        code="P1",
        name="Stara",
        brand="B1",
        category="C1",
        unit="U1",
        quantity="Q1",
    )
    db.chain_products.append(stored)
    barcodes = {"1111111111111": 7}

    path = tmp_path / "products.csv"
    path.write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n"
        "P1,2222222222222,Prvi,B1,C1,U1,Q1\n"
        "P1,3333333333333,Drugi,B2,C2,U2,Q2\n",
        encoding="utf-8",
    )

    asyncio.run(importer.process_products(path, 1, "testchain", barcodes))

    # Exactly one row is written, and it is the LAST one (row 2).
    assert len(db.chain_products) == 2, db.chain_products
    assert db.chain_products[-1].name == "Drugi"
    assert db.eans == ["3333333333333"], db.eans


def test_a_failing_chain_does_not_stop_the_import(db, tmp_path, monkeypatch):
    for code in ("konzum", "zoocity", "spar"):
        (tmp_path / code).mkdir()
    imported = []
    stats = []

    async def process_chain(price_date, chain_dir, barcodes):
        if chain_dir.name == "zoocity":
            raise ValueError("value too long")
        imported.append(chain_dir.name)

    async def compute_stats(price_date):
        stats.append(price_date)

    monkeypatch.setattr(importer, "process_chain", process_chain)
    monkeypatch.setattr(importer, "compute_stats", compute_stats)

    failed = asyncio.run(importer._import(tmp_path, datetime(2026, 11, 26)))

    assert failed == ["zoocity"]
    assert sorted(imported) == ["konzum", "spar"]
    assert stats == [datetime(2026, 11, 26)]
