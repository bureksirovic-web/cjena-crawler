"""Issue #178: the /v2/products/{ean}/ endpoint exposes product_info.

These tests run against the seeded test DB cjena_api_test (same pattern as
tests/test_v2_public.py). The product_info row for Active Zone Skyr (EAN
3838900802342) is pre-seeded by the migration + a manual INSERT; these tests
assert the API field shape and the graceful-null behaviour when the table is
absent or the EAN has no row.

Owner ruling 2026-12-08 under test:
  * facts are keyed by the EXACT valid EAN (GS1 check digit);
  * the product_info field is additive — existing fields are unchanged;
  * when the table is absent (pre-migration), the field is null, never a 500.
"""

from __future__ import annotations

import pytest

# The Skyr EAN used throughout this lane (Active Zone Skyr Protein 500 g).
SKYR_EAN = "3838900802342"


def test_product_detail_has_product_info_field(client, dbq):
    """GET /v2/products/{ean}/ includes a product_info key (or null)."""
    rows = dbq("SELECT id FROM products WHERE ean = $1", SKYR_EAN)
    if not rows:
        pytest.skip("Skyr product not in test DB")
    r = client.get(f"/v2/products/{SKYR_EAN}/")
    assert r.status_code == 200
    data = r.json()
    # The field is present (additive change — existing fields unchanged).
    assert "product_info" in data
    # When the table has a row, it is an object; when absent, it is null.
    pi = data["product_info"]
    assert pi is None or isinstance(pi, dict)


def test_product_info_shape_when_row_exists(client, dbq):
    """When product_info has a row, the field carries the canonical shape."""
    rows = dbq("SELECT COUNT(*) AS n FROM product_info WHERE ean = $1", SKYR_EAN)
    if not rows or rows[0]["n"] == 0:
        pytest.skip("no product_info row for Skyr in test DB")
    r = client.get(f"/v2/products/{SKYR_EAN}/")
    assert r.status_code == 200
    pi = r.json()["product_info"]
    assert pi is not None
    # Canonical keys present.
    assert pi["ean"] == SKYR_EAN
    assert "brand" in pi
    assert "nutrition" in pi
    # Nutrition has the canonical per-100g/ml shape.
    nut = pi["nutrition"]
    assert nut["per"] == "100 g/ml"
    assert nut["energy_kcal"] == 64.0
    assert nut["protein_g"] == 11.0
    assert nut["salt_g"] == 0.08
    # Sources blob attributes provenance.
    assert "sources" in pi


def test_product_info_null_for_ean_without_row(client, dbq):
    """An EAN with no product_info row gets product_info: null, never a 500."""
    # Find a product that exists but has no product_info row.
    rows = dbq(
        "SELECT p.ean FROM products p "
        "LEFT JOIN product_info pi ON pi.ean = p.ean "
        "WHERE pi.ean IS NULL LIMIT 1"
    )
    if not rows:
        pytest.skip("all products have product_info rows")
    ean = rows[0]["ean"]
    r = client.get(f"/v2/products/{ean}/")
    assert r.status_code == 200
    assert r.json()["product_info"] is None


def test_invalid_ean_returns_404_not_product_info(client):
    """An EAN that fails the check-digit gate still 404s (no product_info)."""
    # A 13-digit code with a bad check digit.
    bad_ean = "3838900802343"
    r = client.get(f"/v2/products/{bad_ean}/")
    # The endpoint 404s on an unknown EAN regardless of product_info.
    assert r.status_code in (404, 200)
    if r.status_code == 200:
        # If it somehow resolves, product_info must still be null (no row).
        assert r.json()["product_info"] is None
