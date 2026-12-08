"""Issue #178: the product-facts merge rule, proven offline.

These tests are OFFLINE and DB-free (the pattern tests/test_barcodes_restricted.py
uses): they exercise ``service.product_info.merge_product_info`` and the EAN
gate directly, with hand-written fixtures. No live DB, no network, no skip
markers.

The headline fixture is the real Active Zone Skyr Protein 500 g staging row
(EAN 3838900802342) from the konzum facts lane. Its label (EU 1169/2011, per
100 g/ml) is: energy 270 kJ / 64 kcal, protein (bjelančevine) 11 g, salt (sol)
0.08 g. The merge must reproduce exactly those numbers.

Owner ruling 2026-12-08 under test:
  * facts are keyed by the EXACT valid EAN (GS1 check digit), never a name;
  * a field is taken from Open Food Facts if present, else the first chain
    that has it; conflicts are LOGGED and Open Food Facts wins;
  * one canonical record per EAN;
  * the displayed image is the Open Food Facts image only (CC-BY-SA); a chain
    image link pointer is never promoted.
"""

from __future__ import annotations

import logging

from common.barcodes import is_valid_ean
from service.product_info import (
    CANONICAL_NUTRIENT_KEYS,
    canonical_ean,
    merge_product_info,
    off_nutrition,
)

# --- The Active Zone Skyr Protein 500 g fixture (real konzum staging row) ---
SKYR_EAN = "3838900802342"
SKYR_KONZUM = {
    "ean": SKYR_EAN,
    "brand": "KARWENDEL WERKE",
    "net_qty": "500 g",
    "ingredients": "obrano MLIJEKO, mljekarske kulture, sirilo.",
    "allergens": ["mlijeko"],
    "nutrition": {
        "per": "100 g/ml",
        "values": {
            "fat_g": 0.2,
            "salt_g": 0.08,
            "sugars_g": 4.0,
            "energy_kJ": 270.0,
            "protein_g": 11.0,
            "energy_kcal": 64.0,
            "saturates_g": 0.1,
            "carbohydrates_g": 4.0,
        },
        "labels_as_printed": {
            "Sol (g)": "0,08",
            "Energija (kJ/kcal)": "270/64",
            "Bjelančevine (g)": "11",
        },
    },
    "storage": "Čuvati na temperaturi od +2°C do +8°C.",
    "origin": "Njemačka. Podrijetlo mlijeka: EU.",
    "producer": "Konzum plus d.o.o., M. Čavića 1a, 10000 Zagreb, Hrvatska",
    # A chain CDN LINK POINTER with no license — must NOT be promoted to the
    # canonical image_url (owner ruling: displayed image is OFF-only).
    "image_url": "https://d17zv3ray5yxvp.cloudfront.net/variants/skyr",
    "image_license": None,
    "sources": {
        "konzum": {
            "url": "https://www.konzum.hr/web/products/active-zone-skyr-protein-500-grama",
            "lastmod": "2026-12-08",
            "fetched_at": "2026-12-08T21:23:06+00:00",
        }
    },
}


# --- EAN gate: exact valid EAN only (check digit), never a name -------------


def test_valid_ean_check_digit():
    # Active Zone Skyr: a real EAN-13 with a valid GS1 check digit.
    assert is_valid_ean(SKYR_EAN) is True
    # A single-digit change breaks the check digit.
    assert is_valid_ean("3838900802343") is False
    # Padded UPC-A / EAN-8 / GTIN-14 forms validate on their zero-extended form.
    assert is_valid_ean("036000291452") is True
    assert is_valid_ean("96385074") is True
    # Non-EAN inputs are never valid.
    assert is_valid_ean("konzum:12345") is False
    assert is_valid_ean("0000000000000") is False  # all-zero sample slot
    assert is_valid_ean("1234567") is False  # too short
    assert is_valid_ean(None) is False


def test_canonical_ean_rejects_bad_and_restricted():
    assert canonical_ean(SKYR_EAN) == SKYR_EAN
    # Bad check digit -> None (facts are never keyed by an invalid EAN).
    assert canonical_ean("3838900802343") is None
    # Padded form normalises to the stripped key.
    assert canonical_ean("0000101209159") == "101209159"
    # A restricted-circulation code is chain-scoped, not merged globally.
    assert canonical_ean("2001234500009") is None
    # Pseudo-EAN / names are never keys.
    assert canonical_ean("konzum:95476") is None
    assert canonical_ean("Active Zone Skyr") is None


def test_merge_rejects_invalid_ean():
    # Even with rich source data, an invalid EAN yields no record.
    assert merge_product_info("3838900802343", None, [("konzum", SKYR_KONZUM)]) is None


# --- The merge rule: OFF if present, else first chain; conflicts logged ------


def test_skyr_all_from_chain_when_off_absent():
    """Skyr with no OFF row: every field comes from the konzum chain row, and
    the nutrition matches the printed label exactly."""
    rec = merge_product_info(SKYR_EAN, None, [("konzum", SKYR_KONZUM)])
    assert rec is not None
    assert rec["ean"] == SKYR_EAN
    assert rec["brand"] == "KARWENDEL WERKE"
    assert rec["net_qty"] == "500 g"
    assert rec["allergens"] == ["mlijeko"]
    assert rec["origin"].startswith("Njemačka")

    nut = rec["nutrition"]
    assert nut["per"] == "100 g/ml"
    assert nut["energy_kJ"] == 270.0
    assert nut["energy_kcal"] == 64.0
    assert nut["protein_g"] == 11.0
    assert nut["salt_g"] == 0.08

    # Per-field provenance attributes every field to the konzum chain.
    assert rec["sources"]["brand"]["source"] == "konzum"
    assert rec["sources"]["nutrition"]["protein_g"]["source"] == "konzum"
    assert rec["sources"]["brand"]["retrieved"] == "2026-12-08"


