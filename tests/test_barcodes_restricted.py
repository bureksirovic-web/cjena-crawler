"""Issue #35 (F02, S1): restricted-circulation barcodes must NOT be merged
through the GLOBAL cross-chain product map.

GS1 Restricted Circulation Numbers (RCN — in-store/region codes, 13-15 digit
codes outside the GS1 member ranges) are chain-internal identifiers: the same
digits at two retailers denote two DIFFERENT goods. Before the fix,
``service.db.import`` resolved every barcode through one global map keyed by
the code alone (``products.ean`` is UNIQUE), so retailer A's ``2001234500009``
and retailer B's ``2001234500009`` collapsed into a single "product".

The fix (``product_map_key`` in ``service.db.import`` + the public
``common.barcodes.is_restricted`` predicate) keeps restricted codes
chain-scoped (``chain:code`` key, raw digits preserved verbatim) while
genuine GS1/EAN codes keep their global resolution.

These tests are OFFLINE and DB-free: the wiring test monkeypatches
``importer.db`` with a fake that models the ``UNIQUE(products.ean)``
constraint in memory — exactly the pattern tests/test_freshness_import.py
uses. No live DB, no network, no skip markers.
"""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path

import pytest

from common.barcodes import is_restricted, normalize_barcode

# "import" is a keyword, so the module can't be imported with a statement
importer = importlib.import_module("service.db.import")

# A restricted-circulation (in-store) EAN-13: GS1 prefix 20-29. Two chains
# "reusing" these digits for different goods is the exact issue #35 scenario.
RESTRICTED = "2001234500009"
# A genuine EAN-13 outside the RCN ranges: must stay globally merged.
GENUINE = "3856003919491"


# ---------------------------------------------------------------------------
# 1. The predicate and the normalizer agree: restricted codes are detected
#    and their RAW DIGITS are preserved (normalize_barcode leaves them as-is).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "code",
    [
        "2001234500009",  # RCN-13, prefix 20
        "212345678901",  # number-system-2 UPC-A (random weight)
        "0212345678901",  # same, zero-padded
        "0412345678901",  # number-system-4 UPC-A (in-store)
        "20490970",  # RCN-8, leading digit 2
        "05449097",  # RCN-8, leading digit 0
    ],
)
def test_is_restricted_true_for_rcn(code):
    assert is_restricted(code) is True


@pytest.mark.parametrize(
    "code",
    [
        GENUINE,  # 38... EAN-13
        "54490970",  # GTIN-8, leading digit 5
        "3856003919491",
        "0024000011859",  # zero-padded UPC-A, number system 0 -> NOT restricted
        "konzum:01310151",  # synthetic chain code
        "12345",  # too short
        "ABC123",  # non-numeric
        None,
        "",
    ],
)
def test_is_restricted_false_for_non_rcn(code):
    assert is_restricted(code) is False


@pytest.mark.parametrize("code", [RESTRICTED, "20490970", "0212345678901"])
def test_raw_digits_preserved_by_normalize(code):
    # normalize_barcode must return the restricted code UNCHANGED (raw digits)
    assert normalize_barcode(code) == code
    # and the predicate must agree with the normalizer's own branch
    assert is_restricted(code) is True


# ---------------------------------------------------------------------------
# 2. product_map_key: restricted codes get DIFFERENT keys per chain (never
#    merged); genuine EANs get the SAME key everywhere (global resolution).
# ---------------------------------------------------------------------------


def test_restricted_code_not_merged_across_chains():
    k_spar = importer.product_map_key(RESTRICTED, "spar")
    k_konzum = importer.product_map_key(RESTRICTED, "konzum")
    assert k_spar != k_konzum, "restricted code merged across chains"
    # raw digits preserved inside the chain-scoped key
    assert RESTRICTED in k_spar and RESTRICTED in k_konzum


