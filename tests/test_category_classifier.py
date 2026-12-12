import csv
import json
import sys
from pathlib import Path

import pytest
import yaml

from crawler.cli.classify_categories import main
from service.category_classifier import CategoryClassifier, fold

FIXTURES = Path(__file__).parent / "fixtures" / "category_classifier"
CASES = json.loads((FIXTURES / "cases.json").read_text(encoding="utf-8"))


@pytest.fixture
def leaves():
    return yaml.safe_load((FIXTURES / "taxonomy.yaml").read_text(encoding="utf-8"))[
        "leaves"
    ]


@pytest.mark.parametrize("name,leaf,categories", CASES["owner"] + CASES["haiku"])
def test_category_regressions(leaves, name, leaf, categories):
    assert CategoryClassifier(leaves).classify(name, categories.split(";")) == leaf


@pytest.mark.parametrize(
    "name,categories,expected",
    [
        ("MED", "", "dor.dzem"),
        ("Međimurske", "", None),
        ("Nar pak", "", "voce.ostalo"),
        ("Kruh NARODNI", "", None),
        ("Sokovnik", "", None),
        ("Vegetarijanski burger", "Hrana", None),
        ("Nektarina", "Hrana", "voce.ostalo"),
        ("Čokolada s rižom", "Hrana", "sl.cokolada"),
        ("Sok", "SREDSTVA ZA ČIŠĆENJE", None),
        ("LEGO set", "Bezalkoholna pića", None),
        ("JANA LED.ČAJ LIMUN", "Bezalkoholna pića", "pice.ledeni_caj"),
        ("Toaletni papir", "Hrana", None),
        ("Toaletni papir", "Hrana;Proizvodi za kućanstvo", "hig.toaletni_papir"),
        ("Sok", "Hrana;Proizvodi za kućanstvo", "pice.sok"),
        ("Hrana za mačke s piletinom", "NEPREHRANA", "ljub.macke"),
        ("Mlijeko 2,8%mm", "Hrana", "mlijeko.trajno"),
        ("UHT MLIJEKO BEZ LAKTOZE", "Hrana", "mlijeko.bez_laktoze"),
        ("BRUSNICA SUHA", "Hrana", "voce.suho"),
        ("FINISHLINE METLICE BRISAČA", "NEPREHRANA", None),
        ("KUKURUZ ŠEĆERAC", "Hrana", "kon.povrce"),
        ("TOMI Dog Govedina", "Hrana;NEPREHRANA", "ljub.psi"),
        ("JANA LED.ČAJ LIMUN", "PIĆE", "pice.ledeni_caj"),
        ("PUDING PROTEINSKI", "HRANA", None),
        ("", "NEPREHRANA", None),
        ("231-A", "", None),
    ],
)
def test_boundaries_and_gate(leaves, name, categories, expected):
    assert CategoryClassifier(leaves).classify(name, categories.split(";")) == expected


def test_folding():
    assert fold("Đumbir, ŠEĆER &GO 2,8%") == "dumbir secer & go 2.8"


def test_tied_taxonomy_rules_abstain():
    leaves = [
        {"id": "a", "parent": "parent", "inc": ["hrana"]},
        {"id": "b", "parent": "parent", "inc": ["hrana"]},
    ]
    assert CategoryClassifier(leaves).classify("Hrana") is None


def test_lemma_fallback_preserves_vetoes_and_strong_matches(leaves):
    calls = []

    def lemmatize(name):
        calls.append(name)
        return {
            "Rižom": "riža",
            "Napitak s rižom": "napitak s riža",
            "Limunom sokom": "limun sok",
            "Sokom": "sok",
        }[name]

    classifier = CategoryClassifier(leaves, lemmatize)
    assert classifier.classify("Rižom") == "tj.riza"
    assert classifier.classify("Napitak s rižom") is None
    assert classifier.classify("Limunom sokom") == "pice.sok"
    assert classifier.classify("Sokom", ["Kozmetika"]) is None
    assert classifier.classify("Keksi od riže") == "sl.keksi"
    assert calls == ["Rižom", "Napitak s rižom", "Limunom sokom", "Sokom"]


def test_csv_keeps_source_columns(monkeypatch, tmp_path, capsys):
    source, output = tmp_path / "input.csv", tmp_path / "proposals.csv"
    rows = [
        ["001", "000234", "Sok", "??", "HRANA"],
        ["002", "studenac:034", "", "??", ""],
    ]
    with source.open("w", newline="", encoding="utf-8") as handle:
        csv.writer(handle).writerows(rows)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "classify_categories",
            "--taxonomy",
            str(FIXTURES / "taxonomy.yaml"),
            "--rules-only",
            str(source),
            str(output),
        ],
    )
    main()
    with output.open(newline="", encoding="utf-8") as handle:
        assert list(csv.reader(handle)) == [[*rows[0], "pice.sok"], [*rows[1], ""]]
    assert capsys.readouterr().out == "Coverage: 1/2 (50.00%)\n"
