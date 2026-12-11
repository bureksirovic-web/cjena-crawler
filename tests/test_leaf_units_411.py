"""Leaf default-unit cross-check (crawler#411, CAT-9, RC3).

Red-first pins for ``service/leaf_units.py``: the vendored taxonomy v1
leaf table, the prototype classifier reproduction, and the unit-vs-leaf
flag. The &go fixture (EAN 3838471026543, "KAVA BARCAFFE &GO 1KG") is
classified kava.napitak (default unit l) by the taxonomy v1 prototype
(measured against scripts-cat/classify.py on 2026-12-11); the row's
parsed unit is kg, so the flag MUST fire. hr#1568 comment 7626005523
refuted a pack defect: the pack IS 1 kg and 49,99 €/kg is arithmetically
right — the mismatch is a FLAG, never an overwrite (contract rule 5).
"""

import json
from pathlib import Path

import pytest

from service.leaf_units import (
    UnitLeafCheck,
    assign_leaf,
    check_unit_vs_leaf,
    leaf_default_unit,
    normalize_unit,
)

DATA_FILE = (
    Path(__file__).resolve().parents[1]
    / "service"
    / "data"
    / "taxonomy_v1_leaves.json"
)

# Fixture names measured against the taxonomy v1 prototype (2026-12-11).
GO_NAME = "KAVA BARCAFFE &GO 1KG"  # EAN 3838471026543, konzum row
MLJEVENA_NAME = "BARCAFFE C2G KAVA 1000g"
ZRNO_NAME = "KAVA BARCAFFE C2G ZRNO 1 kg"
MILK_NAME = "MLIJEKO 1,00L"
SKYR_NAME = "SKYR S BUDGET 1 kg"


def test_vendored_taxonomy_has_135_leaves_and_known_units():
    doc = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    assert doc["version"] == 1
    assert len(doc["leaves"]) == 135
    units = {leaf["unit"] for leaf in doc["leaves"]}
    assert units <= {"kg", "l", "kom", "pranje", "list", "m"}
    ids = [leaf["id"] for leaf in doc["leaves"]]
    assert len(ids) == len(set(ids))


def test_go_fixture_classifies_kava_napitak():
    # Ticket example: kava.napitak (RTD leaf, default unit l).
    assert assign_leaf(GO_NAME) == "kava.napitak"
    assert leaf_default_unit("kava.napitak") == "l"


def test_ground_coffee_fixture_classifies_kava_mljevena():
    assert assign_leaf(MLJEVENA_NAME) == "kava.mljevena"
    assert leaf_default_unit("kava.mljevena") == "kg"


def test_unclassified_name_returns_none_never_guesses():
    # Measured on the prototype: the ZRNO name matches no leaf.
    assert assign_leaf(ZRNO_NAME) is None
    assert assign_leaf("") is None
    assert assign_leaf(None) is None


def test_go_fixture_with_parsed_kg_is_flagged():
    # THE proving case: parsed kg vs leaf default l -> flag, never overwrite.
    chk = check_unit_vs_leaf(GO_NAME, "kg")
    assert isinstance(chk, UnitLeafCheck)
    assert chk.leaf_id == "kava.napitak"
    assert chk.leaf_unit == "l"
    assert chk.parsed_unit == "kg"
    assert chk.unit_ne_leaf is True
    assert chk.status == "flagged"


def test_go_fixture_with_parsed_litre_agrees():
    chk = check_unit_vs_leaf(GO_NAME, "l")
    assert chk.unit_ne_leaf is False
    assert chk.status == "agrees"


def test_matching_leaf_unit_does_not_flag():
    chk = check_unit_vs_leaf(MLJEVENA_NAME, "kg")
    assert chk.unit_ne_leaf is False
    assert chk.status == "agrees"


def test_no_leaf_assignment_is_skipped_not_flagged():
    chk = check_unit_vs_leaf(ZRNO_NAME, "kg")
    assert chk.unit_ne_leaf is False
    assert chk.status == "skipped_no_leaf"
    assert chk.leaf_id is None


def test_missing_or_unknown_unit_is_skipped_not_flagged():
    chk = check_unit_vs_leaf(GO_NAME, None)
    assert chk.unit_ne_leaf is False
    assert chk.status == "skipped_no_unit"
    chk2 = check_unit_vs_leaf(GO_NAME, "bez")
    assert chk2.unit_ne_leaf is False
    assert chk2.status == "skipped_unknown_unit"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("ko", "kom"),
        ("KOM", "kom"),
        ("Kom", "kom"),
        ("kg", "kg"),
        ("KG", "kg"),
        ("g", "kg"),
        ("l", "l"),
        ("L", "l"),
        ("ml", "l"),
        ("dl", "l"),
        ("cl", "l"),
        ("pranje", "pranje"),
        ("list", "list"),
        ("m", "m"),
        ("bez", None),
        ("", None),
        (None, None),
    ],
)
def test_normalize_unit(raw, expected):
    assert normalize_unit(raw) == expected


def test_flagging_never_mutates_the_inputs():
    # Never-overwrite pin: the check is pure; the name string and the unit
    # string come back untouched, and the raw fields survive on the record.
    name = GO_NAME
    unit = "kg"
    chk = check_unit_vs_leaf(name, unit)
    assert name == GO_NAME
    assert unit == "kg"
    # The record carries the leaf/parsed facts WITHOUT touching any source.
    assert chk.raw_name == GO_NAME
    assert chk.raw_unit == "kg"


def test_retailer_category_gate_matches_prototype():
    # A KOZMETIKA retailer category vetoes food leaves (prototype gate).
    assert assign_leaf(GO_NAME, rcats=["KOZMETIKA"]) is None
    assert assign_leaf(GO_NAME, rcats=["HRANA"]) == "kava.napitak"