def test_genuine_ean_resolves_globally():
    k_spar = importer.product_map_key(GENUINE, "spar")
    k_konzum = importer.product_map_key(GENUINE, "konzum")
    assert k_spar == k_konzum == GENUINE, "genuine EAN lost global resolution"


def test_synthetic_codes_keep_their_key():
    # chain-specific synthetic codes were never global; behaviour unchanged
    code = "konzum:01310151"
    assert importer.product_map_key(code, "konzum") == code


# ---------------------------------------------------------------------------
# 3. Wiring proof: process_products resolves restricted codes through
#    per-chain keys and genuine EANs through the shared global key. The fake
#    db models the UNIQUE(products.ean) constraint in memory, so a merged
#    resolution would surface as one shared product id.
# ---------------------------------------------------------------------------


class FakeDb:
    """Stand-in for the importer's db calls; models UNIQUE(products.ean).

    ``products`` doubles as the caller-shared ``barcodes`` map, mirroring
    ``_import`` (which seeds it from ``get_product_barcodes()`` and lets
    ``add_ean`` grow it).
    """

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


def test_import_resolves_restricted_per_chain_and_ean_globally(tmp_path, monkeypatch):
    fake = FakeDb()
    monkeypatch.setattr(importer, "db", fake)
    # The map _import shares across chains in one run:
    barcodes = fake.products

    # Chain "spar": restricted digits X + a genuine EAN.
    spar_csv = tmp_path / "spar_products.csv"
    _write_products_csv(
        spar_csv,
        [
            {"product_id": "1", "barcode": RESTRICTED, "name": "Spar good X"},
            {"product_id": "2", "barcode": GENUINE, "name": "Shared real good"},
        ],
    )
    # Chain "konzum": the SAME restricted digits for a DIFFERENT good, and
    # the same genuine EAN for the same good.
    konzum_csv = tmp_path / "konzum_products.csv"
    _write_products_csv(
        konzum_csv,
        [
            {"product_id": "1", "barcode": RESTRICTED, "name": "Konzum good X"},
            {"product_id": "2", "barcode": GENUINE, "name": "Shared real good"},
        ],
    )

    asyncio.run(importer.process_products(spar_csv, 1, "spar", barcodes))
    asyncio.run(importer.process_products(konzum_csv, 2, "konzum", barcodes))

    # (1) restricted code NOT merged: one add_ean per chain, chain-scoped keys.
    assert fake.added_eans.count(f"spar:{RESTRICTED}") == 1
    assert fake.added_eans.count(f"konzum:{RESTRICTED}") == 1
    assert RESTRICTED not in fake.added_eans, (
        "restricted code resolved through the bare global key (pre-fix bug)"
    )

    spar_rows = [r for r in fake.chain_product_rows if r.chain_id == 1]
    konzum_rows = [r for r in fake.chain_product_rows if r.chain_id == 2]
    spar_restricted = next(r for r in spar_rows if r.code == "1")
    konzum_restricted = next(r for r in konzum_rows if r.code == "1")
    assert spar_restricted.product_id != konzum_restricted.product_id, (
        "the two chains' restricted codes were merged into one product"
    )

    # (2) genuine EAN still resolves globally: one add_ean, shared product id.
    assert fake.added_eans.count(GENUINE) == 1
    spar_genuine = next(r for r in spar_rows if r.code == "2")
    konzum_genuine = next(r for r in konzum_rows if r.code == "2")
    assert spar_genuine.product_id == konzum_genuine.product_id, (
        "genuine EAN lost its global resolution"
    )

    # (3) raw digits preserved: the chain-scoped keys embed the untouched
    #     digits, and chain_products.code keeps the chain's internal code.
    assert fake.products[f"spar:{RESTRICTED}"] == spar_restricted.product_id
    assert fake.products[f"konzum:{RESTRICTED}"] == konzum_restricted.product_id
    assert spar_restricted.name == "Spar good X"
    assert konzum_restricted.name == "Konzum good X"
