"""Validator tests for data/taxonomy.yaml — crawler issue #403 (CAT-1).

Pins the v1 taxonomy shape and the categories contract
(``docs/contracts/categories.md``):

* the YAML parses;
* leaf ids and parent ids are unique;
* every leaf's parent exists among the declared parents;
* every unit is in {kg, l, kom, pranje, list, m};
* no YAML anchors/aliases in the raw text — the ``'&go'`` leaf phrase is
  quoted, so an unquoted ``&`` (or ``*``) outside quotes/comments is a
  failure;
* the v1 shape is pinned: 135 leaves, 22 parents;
* every leaf has a non-empty ``inc`` EXCEPT the catch-all ``ostalo``;
* the 7 A7 leaves exist (``ostalo.duhan``, ``ostalo.tisak``,
  ``ostalo.bonovi``, ``ostalo.igracke``, ``ostalo``, ``osn.sladila``,
  ``osn.vitamini``).

Plus loader smoke tests: ``service.taxonomy.load_taxonomy`` loads the
committed file and the minimal lookups work. No database, no network.

Prove: ``uv run pytest tests/test_taxonomy.py -q``
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from service.taxonomy import (
    ALLOWED_UNITS,
    TaxonomyError,
    assert_no_yaml_anchors,
    get_leaf,
    leaves_for_parent,
    load_taxonomy,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TAXONOMY_PATH = REPO_ROOT / "data" / "taxonomy.yaml"

EXPECTED_LEAF_COUNT = 135
EXPECTED_PARENT_COUNT = 22
A7_LEAF_IDS = [
    "ostalo.duhan",
    "ostalo.tisak",
    "ostalo.bonovi",
    "ostalo.igracke",
    "ostalo",
    "osn.sladila",
    "osn.vitamini",
]


@pytest.fixture(scope="module")
def raw_text() -> str:
    return TAXONOMY_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def doc(raw_text: str) -> dict:
    return yaml.safe_load(raw_text)


def test_taxonomy_file_exists() -> None:
    assert TAXONOMY_PATH.is_file(), f"{TAXONOMY_PATH} is missing"


def test_yaml_parses(doc: dict) -> None:
    assert isinstance(doc, dict)
    assert doc.get("version") == 1


def test_leaf_ids_unique(doc: dict) -> None:
    ids = [leaf["id"] for leaf in doc["leaves"]]
    assert len(ids) == len(set(ids)), "duplicate leaf ids"


def test_parent_ids_unique(doc: dict) -> None:
    ids = [parent["id"] for parent in doc["parents"]]
    assert len(ids) == len(set(ids)), "duplicate parent ids"


def test_every_leaf_parent_exists(doc: dict) -> None:
    parent_ids = {parent["id"] for parent in doc["parents"]}
    orphan = [leaf["id"] for leaf in doc["leaves"] if leaf["parent"] not in parent_ids]
    assert not orphan, f"leaves with unknown parent: {orphan}"


def test_units_in_allowed_set(doc: dict) -> None:
    bad = [
        (leaf["id"], leaf["unit"])
        for leaf in doc["leaves"]
        if leaf["unit"] not in ALLOWED_UNITS
    ]
    assert not bad, f"leaves with unknown unit: {bad}"


def test_no_yaml_anchors_or_aliases_in_raw_text(raw_text: str) -> None:
    """Independent raw-text scan: no unquoted ``&``/``*`` outside quotes and
    comments (the loader's own scanner is cross-checked at the end)."""
    i = 0
    n = len(raw_text)
    quote: str | None = None
    offenders: list[tuple[int, str]] = []
    while i < n:
        ch = raw_text[i]
        if quote is not None:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                if quote == "'" and i + 1 < n and raw_text[i + 1] == "'":
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            continue
        if ch == "#":
            while i < n and raw_text[i] != "\n":
                i += 1
            continue
        if ch in "&*":
            offenders.append((raw_text.count("\n", 0, i) + 1, ch))
        i += 1
    assert not offenders, f"unquoted YAML anchor/alias characters: {offenders}"
    # The quoted '&go' phrase must survive as a quoted scalar, and the
    # loader's scanner must agree on this file.
    assert "'&go'" in raw_text
    assert_no_yaml_anchors(raw_text)  # must not raise


def test_v1_shape_pinned(doc: dict) -> None:
    assert len(doc["leaves"]) == EXPECTED_LEAF_COUNT
    assert len(doc["parents"]) == EXPECTED_PARENT_COUNT


def test_inc_non_empty_except_catch_all(doc: dict) -> None:
    empty = [
        leaf["id"]
        for leaf in doc["leaves"]
        if not leaf.get("inc") and leaf["id"] != "ostalo"
    ]
    assert not empty, f"leaves with empty inc (only 'ostalo' may be): {empty}"
    catch_all = next(leaf for leaf in doc["leaves"] if leaf["id"] == "ostalo")
    assert catch_all["inc"] == [], "catch-all 'ostalo' must have empty inc by design"


def test_a7_leaves_exist(doc: dict) -> None:
    ids = {leaf["id"] for leaf in doc["leaves"]}
    missing = [leaf_id for leaf_id in A7_LEAF_IDS if leaf_id not in ids]
    assert not missing, f"A7 leaves missing: {missing}"


def test_loader_loads_committed_file() -> None:
    taxonomy = load_taxonomy(TAXONOMY_PATH)
    assert taxonomy.version == 1
    assert len(taxonomy.leaves) == EXPECTED_LEAF_COUNT
    assert len(taxonomy.parents) == EXPECTED_PARENT_COUNT


def test_loader_lookups() -> None:
    leaf = get_leaf("kava.mljevena")
    assert leaf is not None and leaf.id == "kava.mljevena"
    assert get_leaf("does.not.exist") is None
    ostalo_children = leaves_for_parent("ostalo")
    assert {leaf.id for leaf in ostalo_children} == {
        "ostalo.duhan",
        "ostalo.tisak",
        "ostalo.bonovi",
        "ostalo.igracke",
        "ostalo",
    }


def test_loader_rejects_bad_documents(tmp_path: Path) -> None:
    def write_and_load(mutate) -> None:
        doc_copy = yaml.safe_load(TAXONOMY_PATH.read_text(encoding="utf-8"))
        mutate(doc_copy)
        # Round-trip so shallow-copied rows do not share list objects —
        # safe_dump would then emit its own anchors and mask the intended
        # failure reason with an anchor error.
        doc_copy = yaml.safe_load(yaml.safe_dump(doc_copy, allow_unicode=True))
        path = tmp_path / "taxonomy.yaml"
        path.write_text(yaml.safe_dump(doc_copy, allow_unicode=True), encoding="utf-8")
        with pytest.raises(TaxonomyError):
            load_taxonomy(path)

    # duplicate leaf id
    def dup_leaf(doc: dict) -> None:
        doc["leaves"].append(dict(doc["leaves"][0]))

    # dangling parent
    def dangling_parent(doc: dict) -> None:
        doc["leaves"][0]["parent"] = "nepostoji"

    # bad unit
    def bad_unit(doc: dict) -> None:
        doc["leaves"][0]["unit"] = "gram"

    # empty inc outside the catch-all
    def empty_inc(doc: dict) -> None:
        doc["leaves"][0]["inc"] = []

    write_and_load(dup_leaf)
    write_and_load(dangling_parent)
    write_and_load(bad_unit)
    write_and_load(empty_inc)