def test_chain_image_link_pointer_is_not_promoted():
    """The chain CDN image_url (no license) must NOT become the canonical
    image_url — the displayed image is the OFF image only."""
    rec = merge_product_info(SKYR_EAN, None, [("konzum", SKYR_KONZUM)])
    assert rec is not None
    assert rec.get("image_url") is None
    assert rec.get("image_license") is None


def test_off_image_is_taken_with_license():
    off = {
        "image_url": "https://images.openfoodfacts.org/x.jpg",
        "image_license": "CC-BY-SA 4.0",
    }
    rec = merge_product_info(SKYR_EAN, off, [("konzum", SKYR_KONZUM)])
    assert rec is not None
    assert rec["image_url"] == "https://images.openfoodfacts.org/x.jpg"
    assert rec["image_license"] == "CC-BY-SA 4.0"
    assert rec["sources"]["image_url"]["source"] == "off"


def test_off_wins_and_conflict_is_logged(caplog):
    """When OFF and a chain both carry a field with different values, OFF wins
    and the conflict is logged."""
    off = {
        "brand": "ACTIVE ZONE",  # differs from the chain's KARWENDEL WERKE
        "nutrition": {"energy-kcal": 64.0, "proteins": 11.0},
    }
    with caplog.at_level(logging.WARNING, logger="service.product_info"):
        rec = merge_product_info(SKYR_EAN, off, [("konzum", SKYR_KONZUM)])
    assert rec is not None
    assert rec["brand"] == "ACTIVE ZONE"  # OFF wins
    assert rec["sources"]["brand"]["source"] == "off"
    # The brand conflict (OFF 'ACTIVE ZONE' vs chain 'KARWENDEL WERKE') is logged.
    brand_conflicts = [
        r
        for r in caplog.records
        if "conflict" in r.getMessage() and "brand" in r.getMessage()
    ]
    assert brand_conflicts, "expected a logged brand conflict"


def test_chain_fills_field_off_lacks():
    """A field OFF does not carry is filled from the first chain that has it."""
    off = {"brand": "ACTIVE ZONE"}  # no ingredients, no origin
    rec = merge_product_info(SKYR_EAN, off, [("konzum", SKYR_KONZUM)])
    assert rec is not None
    assert rec["brand"] == "ACTIVE ZONE"  # from OFF
    assert rec["ingredients"] == SKYR_KONZUM["ingredients"]  # from chain
    assert rec["sources"]["ingredients"]["source"] == "konzum"


def test_first_chain_wins_among_chains_and_conflict_logged(caplog):
    """With no OFF row, the FIRST chain that has a field wins; a later chain
    that disagrees is logged as a conflict."""
    chain_a = {"brand": "BRAND A", "net_qty": "500 g"}
    chain_b = {"brand": "BRAND B", "net_qty": "500 g"}  # brand disagrees
    with caplog.at_level(logging.WARNING, logger="service.product_info"):
        rec = merge_product_info(SKYR_EAN, None, [("a", chain_a), ("b", chain_b)])
    assert rec is not None
    assert rec["brand"] == "BRAND A"  # first chain wins
    assert rec["sources"]["brand"]["source"] == "a"
    conflicts = [r for r in caplog.records if "conflict" in r.getMessage()]
    assert conflicts, "expected a logged chain-vs-chain brand conflict"


def test_no_facts_at_all_yields_none():
    assert merge_product_info(SKYR_EAN, None, [("konzum", {"ean": SKYR_EAN})]) is None
    assert merge_product_info(SKYR_EAN, {}, []) is None


# --- Nutrition normalisation -------------------------------------------------


def test_off_nutrition_keys_map_to_canonical():
    off_blob = {
        "energy-kcal": 64.0,
        "energy-kj": 270.0,
        "proteins": 11.0,
        "salt": 0.08,
        "fat": 0.2,
        "saturated-fat": 0.1,
        "carbohydrates": 4.0,
        "sugars": 4.0,
        "per": "100g/100ml",
        "nutriscore_grade": "a",  # dropped: not a declaration key
        "iron": 0.001,  # dropped: not a declaration key
    }
    out = off_nutrition(off_blob)
    assert out["energy_kcal"] == 64.0
    assert out["energy_kJ"] == 270.0
    assert out["protein_g"] == 11.0
    assert out["salt_g"] == 0.08
    assert out["fat_g"] == 0.2
    assert out["saturates_g"] == 0.1
    assert out["carbohydrates_g"] == 4.0
    assert out["sugars_g"] == 4.0
    assert out["per"] == "100 g/ml"
    assert "nutriscore_grade" not in out
    assert "iron" not in out


def test_canonical_record_has_only_declaration_keys():
    rec = merge_product_info(SKYR_EAN, None, [("konzum", SKYR_KONZUM)])
    assert rec is not None
    nut = rec["nutrition"]
    # Every nutrient key in the canonical record is a declared EU 1169/2011 key.
    assert set(nut) <= set(CANONICAL_NUTRIENT_KEYS) | {"per"}
    # labels_as_printed and other non-declaration blobs are dropped.
    assert "labels_as_printed" not in nut


def test_allergen_language_prefix_stripped():
    off = {"allergens": ["en:gluten", "en:soybeans"]}
    rec = merge_product_info(SKYR_EAN, off, [])
    assert rec is not None
    assert rec["allergens"] == ["gluten", "soybeans"]
