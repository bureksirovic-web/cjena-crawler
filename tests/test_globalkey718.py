"""Issue #718: degenerate rows (empty product_id, non-GTIN raw barcode)
must not keep the raw string as a GLOBAL cross-chain key.

Before the fix, clean_barcode returned such rows UNCHANGED, so the same raw
string (e.g. "N/A", "0000") at two chains flowed through product_map_key
unscoped into db.add_ean (UNIQUE on ean) and merged into ONE products row —
unrelated goods from different chains sharing one identity and mixed prices.

The fix namespaces the raw barcode with the chain code
(``f"{chain_code}:{raw_barcode}"``), so the same raw string at two chains
yields two different keys and two products rows. Valid GTIN rows and
":"-prefixed synthetic codes must be unchanged (no regression).
"""

import asyncio
import importlib

import pytest

from service.db.models import ChainProduct

# "import" is a keyword, so the module can't be imported with a statement
importer = importlib.import_module("service.db.import")


class _FakeDatabase:
    def __init__(self):
        self.eans = []
        self.chain_products = []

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
        return len(products)


@pytest.fixture
def db(monkeypatch):
    fake = _FakeDatabase()
    monkeypatch.setattr(importer, "db", fake)
    return fake


def _write_products(tmp_path, name, *rows):
    path = tmp_path / name
    path.write_text(
        "product_id,barcode,name,brand,category,unit,quantity\n" + "".join(rows),
        encoding="utf-8",
    )
    return path


def test_degenerate_barcode_is_chain_scoped_not_global(db, tmp_path):
    """The SAME raw barcode with an EMPTY product_id at TWO chains must
    produce two DIFFERENT cleaned keys — no merge.

    Falsification: on the pre-fix code both chains register the bare raw
    string "N/A" via add_ean, the keys are equal and the assertion below
    fails.
    """
    barcodes: dict[str, int] = {}

    path_a = _write_products(
        tmp_path,
        "a.csv",
        ",N/A,Proizvod A,BrendA,,kom,\n",  # empty product_id, degenerate barcode
    )
    path_b = _write_products(
        tmp_path,
        "b.csv",
        ",N/A,Proizvod B,BrendB,,kom,\n",  # same degenerate barcode, other chain
    )

    asyncio.run(importer.process_products(path_a, 1, "chainA", barcodes))
    asyncio.run(importer.process_products(path_b, 2, "chainB", barcodes))

    # Two distinct global products: the raw string is namespaced per chain.
    assert sorted(barcodes) == ["chainA:N/A", "chainB:N/A"], barcodes
    assert sorted(db.eans) == ["chainA:N/A", "chainB:N/A"], db.eans
    assert len(set(db.eans)) == 2, db.eans
    # And two separate chain_products rows with different product ids.
    assert len(db.chain_products) == 2, db.chain_products
    ids = {p.product_id for p in db.chain_products}
    assert len(ids) == 2, db.chain_products


def test_valid_gtin_row_is_unchanged(db, tmp_path):
    """No regression: a valid GTIN (len>=8, digits) keeps its bare global
    key, identical across chains — the same GTIN IS the same product."""
    barcodes: dict[str, int] = {}

    path = _write_products(
        tmp_path,
        "gtin.csv",
        "P1,3182550728102,Royal Canin,Brenda,,KG,\n",
    )
    asyncio.run(importer.process_products(path, 1, "testchain", barcodes))

    assert db.eans == ["3182550728102"], db.eans
    assert barcodes == {"3182550728102": 1}, barcodes


def test_colon_prefixed_row_is_unchanged(db, tmp_path):
    """No regression: a ':'-prefixed synthetic code passes through verbatim
    and keeps its global key."""
    barcodes: dict[str, int] = {}

    path = _write_products(
        tmp_path,
        "colon.csv",
        "P1,zoocity:hunter-oprsnica,Hunter oprsnica,Hunter,,,\n",
    )
    asyncio.run(importer.process_products(path, 1, "zoocity", barcodes))

    assert db.eans == ["zoocity:hunter-oprsnica"], db.eans
    assert barcodes == {"zoocity:hunter-oprsnica": 1}, barcodes


def test_degenerate_row_with_product_id_still_uses_product_id(db, tmp_path):
    """Existing behaviour pinned: when product_id IS present, the chain
    code + product_id key is used (unchanged by the #718 fix)."""
    barcodes: dict[str, int] = {}

    path = _write_products(
        tmp_path,
        "pid.csv",
        "P9,N/A,Proizvod,Brenda,,kom,\n",
    )
    asyncio.run(importer.process_products(path, 1, "testchain", barcodes))

    assert db.eans == ["testchain:P9"], db.eans
    assert isinstance(db.chain_products[0], ChainProduct)
