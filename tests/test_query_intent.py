"""Fixture contract for CAT-6's checked-in query-intent table."""

from __future__ import annotations

import unicodedata
from pathlib import Path

import yaml


TABLE_PATH = Path(__file__).parents[1] / "data" / "query_intent.yaml"


def _fold_query(value: str) -> str:
    value = value.lower().replace("đ", "d")
    value = unicodedata.normalize("NFKD", value)
    value = "".join(char for char in value if not unicodedata.combining(char))
    return " ".join(value.split())


def _table() -> dict:
    with TABLE_PATH.open(encoding="utf-8") as source:
        return yaml.safe_load(source)


def _leaf_ids(table: dict, query: str) -> list[str]:
    return table["queries"][_fold_query(query)]["leaf_ids"]


def test_required_query_to_leaf_fixtures() -> None:
    table = _table()

    assert _leaf_ids(table, "kava") == [
        "kava.mljevena",
        "kava.zrno",
        "kava.kapsule",
        "kava.instant",
    ]
    assert _leaf_ids(table, "toaletni papir") == ["hig.toaletni_papir"]
    assert _leaf_ids(table, "skyr borovnica") == ["skyr"]
    assert _leaf_ids(table, "zobeni napitak") == ["mlijeko.biljno"]
    assert _leaf_ids(table, "riža") == ["tj.riza"]
    assert _leaf_ids(table, "naranča") == ["voce.agrumi"]
    assert _leaf_ids(table, "mlijeko") == [
        "mlijeko.svjeze",
        "mlijeko.trajno",
        "mlijeko.bez_laktoze",
    ]


def test_kava_napitak_is_reachable_for_exact_to_go_and_iced_queries() -> None:
    table = _table()
    dry_coffee = [
        "kava.mljevena",
        "kava.zrno",
        "kava.kapsule",
        "kava.instant",
    ]

    assert _leaf_ids(table, "kava") == dry_coffee
    for query in ("kava to go", "to go kava", "ledena kava", "kava ledena"):
        assert _leaf_ids(table, query) == [*dry_coffee, "kava.napitak"]
    assert table["queries"]["skyr borovnica"]["variant"] == "borovnica"


def test_keys_are_folded_and_lemmas_keep_taxonomy_include_provenance() -> None:
    table = _table()

    assert all(query == _fold_query(query) for query in table["queries"])
    assert "riza" in table["queries"]
    assert "naranca" in table["queries"]
    assert "narance" in table["queries"]

    lemmas = table["lemma_to_leaf"]
    expected = {
        "kava": "kava.mljevena",
        "kava u zrnu": "kava.zrno",
        "kapsule": "kava.kapsule",
        "kapsula": "kava.kapsule",
        "instant kava": "kava.instant",
        "toaletni papir": "hig.toaletni_papir",
        "skyr": "skyr",
        "zobeni napitak": "mlijeko.biljno",
        "riza": "tj.riza",
        "naranca": "voce.agrumi",
        "narance": "voce.agrumi",
        "mlijeko": "mlijeko.svjeze",
        "trajno mlijeko": "mlijeko.trajno",
        "mlijeko bez laktoze": "mlijeko.bez_laktoze",
    }
    assert {lemma: lemmas[lemma]["leaf_id"] for lemma in expected} == expected
    assert all(lemma == _fold_query(lemma) for lemma in lemmas)
    assert all(row["leaf_id"] for row in lemmas.values())
    assert all(row["taxonomy_include"] for row in lemmas.values())
    assert all(
        lemma == _fold_query(str(row["taxonomy_include"]))
        for lemma, row in lemmas.items()
    )


def test_provenance_does_not_claim_an_unavailable_top_500_export() -> None:
    provenance = _table()["provenance"]

    assert provenance["taxonomy"] == {
        "source": "categories-20261211/taxonomy.yaml",
        "sha256": "480ea1b79631ef66a554c23283d9b767de6bc5838bca3a4bc949add4a65d3125",
        "version": 1,
        "derivation": (
            "lemma_to_leaf is the checked-in audited snapshot of reviewed "
            "taxonomy inc phrases"
        ),
    }
    assert provenance["top_500_status"] == "blocked_missing_source_export"
    assert provenance["follow_up_issue"] == "#415"
    assert provenance["available_query_sources"]
