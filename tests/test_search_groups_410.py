"""tests/test_search_groups_410.py — crawler issue #410 (CAT-8), lane impl-410-cat8d.

Group /v2/search cards by ``(leaf, brand, variant, unit_family)`` with pack
sizes as chips. Completes hr#1303 under the pack-unit contract
(docs/contracts/pack-unit-price.md):

- rule 4 — families never mix: kg/l/kom rows never group together and
  wholesale rows sort into the wholesale group, never into retail cards;
- rule 5 — conflicts visible: chain brands that no majority resolves are
  pinned with ``brand_conflict=True`` and the candidate list, never guessed.

Pure-function tests only (no scratch DB — sudo fails on this rig), plus a
FakeDB pin that the basket output for the fixture EANs is byte-identical
(the basket route is untouched by #410) and that ``products`` in the search
response stays byte-identical (grouping is a presentation view only).

The fixture is the live 'kava' Đakovo sweep of 2026-12-11, vendored verbatim
under tests/fixtures/ (sha256 dbeed851...171759). Leaf assignments are FIXED
from the verified predecessor analysis, corrected by Luna's FIX on PR #426
(issue #410): 23 products kava.mljevena, 2 kava.zrno, 2 kava.napitak, 1
kava.kapsule (the BIJE. KAVA 160 g row is a capsule latte per its chain
listings); the soup and the SONAX spray get no leaf.
"""

from __future__ import annotations

import asyncio
import collections.abc
import copy
import datetime as dt
import hashlib
import json
import types

import pytest
from decimal import Decimal
from pathlib import Path
from typing import Any

from service.search_groups import (
    _resolve_brand,
    brand_key,
    classify_kava_leaf,
    group_search_cards,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "kava_djakovo_410.json"

# Immutable pre-change baseline for the basket route (issue #410 proving pin).
# This is the full /v2/basket JSON response for all 30 fixture EANs driven
# through the FakeDB below, with the single clock-derived ``as_of`` field
# normalised to "PINNED". It was generated at gh/main 5127d8fee3cdbd6f0bf6b3a0
# da2f7b5e3e658e27 (the pre-#410 main) and is byte-identical to the response at
# this branch head: ``git diff gh/main HEAD -- service/routers/v2.py`` shows the
# basket route is untouched (only the ``search_products`` groups wiring changed).
# Regenerate / verify with tests/gen_basket_baseline_410.py.
BASKET_BASELINE_PATH = Path(__file__).parent / "fixtures" / "basket_baseline_410.json"

# The sha256 of the normalised basket response (sorted keys, ensure_ascii=False)
# above. Kept as an integrity check on the committed baseline: if the baseline
# file is edited, this digest stops matching. Identical pre- and post-#410.
BASKET_PIN_SHA256 = "a0d23cb900ac606656dd512c2096dbe12df76582f74b2ba2cfa7103963331f6e"


def _row(
    ean: str | None,
    name: str,
    *,
    unit: str | None = "kg",
    base_quantity: float | None = None,
    chain_brands: tuple[tuple[str, str], ...] = (),
    brand: str | None = None,
) -> dict[str, Any]:
    """A search product row in the /v2/search shape (product.brand null by
    default; pass ``brand`` to exercise a row that carries its own brand)."""
    return {
        "ean": ean,
        "name": name,
        "brand": brand,
        "unit": unit,
        "quantity": None,
        "base_quantity": base_quantity,
        "chains": [{"chain": c, "brand": b} for c, b in chain_brands],
    }


# ---------------------------------------------------------------------------
# Leaf classification: the FIXED assignments from the verified analysis.
# ---------------------------------------------------------------------------

# ean -> expected leaf, from the predecessor's verified fixture analysis,
# corrected by Luna's FIX on PR #426 (issue #410): "KAVA BARCAFFE BIJE. KAVA
# 160 g" (3838471037792) is a capsule latte per its chain listings ("KAVA
# PERFETTO LATTE DG 10/1 160g", "KAVA KAPS CAFFE LATTE 160 G PERFETTO DG"),
# not ground coffee: 23 kava.mljevena, 2 kava.zrno, 2 kava.napitak,
# 1 kava.kapsule; soup + SONAX spray excluded (None).
EXPECTED_LEAVES: dict[str, str | None] = {
    "9999999999994": None,  # KREM JUHA (soup)
    "konzum:90325990": "kava.napitak",  # KAVA TO GO MINUTE B KOM
    "3838975531628": "kava.mljevena",  # KAVA BARCAFFE 100 g
    "8003012011035": "kava.mljevena",  # KAVA KLASIK 250g
    "3838471022699": "kava.mljevena",  # Barcaffe kava mljevena 175 g
    "3838471037792": "kava.kapsule",  # KAVA BARCAFFE BIJE. KAVA 160 g (capsule latte per chains)
    "3856003921845": "kava.mljevena",  # KAVA INSTANT CREMA 75 g NTL
    "3858881775985": "kava.mljevena",  # KAVA ANAMA 175 g
    "3858881770027": "kava.mljevena",  # KAVA 250 G MLJEVENA FOLIJA ANAMARIJA
    "3856003923160": "kava.mljevena",  # KAVA INSTANT GOLD 90 g NTL
    "3858881087637": "kava.mljevena",  # Franck kava mljevena Crema 175 g
    "3870007014303": "kava.mljevena",  # KAVA MLJEVENA ZLATNA DZEZVA 200 G
    "3858881084872": "kava.mljevena",  # Gloria kava mljevena 250g
    "3858881080263": "kava.mljevena",  # Franck Jubilarna kava, mlj., 250g
    "3858881087644": "kava.mljevena",  # Franck Kava mljevena Crema 250 g
    "3850291052380": "kava.mljevena",  # KAVA GLORI 400 g MLJEV.VREĆ.
    "3858881088184": "kava.mljevena",  # Gloria kava mljevena 500 g
    "3859889500050": "kava.mljevena",  # KAVA ARABESCA MINAS 500 g
    "1590427711355": "kava.mljevena",  # KAVA NTL 200 g INST.GOLD
    "3858881775275": "kava.mljevena",  # Anamaria Kava mljevena 400 g
    "8003753900520": "kava.zrno",  # Illy Kava u zrnu
    "8003753915050": "kava.mljevena",  # Illy Kava Moka
    "3838471021272": "kava.mljevena",  # Barcaffe kava mljevena 500g
    "4064700593145": None,  # SONAX Sprej kava 300ml
    "3838471035484": "kava.mljevena",  # KAVA BARCAFFE MAXI 600 G
    "8000070035805": "kava.mljevena",  # KAVA LAVAZZA QUALITY ROSSA 250g
    "3870007014235": "kava.mljevena",  # KAVA MLJEV.ZLATNA DŽEZVA 500 g
    "8003012011011": "kava.zrno",  # KAVA U ZRNU KLASIK 1kg
    "3838471026543": "kava.napitak",  # KAVA BARCAFFE &GO 1KG
    "konzum:90403766": "kava.mljevena",  # KAVA BARCAFFE & GO GASTRO
}


def _fixture_products() -> list[dict[str, Any]]:
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return data["products"]


def test_fixture_leaf_assignments_are_the_fixed_ones():
    counts: dict[str | None, int] = {}
    for product in _fixture_products():
        leaf = classify_kava_leaf(
            product.get("name"), product.get("unit"), product.get("chains")
        )
        assert leaf == EXPECTED_LEAVES[product["ean"]], product["name"]
        counts[leaf] = counts.get(leaf, 0) + 1
    assert counts == {
        "kava.mljevena": 23,
        "kava.zrno": 2,
        "kava.napitak": 2,
        "kava.kapsule": 1,
        None: 2,
    }


def test_classify_leaf_basics():
    assert classify_kava_leaf("Gloria kava mljevena 250g", "kg") == "kava.mljevena"
    assert classify_kava_leaf("Illy Kava u zrnu", "kg") == "kava.zrno"
    assert classify_kava_leaf("KAVA BARCAFFE &GO 1KG", "kg") == "kava.napitak"
    # instant rows are kava.mljevena in the fixed assignment (no instant leaf)
    assert classify_kava_leaf("KAVA INSTANT GOLD 90 g NTL", "kg") == "kava.mljevena"
    # non-kava rows get no leaf
    assert classify_kava_leaf("KREM JUHA OD BUNDEVE I MRKVE 620g", "kg") is None
    assert classify_kava_leaf("SONAX Sprej kava 300ml", "L") is None


# ---------------------------------------------------------------------------
# Capsule descriptors (Luna FIX on PR #426, issue #410): rows whose chain
# listings identify them as capsule coffee (KAPS / DG descriptors) must never
# join the ground-coffee card. Descriptor set is evidence-based, never
# invented: the fixture chain listings ("KAVA KAPS CAFFE LATTE 160 G PERFETTO
# DG", "KAVA PERFETTO LATTE DG 10/1 160g") plus the existing taxonomy leaf
# vocabulary (kava.kapsule: kapsule/kapsula/nespresso/dolce gusto/tassimo/pods).
# ---------------------------------------------------------------------------


def test_capsule_descriptors_are_not_ground_coffee():
    # KAPS: fixture chain listing "KAVA KAPS CAFFE LATTE 160 G PERFETTO DG"
    assert classify_kava_leaf("KAVA BARCAFFE KAPS", "kg") == "kava.kapsule"
    # DG (Dolce Gusto): fixture chain listing "KAVA PERFETTO LATTE DG 10/1 160g"
    assert classify_kava_leaf("BARCAFFE DG LATTE", "kg") == "kava.kapsule"
    # the pre-existing kapsula vocabulary still routes to the capsule leaf
    assert classify_kava_leaf("DOLCE GUSTO KAPSULE 16 kom", "kom") == "kava.kapsule"
    # non-food capsule rows (laundry pods) get no leaf — never guess
    assert classify_kava_leaf("KAPSULE ZA PRANJE KAVA 20 KOM", "kom") is None


def test_bare_dg_without_coffee_context_is_not_a_capsule():
    # Luna FIX round 2 on PR #426 (issue #410): the bare "dg" token in the
    # capsule descriptor set over-matched — ANY listing containing "DG"
    # classified as kava.kapsule without coffee context ("SOK DG" juice,
    # "MLEKO DG" milk, a bare "DG"). "dg" only counts as a capsule descriptor
    # when the SAME text also carries a coffee-context token (kava/caffe/
    # latte — all attested by the very fixture chain listings that attest
    # "dg"; no invented vocabulary).
    assert classify_kava_leaf("SOK DG", "ml") is None
    assert classify_kava_leaf("MLEKO DG", "ml") is None
    assert classify_kava_leaf("DG", "kom") is None
    # coffee context present — must NOT regress
    assert classify_kava_leaf("KAVA DG", "kom") == "kava.kapsule"
    # specific descriptor — must NOT regress
    assert classify_kava_leaf("DOLCE GUSTO BARCAFFE", "kom") == "kava.kapsule"
    # the fixture chain listings that attest "dg" both carry coffee context
    # ("KAVA ..."): the BIJE. KAVA 160 g row must still be a capsule latte
    assert (
        classify_kava_leaf(
            "KAVA BARCAFFE BIJE. KAVA 160 g",
            "g",
            [
                "KAVA PERFETTO LATTE DG 10/1 160g",
                "KAVA KAPS CAFFE LATTE 160 G PERFETTO DG",
            ],
        )
        == "kava.kapsule"
    )
    # each fixture listing classifies as a capsule on its own as well
    assert classify_kava_leaf("KAVA PERFETTO LATTE DG 10/1 160g", "g") == "kava.kapsule"
    assert (
        classify_kava_leaf("KAVA KAPS CAFFE LATTE 160 G PERFETTO DG", "g")
        == "kava.kapsule"
    )


@pytest.mark.parametrize(
    "name",
    [
        # every declared non-food exclusion token must suppress the leaf; each
        # case pairs a capsule descriptor with the token so the guard is what
        # suppresses (a bare non-food row would return None via the no-kava
        # path and would not bite). The Croatian forms fold (NFKD + đ→d) to
        # the ASCII token set.
        "KAPSULE ZA PRANJE 20 KOM",
        "KAPSULE DETERDŽENT 30 KOM",
        "KAPSULE PERILICA 25 KOM",
        "KAPSULE TABLETE 50 KOM",
    ],
)
def test_non_food_capsule_tokens_suppress_the_leaf(name):
    # Critic round 5 (issue #410): only "pranje" was pinned from the four-token
    # non-food guard; removing deterdzent/perilica/tablete from
    # _NON_FOOD_CAPSULE_TOKENS would still have passed. Each token now bites.
    assert classify_kava_leaf(name, "kom") is None


def test_genuine_ground_coffee_does_not_regress():
    # the flip side of the fix: a genuine ground-coffee row stays mljevena
    assert classify_kava_leaf("KAVA BARCAFFE MLJEVENA 250g", "kg") == "kava.mljevena"


def test_capsule_row_leaves_the_ground_coffee_group():
    # "KAVA BARCAFFE BIJE. KAVA 160 g" (ean 3838471037792): the product's own
    # name carries no capsule token, but its chain listings do ("KAVA PERFETTO
    # LATTE DG 10/1 160g", "KAVA KAPS CAFFE LATTE 160 G PERFETTO DG") — the row
    # is a capsule latte and must not join the barcaffe ground-coffee card.
    products = _fixture_products()
    bije = next(p for p in products if p["ean"] == "3838471037792")
    assert (
        classify_kava_leaf(bije["name"], bije["unit"], bije["chains"]) == "kava.kapsule"
    )
    groups = group_search_cards(products)
    barcaffe = _find(groups, brand="barcaffe", leaf="kava.mljevena", wholesale=False)
    assert len(barcaffe) == 1
    assert "3838471037792" not in barcaffe[0]["members"]
    # and the capsule row forms no ground-coffee card anywhere
    assert "3838471037792" not in {
        m for g in groups if g["leaf"] == "kava.mljevena" for m in g["members"]
    }


# ---------------------------------------------------------------------------
# The owner's example cards on the real fixture.
# ---------------------------------------------------------------------------


def _find(groups: list[dict[str, Any]], **criteria: Any) -> list[dict[str, Any]]:
    return [g for g in groups if all(g.get(k) == v for k, v in criteria.items())]


def test_fixture_owner_example_cards():
    groups = group_search_cards(_fixture_products())
    # Barcaffe: ONE card with the four ground-coffee packs of the fixture as
    # chips, ascending (100/175/500/600 g) — pinned exactly so dropping or
    # adding a chip fails. The capsule row "KAVA BARCAFFE BIJE. KAVA 160 g"
    # (3838471037792) is NOT a chip here: Luna FIX on PR #426 — its chain
    # listings identify it as a capsule latte (kava.kapsule).
    barcaffe = _find(groups, brand="barcaffe", leaf="kava.mljevena", wholesale=False)
    assert len(barcaffe) == 1
    assert barcaffe[0]["sizes"] == [0.1, 0.175, 0.5, 0.6]
    assert sorted(barcaffe[0]["members"]) == sorted(
        [
            "3838975531628",
            "3838471022699",
            "3838471021272",
            "3838471035484",
        ]
    )
    # Gloria 250/500 g: one card.
    gloria = _find(groups, brand="gloria", leaf="kava.mljevena", wholesale=False)
    assert len(gloria) == 1
    assert {0.25, 0.5} <= set(gloria[0]["sizes"])
    # Anamaria 175/250/400 g: one card, brands conflicted across chains (rule 5).
    anamaria = _find(groups, brand="anamaria", leaf="kava.mljevena", wholesale=False)
    assert len(anamaria) == 1
    assert anamaria[0]["sizes"] == [0.175, 0.25, 0.4]
    assert anamaria[0]["brand_conflict"] is True
    # Zlatna džezva 200/500 g keeps grouping (hr#1568).
    dzezva = _find(groups, brand="zlatna dzezva", leaf="kava.mljevena", wholesale=False)
    assert len(dzezva) == 1
    assert dzezva[0]["sizes"] == [0.2, 0.5]
    assert dzezva[0]["brand_conflict"] is False
    # Franck Crema 175/250 g: one card; the Jubilarna variant stays separate.
    franck = _find(groups, brand="franck", leaf="kava.mljevena", wholesale=False)
    assert franck, "expected at least one franck card"
    crema = [g for g in franck if g["variant"] == "" and 0.175 in g["sizes"]]
    assert len(crema) == 1
    assert crema[0]["sizes"] == [0.175, 0.25]
    assert all("3858881080263" not in g["members"] for g in franck) or any(
        g["variant"] == "jubilarna" for g in franck
    )


def test_fixture_grouping_golden_is_reproducible():
    # The exact, reproducible grouping of the vendored fixture: every card's
    # brand, member EANs, sizes, and rule-5 conflict visibility. This is the
    # golden the owner's example cards and the PR evidence are measured
    # against — an engineer running this test sees the precise expected output.
    groups = group_search_cards(_fixture_products())
    assert len(groups) == 6
    golden: dict[str, dict[str, Any]] = {
        "barcaffe": {
            "members": [
                "3838975531628",
                "3838471022699",
                "3838471021272",
                "3838471035484",
            ],
            "sizes": [0.1, 0.175, 0.5, 0.6],
            "brand_conflict": True,
            "brand_candidates": ["atlantic barcaffe", "atlantic trade", "barcaffe"],
        },
        "anamaria": {
            "members": ["3858881775985", "3858881770027", "3858881775275"],
            "sizes": [0.175, 0.25, 0.4],
            "brand_conflict": True,
            "brand_candidates": ["anamaria", "anamarija"],
        },
        "gold": {
            "members": ["3856003923160", "1590427711355"],
            "sizes": [0.09, 0.2],
            "brand_conflict": True,
            "brand_candidates": ["gold", "ntl"],
        },
        "franck": {
            "members": ["3858881087637", "3858881087644"],
            "sizes": [0.175, 0.25],
            "brand_conflict": True,
            "brand_candidates": ["franck", "franck crema"],
        },
        "zlatna dzezva": {
            "members": ["3870007014303", "3870007014235"],
            "sizes": [0.2, 0.5],
            "brand_conflict": False,
            "brand_candidates": ["zlatna dzezva"],
        },
        "gloria": {
            "members": ["3858881084872", "3850291052380", "3858881088184"],
            "sizes": [0.25, 0.4, 0.5],
            "brand_conflict": True,
            "brand_candidates": ["franck", "gloria", "gloria kava"],
        },
    }
    assert sorted(g["brand"] for g in groups) == sorted(golden)
    for g in groups:
        want = golden[g["brand"]]
        # members compared as a set (membership exact; card order is by first
        # member's rank, asserted separately); sizes and conflict pinned exact.
        assert sorted(g["members"]) == sorted(want["members"]), g["brand"]
        assert g["sizes"] == want["sizes"], g["brand"]
        assert g["brand_conflict"] is want["brand_conflict"], g["brand"]
        assert g["brand_candidates"] == want["brand_candidates"], g["brand"]
        assert g["count"] == len(g["members"])


def test_fixture_wholesale_row_is_separated():
    # "KAVA BARCAFFE & GO GASTRO" (ean konzum:90403766) is a gastro row:
    # contract rule 4 sorts it into the wholesale group, never a retail card.
    groups = group_search_cards(_fixture_products())
    gastro = _find(groups, wholesale=True)
    # the fixture has exactly one gastro row, so it forms no 2+ card by itself,
    # but it must never appear inside a retail group.
    assert gastro == []
    retail_members = {m for g in groups if not g["wholesale"] for m in g["members"]}
    assert "konzum:90403766" not in retail_members


# ---------------------------------------------------------------------------
# Group-key mechanics (synthetic rows).
# ---------------------------------------------------------------------------


def test_variant_key_separates_similar_rows():
    rows = [
        _row(
            "a", "Franck kava mljevena Crema 175 g", chain_brands=(("ntl", "FRANCK"),)
        ),
        _row(
            "b", "Franck Kava mljevena Crema 250 g", chain_brands=(("ntl", "FRANCK"),)
        ),
        _row(
            "c", "Franck Jubilarna kava, mlj., 250 g", chain_brands=(("ntl", "FRANCK"),)
        ),
    ]
    groups = group_search_cards(rows)
    assert len(groups) == 1
    assert groups[0]["members"] == ["a", "b"]
    assert groups[0]["variant"] == ""
    # the jubilarna row is a distinct variant: considered, singleton -> no card


def test_unit_family_never_mixes():
    rows = [
        _row(
            "a",
            "Kava mljevena 250 g",
            unit="kg",
            base_quantity=0.25,
            chain_brands=(("x", "TESTBRAND"),),
        ),
        _row(
            "b",
            "Kava mljevena 0,25 L",
            unit="L",
            base_quantity=0.25,
            chain_brands=(("x", "TESTBRAND"),),
        ),
        _row(
            "c",
            "Kava mljevena 250 g",
            unit="kg",
            base_quantity=0.25,
            chain_brands=(("x", "TESTBRAND"),),
        ),
    ]
    groups = group_search_cards(rows)
    assert len(groups) == 1
    assert groups[0]["unit_family"] == "kg"
    assert groups[0]["members"] == ["a", "c"]


def test_wholesale_rows_sort_into_their_own_group():
    retail = _row(
        "r",
        "Kava mljevena 250 g",
        base_quantity=0.25,
        chain_brands=(("x", "TESTBRAND"),),
    )
    gastro_a = _row(
        "g1",
        "Kava mljevena 1 kg GASTRO",
        base_quantity=1.0,
        chain_brands=(("x", "TESTBRAND"),),
    )
    gastro_b = _row(
        "g2",
        "Kava mljevena 0,5 kg GASTRO",
        base_quantity=0.5,
        chain_brands=(("x", "TESTBRAND"),),
    )
    groups = group_search_cards([retail, gastro_a, gastro_b])
    wholesale = _find(groups, wholesale=True)
    assert len(wholesale) == 1
    assert wholesale[0]["members"] == ["g1", "g2"]
    assert wholesale[0]["sizes"] == [0.5, 1.0]
    # the retail row stays out of the wholesale group
    assert "r" not in wholesale[0]["members"]


def test_chain_listing_gastro_marks_row_wholesale():
    # Issue #469 (option (a) FIX per the DECISION on #469): wholesale
    # detection must scan the row's chains[].name too, mirroring
    # classify_kava_leaf — a row whose CHAIN LISTING marks it wholesale
    # ("TRGOVINA NA VELIKO GASTRO") but whose own product name lacks the
    # token leaked into a retail card.
    #
    # The chains row and the plain row share leaf/brand/variant/unit family;
    # the chains row's ONLY wholesale signal is its chain listing. The third
    # "anchor" row (GASTRO in its NAME, no chains) gives the wholesale bucket
    # the 2 members a card needs (group_search_cards returns only 2+ member
    # groups), so the chains row's wholesale flag is observable — and it also
    # pins that name-based detection still works (guide edge case 3: name
    # token, no chains -> wholesale).
    chains_row = {
        "ean": "chain-gastro",
        "name": "Kava TESTBRAND 250 g",
        "brand": "TESTBRAND",
        "unit": "g",
        "quantity": None,
        "base_quantity": 0.25,
        "chains": [{"name": "TRGOVINA NA VELIKO GASTRO"}],
    }
    plain_row = {
        "ean": "plain-retail",
        "name": "Kava TESTBRAND 500 g",
        "brand": "TESTBRAND",
        "unit": "g",
        "quantity": None,
        "base_quantity": 0.5,
        "chains": [],
    }
    anchor_row = {
        "ean": "anchor-gastro",
        "name": "Kava TESTBRAND 1 kg GASTRO",
        "brand": "TESTBRAND",
        "unit": "kg",
        "quantity": None,
        "base_quantity": 1.0,
        "chains": [],
    }
    rows = [chains_row, plain_row, anchor_row]
    before = copy.deepcopy(rows)
    groups = group_search_cards(rows)
    assert rows == before  # grouping stays additive/read-only
    wholesale = _find(groups, wholesale=True)
    assert wholesale, (
        "the chain listing 'TRGOVINA NA VELIKO GASTRO' must mark its row "
        "wholesale even though the product name lacks the token"
    )
    assert len(wholesale) == 1
    assert sorted(wholesale[0]["members"]) == ["anchor-gastro", "chain-gastro"]
    # the plain row stays retail: never in the wholesale group, and the
    # chains row never inside a retail card
    assert "plain-retail" not in wholesale[0]["members"]
    assert all(
        "chain-gastro" not in g["members"] for g in _find(groups, wholesale=False)
    )


def test_chain_listing_gastro_edge_cases():
    # Issue #469 guide edge cases 2, 4 and 5 (the main pin is
    # test_chain_listing_gastro_marks_row_wholesale):
    # (2) a chain listing WITHOUT the gastro token attests nothing wholesale;
    # (4) bare-string chain entries (test-helper shape) are accepted by
    #     _chain_listing_names, so detection works for them too;
    # (5) an unnamed chain listing ({"name": None}) attests nothing and is
    #     skipped (existing _chain_listing_names contract).
    no_token_row = {
        "ean": "no-token",
        "name": "Kava TESTBRAND 250 g",
        "brand": "TESTBRAND",
        "unit": "g",
        "quantity": None,
        "base_quantity": 0.25,
        "chains": [{"name": "TRGOVINA NA VELIKO"}],  # no gastro token
    }
    unnamed_row = {
        "ean": "unnamed",
        "name": "Kava TESTBRAND 250 g",
        "brand": "TESTBRAND",
        "unit": "g",
        "quantity": None,
        "base_quantity": 0.25,
        "chains": [{"name": None}, {"chain": "x"}],  # unnamed: skipped
    }
    plain_row = {
        "ean": "plain-retail",
        "name": "Kava TESTBRAND 500 g",
        "brand": "TESTBRAND",
        "unit": "g",
        "quantity": None,
        "base_quantity": 0.5,
        "chains": [],
    }
    # (2) and (5): both rows stay retail and group with the plain row
    groups = group_search_cards([no_token_row, unnamed_row, plain_row])
    retail = _find(groups, wholesale=False)
    assert len(retail) == 1
    assert sorted(retail[0]["members"]) == ["no-token", "plain-retail", "unnamed"]
    assert _find(groups, wholesale=True) == []
    # (4): a bare-string gastro chain listing marks the row wholesale — the
    # anchor (GASTRO in its name) gives the wholesale bucket its 2nd member
    bare_row = {
        "ean": "bare-string",
        "name": "Kava TESTBRAND 250 g",
        "brand": "TESTBRAND",
        "unit": "g",
        "quantity": None,
        "base_quantity": 0.25,
        "chains": ["TRGOVINA NA VELIKO GASTRO"],
    }
    anchor_row = {
        "ean": "anchor-gastro",
        "name": "Kava TESTBRAND 1 kg GASTRO",
        "brand": "TESTBRAND",
        "unit": "kg",
        "quantity": None,
        "base_quantity": 1.0,
        "chains": [],
    }
    groups = group_search_cards([bare_row, anchor_row])
    wholesale = _find(groups, wholesale=True)
    assert len(wholesale) == 1
    assert sorted(wholesale[0]["members"]) == ["anchor-gastro", "bare-string"]


def test_placeholder_brands_are_normalised():
    rows = [
        _row(
            "a",
            "Kava mljevena 250 g",
            chain_brands=(
                ("x", "NO BRAND"),
                ("y", "TESTBRAND D.O.O."),
                ("z", "TESTBRAND"),
            ),
        ),
        _row("b", "Kava mljevena 500 g", chain_brands=(("x", "TESTBRAND D.D."),)),
    ]
    groups = group_search_cards(rows)
    assert len(groups) == 1
    assert groups[0]["brand"] == "testbrand"
    # a "NO BRAND" row plus D.O.O./D.D. suffixes resolve to the real brand


def test_conflict_without_majority_is_pinned_rule5():
    rows = [
        _row(
            "a",
            "Kava mljevena 250 g",
            chain_brands=(
                ("x", "ALPHA"),
                ("y", "BETA"),
            ),
        ),
        _row("b", "Kava mljevena 500 g", chain_brands=(("z", "ALPHA"),)),
    ]
    groups = group_search_cards(rows)
    assert len(groups) == 1
    # ALPHA is the majority; BETA never vanishes silently — the conflict is
    # visible on the group (rule 5).
    assert groups[0]["brand"] == "alpha"
    assert groups[0]["brand_conflict"] is True
    assert groups[0]["brand_candidates"] == ["alpha", "beta"]


def test_direct_brand_does_not_hide_chain_conflict():
    # rule 5: a row's own brand field is authoritative for the KEY, but it must
    # not hide a conflicting chain brand — the conflict stays visible.
    rows = [
        _row(
            "a",
            "Kava alpha 250 g",
            base_quantity=0.25,
            brand="alpha",
            chain_brands=(("x", "beta"),),
        ),
        _row(
            "b",
            "Kava alpha 500 g",
            base_quantity=0.5,
            brand="alpha",
            chain_brands=(("x", "beta"),),
        ),
    ]
    groups = group_search_cards(rows)
    assert len(groups) == 1
    assert groups[0]["brand"] == "alpha"  # direct brand stays the key
    assert groups[0]["brand_conflict"] is True  # beta never vanishes
    assert groups[0]["brand_candidates"] == ["alpha", "beta"]


def test_direct_brand_matching_chains_has_no_false_conflict():
    # The flip side: a direct brand that agrees with its chains is NOT a
    # conflict (no spurious brand_conflict=True).
    rows = [
        _row(
            "a",
            "Kava alpha 250 g",
            base_quantity=0.25,
            brand="alpha",
            chain_brands=(("x", "alpha"),),
        ),
        _row(
            "b",
            "Kava alpha 500 g",
            base_quantity=0.5,
            brand="alpha",
            chain_brands=(("y", "alpha"),),
        ),
    ]
    groups = group_search_cards(rows)
    assert len(groups) == 1
    assert groups[0]["brand"] == "alpha"
    assert groups[0]["brand_conflict"] is False
    assert groups[0]["brand_candidates"] == ["alpha"]


def test_unassigned_products_form_no_card_but_stay_in_products():
    # Luna finding (PR #426): unclassified rows (leaf None) are skipped when
    # building groups — the pre-fix behaviour pinned here grouped two no-leaf
    # rows by brand into one pack-size card, exactly the defect Luna found
    # (unrelated products presented as one card). The rows are never DROPPED
    # (``products`` is the authoritative list; grouping is additive/read-
    # only): they simply form no card. This covers the no-"kava"-token route
    # to leaf=None ("SPREJ ZA CIVILE" carries no kava token at all; the SONAX
    # "Sprej kava" scent route is pinned by test_leaf_none_rows_never_form_a_card).
    rows = [
        _row(
            "a",
            "SPREJ ZA CIVILE 300ml",
            unit="L",
            base_quantity=0.3,
            chain_brands=(("x", "SONAX"),),
        ),
        _row(
            "b",
            "SPREJ ZA CIVILE 500ml",
            unit="L",
            base_quantity=0.5,
            chain_brands=(("x", "SONAX"),),
        ),
    ]
    before = copy.deepcopy(rows)
    groups = group_search_cards(rows)
    assert groups == []
    assert rows == before  # never dropped: the input list is untouched


def test_leaf_none_rows_never_form_a_card():
    # Luna finding (PR #426, sha a5a94b2b): rows with leaf=None still grouped
    # by brand, unit and variant, so unrelated products could be presented as
    # one pack-size card — the finding's example: multiple SONAX "Sprej kava"
    # products. Chosen fix (option 1 of the finding's two): unclassified rows
    # are SKIPPED when building groups — no resolved leaf, no card. The rows
    # stay in ``products`` (authoritative, never mutated); the PR body's final
    # coverage is "2 no-leaf (soup, SONAX spray)", i.e. neither no-leaf row
    # ever appears in ``groups``.
    spray_300 = _row(
        "sonax-300",
        "SONAX Sprej kava 300ml",
        unit="L",
        base_quantity=0.3,
        chain_brands=(("kaufland", "SONAX"),),
    )
    spray_500 = _row(
        "sonax-500",
        "SONAX Sprej kava 500ml",
        unit="L",
        base_quantity=0.5,
        chain_brands=(("kaufland", "SONAX"),),
    )
    # Both rows are unclassified: the fixture attests this exact name -> None
    # (the scent tokens sonax/sprej suppress the leaf even with "kava" present).
    assert (
        classify_kava_leaf(spray_300["name"], spray_300["unit"], spray_300["chains"])
        is None
    )
    assert (
        classify_kava_leaf(spray_500["name"], spray_500["unit"], spray_500["chains"])
        is None
    )
    groups = group_search_cards([spray_300, spray_500])
    assert groups == []


def test_shared_ean_does_not_leak_sizes_across_groups():
    # Regression (Luna FIX on PR #426): two product rows SHARE an EAN but fall
    # into DIFFERENT groups — one kava.mljevena, one kava.napitak, both brand
    # GLORIA. If sizes are recovered by re-scanning ALL products for rows whose
    # EAN is a member EAN, the foreign group's quantity leaks in (1.0 into the
    # ground group, 0.25 into the RTD group). Each group's sizes must contain
    # only its OWN member quantities.
    rows = [
        _row(
            "dup1",
            "Gloria kava mljevena 250 g",
            base_quantity=0.25,
            chain_brands=(("kauf", "GLORIA"),),
        ),
        _row(
            "g500",
            "Gloria kava mljevena 500 g",
            base_quantity=0.5,
            chain_brands=(("kauf", "GLORIA"),),
        ),
        _row(
            "dup1",
            "KAVA GLORIA &GO 1KG",
            base_quantity=1.0,
            chain_brands=(("plod", "GLORIA"),),
        ),
        _row(
            "go2",
            "KAVA GLORIA &GO 250ML",
            base_quantity=0.3,
            chain_brands=(("plod", "GLORIA"),),
        ),
    ]
    groups = group_search_cards(rows)
    mljevena = _find(groups, leaf="kava.mljevena", brand="gloria")
    napitak = _find(groups, leaf="kava.napitak", brand="gloria")
    assert len(mljevena) == 1
    assert len(napitak) == 1
    # own quantities only: the &go row's 1.0 must NOT leak into the ground card
    assert mljevena[0]["sizes"] == [0.25, 0.5]
    # own quantities only: the ground row's 0.25 must NOT leak into the RTD card
    assert napitak[0]["sizes"] == [0.3, 1.0]
    assert sorted(mljevena[0]["members"]) == ["dup1", "g500"]
    assert sorted(napitak[0]["members"]) == ["dup1", "go2"]
    assert mljevena[0]["count"] == 2
    assert napitak[0]["count"] == 2


def test_missing_ean_does_not_leak_sizes_across_groups():
    # Same leak vector with a MISSING (None) EAN: two rows lack an EAN but fall
    # into different groups. Per-bucket accumulation means each row contributes
    # only its OWN base_quantity to its own card — no EAN lookup, no leak.
    rows = [
        _row(
            None, "Kava alpha 100 g", base_quantity=0.1, chain_brands=(("x", "ALPHA"),)
        ),
        _row(
            "a2", "Kava alpha 200 g", base_quantity=0.2, chain_brands=(("x", "ALPHA"),)
        ),
        _row(
            None, "Kava beta 999 g", base_quantity=0.999, chain_brands=(("x", "BETA"),)
        ),
        _row(
            "b2", "Kava beta 888 g", base_quantity=0.888, chain_brands=(("x", "BETA"),)
        ),
    ]
    groups = group_search_cards(rows)
    alpha = _find(groups, brand="alpha")
    beta = _find(groups, brand="beta")
    assert len(alpha) == 1 and len(beta) == 1
    assert alpha[0]["sizes"] == [0.1, 0.2]  # NOT 0.999 (the other None-EAN row)
    assert beta[0]["sizes"] == [0.888, 0.999]  # NOT 0.1


def test_grouping_is_read_only_and_deterministic():
    rows = _fixture_products()
    before = copy.deepcopy(rows)
    g1 = group_search_cards(rows)
    assert rows == before  # products is the authoritative list, untouched
    g2 = group_search_cards(list(rows))
    assert g1 == g2
    # group order follows the first member's rank in products
    first_ranks = [
        rows.index(next(r for r in rows if r["ean"] == g["members"][0])) for g in g1
    ]
    assert first_ranks == sorted(first_ranks)


def test_empty_and_single_inputs_return_no_groups():
    assert group_search_cards([]) == []
    assert group_search_cards([_fixture_products()[0]]) == []


def test_brand_key_prefers_chain_majority():
    row = _row(
        "a",
        "x",
        chain_brands=(
            ("x", "GLORIA"),
            ("y", "GLORIA"),
            ("z", "FRANCK"),
        ),
    )
    assert brand_key(row) == "gloria"
    assert brand_key(_row("b", "y", chain_brands=(("x", "NO BRAND"),))) is None


def test_non_dict_mapping_chain_brand_is_voted_on():
    # Luna finding on PR #471 (issue #469): the brand guard used to skip every
    # non-``dict`` chain entry, so a production mapping that is not a ``dict``
    # (e.g. a ``collections.abc.Mapping`` subclass or a ``MappingProxyType``)
    # had its brand vote silently discarded and products could be split into
    # incorrect cards. ANY Mapping must be voted on; a bare string is NOT a
    # Mapping and still attests nothing (documented behaviour preserved).
    class FrozenBrand(collections.abc.Mapping):
        def __init__(self, data):
            self._data = data

        def __getitem__(self, key):
            return self._data[key]

        def __iter__(self):
            return iter(self._data)

        def __len__(self):
            return len(self._data)

    product = {
        "name": "Kava ACME 250 g",
        "brand": None,
        "chains": [
            FrozenBrand({"chain": "x", "brand": "ACME"}),
            types.MappingProxyType({"chain": "y", "brand": "ACME"}),
            "bare-string-test-helper",  # not a Mapping: still skipped
        ],
    }
    # Both Mapping-shaped votes count (majority "acme"); the bare string is
    # skipped, so it never appears among the candidates.
    assert _resolve_brand(product) == ("acme", ["acme"])


# ---------------------------------------------------------------------------
# The proving pins: basket byte-identical, search products byte-identical.
# ---------------------------------------------------------------------------


def test_search_products_are_byte_identical_after_grouping():
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    products = data["products"]
    before = hashlib.sha256(
        json.dumps(products, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    group_search_cards(products)
    after = hashlib.sha256(
        json.dumps(products, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    assert before == after
    # and the grouping itself is non-empty on the fixture (grouped cards exist)
    assert group_search_cards(products)


def test_route_single_result_response_omits_groups(monkeypatch):
    # Route-level additive-shape proof: a one-result /v2/search response must
    # NOT carry the ``groups`` key at all, so its serialized shape stays
    # byte-identical to the pre-#410 response. (group_search_cards returns []
    # for a single row, and the route only sets body["groups"] when truthy.)
    import service.routers.v2 as v2
    from service.config import settings

    monkeypatch.setattr(settings, "v2_rate_limit_per_min", 100_000, raising=False)
    single = [_fixture_products()[0]]

    class _EmptyDB:
        async def fetch(self, sql, *args):
            return []

        async def fetchrow(self, sql, *args):
            return None

        async def fetchval(self, sql, *args):
            return None

    class _NoLemmas:
        async def ensure_loaded(self, db):
            return {}

        def listings_ready(self):
            return False

    async def _one_match(q, limit, chain_ids, fuzzy, **kw):
        return [(1000, 1.0)]

    async def _one_build(product_ids, date, town_slug, chain_codes, *a, **kw):
        return [dict(single[0])]

    monkeypatch.setattr(v2, "_v2db", lambda: _EmptyDB())
    monkeypatch.setattr(v2, "_lemma_lookup", _NoLemmas())
    monkeypatch.setattr(v2, "_search_matched_product_ids", _one_match)
    monkeypatch.setattr(v2, "_build_products_response", _one_build)

    body = asyncio.run(
        v2.search_products(
            q="kava",
            town=None,
            chains=None,
            date=None,
            limit=100,
            fuzzy=False,
            include_unavailable=False,
        )
    )
    assert len(body["products"]) == 1
    assert "groups" not in body  # additive key absent -> shape unchanged


TOWN_ROW = {
    "id": 7,
    "slug": "djakovo",
    "name": "Đakovo",
    "municipality": None,
    "county": None,
    "lat": 45.31,
    "lon": 18.42,
    "town_has_mapping": True,
}
PRICE_DATE = dt.date(2026, 12, 11)


def _basket_db(data: dict[str, Any]):
    """FakeDB answering the basket route's queries from the vendored fixture.

    Same pattern as tests/test_eggunit_253.py (SQL-marker dispatch, no DB).
    """
    products = data["products"]
    chain_codes = sorted({ch["chain"] for pr in products for ch in pr["chains"]})
    chain_id_of = {code: 10 + i for i, code in enumerate(chain_codes)}
    product_rows = [
        {"id": 1000 + i, "ean": pr["ean"], "name": pr["name"]}
        for i, pr in enumerate(products)
    ]
    cp_rows: list[dict[str, Any]] = []
    price_rows: list[dict[str, Any]] = []
    store_rows: list[dict[str, Any]] = []
    store_of_chain: dict[str, int] = {}
    sid = 900
    for i, pr in enumerate(products):
        pid = 1000 + i
        for j, ch in enumerate(pr["chains"]):
            cp_id = pid * 100 + j
            cp_rows.append(
                {
                    "id": cp_id,
                    "chain_id": chain_id_of[ch["chain"]],
                    "product_id": pid,
                    "name": ch["name"],
                    "quantity": ch["quantity"],
                    "unit": ch["unit"],
                }
            )
            if ch["chain"] not in store_of_chain:
                sid += 1
                store_of_chain[ch["chain"]] = sid
                store_rows.append(
                    {
                        "store_id": sid,
                        "chain_code": ch["chain"],
                        "store_code": f"S{sid}",
                        "address": None,
                        "store_type": None,
                    }
                )
            min_price = ch.get("min_price")
            if min_price is not None:
                unit_price_min = ch.get("unit_price_min")
                price_rows.append(
                    {
                        "chain_product_id": cp_id,
                        "store_id": store_of_chain[ch["chain"]],
                        "price_date": PRICE_DATE,
                        "eff_price": Decimal(str(min_price)),
                        "regular_price": Decimal(str(min_price)),
                        "special_price": None,
                        "unit_price": (
                            Decimal(str(unit_price_min))
                            if unit_price_min is not None
                            else None
                        ),
                        "anchor_price": None,
                        "anchor_price_date": None,
                        "special_sale_type": None,
                        "best_price_30": None,
                    }
                )

    class BasketDB:
        async def fetch(self, sql, *args):
            if "cjena.store_town st" in sql:
                return store_rows
            if "FROM public.products" in sql and "ean = ANY" in sql:
                return product_rows
            if "FROM public.chain_products" in sql:
                return cp_rows
            if "SELECT id, code FROM public.chains" in sql:
                return [{"id": chain_id_of[c], "code": c} for c in chain_codes]
            if "FROM public.prices" in sql and "anchor_price_date" in sql:
                return price_rows
            return []

        async def fetchrow(self, sql, *args):
            if "cjena.towns" in sql or "store_town" in sql:
                return TOWN_ROW
            return None

        async def fetchval(self, sql, *args):
            return None

    return BasketDB()


def test_basket_picks_are_byte_identical(monkeypatch):
    import service.routers.v2 as v2
    from service.config import settings

    # monkeypatch.setattr restores the setting after the test (no shared-state
    # leak). Provenance of the pin: the committed baseline
    # ``tests/fixtures/basket_baseline_410.json`` was generated at gh/main
    # 5127d8fee3cdbd6f0bf6b3a0da2f7b5e3e658e27 (the pre-#410 main) and is
    # byte-identical to the response at this branch head — the basket route is
    # untouched by #410 (``git diff gh/main HEAD -- service/routers/v2.py``
    # shows only the ``search_products`` groups wiring). This test compares the
    # live basket response against that committed baseline, not a bare constant.
    monkeypatch.setattr(settings, "v2_rate_limit_per_min", 100_000, raising=False)
    data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    monkeypatch.setattr(v2, "_v2db", lambda: _basket_db(data))
    out = asyncio.run(
        v2.basket(
            town="djakovo",
            eans=",".join(pr["ean"] for pr in data["products"]),
            chains=None,
        )
    )
    assert out["items_requested"] == 30
    assert out["unknown_eans"] == []
    # The single clock-derived field (as_of) is normalised; every other byte
    # of the basket response is pinned against the committed pre-change
    # baseline. Identical pre- and post-#410.
    out["as_of"] = "PINNED"
    digest = hashlib.sha256(
        json.dumps(out, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    # Integrity check on the committed baseline itself, then the live response
    # against that baseline.
    baseline = json.loads(BASKET_BASELINE_PATH.read_text(encoding="utf-8"))
    baseline_digest = hashlib.sha256(
        json.dumps(baseline, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    assert baseline_digest == BASKET_PIN_SHA256
    assert digest == BASKET_PIN_SHA256
