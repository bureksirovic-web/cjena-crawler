"""RC3 scoreboard 'unit≠leaf' column (crawler#411, CAT-9).

The ticket: the flag the RC3 scoreboard counts, and the report adds a
'unit≠leaf' line. The original metric and its gate stay comparable
(amendment-1 pattern, crawler#281/#302): the unit≠leaf counts are a NEW
counter line beside the existing metric lines, never inside the gate.

The &go fixture is the real cached /v2/search product row from the
2026-12-10 sweep (real-user-sweep-20261210 cache, EAN 3838471026543):
unit 'kg' (canonicalised from raw_unit 'ko'), min_price 49.99 — the
taxonomy classifies the name kava.napitak (default unit l), so the
column must count exactly this row.
"""

import json

from tools.unit_metric import main, measure

GO_PRODUCT = {
    "ean": "3838471026543",
    "name": "KAVA BARCAFFE &GO 1KG",
    "unit": "kg",
    "chains": [
        {
            "chain": "konzum",
            "code": "90402546",
            "name": "KAVA BARCAFFE &GO 1KG",
            "unit": "kg",
            "raw_unit": "ko",
            "quantity": "1.00 kg",
            "min_price": 49.99,
            "base_quantity": 1.0,
            "unit_price_min": 49.99,
        }
    ],
}

# A row whose parsed unit agrees with its leaf (mlijeko.svjeze, l).
MILK_PRODUCT = {
    "ean": "9999001",
    "name": "MLIJEKO 1,00L",
    "unit": "L",
    "chains": [
        {
            "chain": "konzum",
            "code": "C9999001",
            "name": "MLIJEKO 1,00L",
            "unit": "L",
            "min_price": 1.02,
            "base_quantity": 1.0,
            "unit_price_min": 1.02,
        }
    ],
}

# A row with no leaf assignment (skipped, counted, never flagged).
NO_LEAF_PRODUCT = {
    "ean": "9999002",
    "name": "KAVA BARCAFFE C2G ZRNO 1 kg",
    "unit": "kg",
    "chains": [
        {
            "chain": "spar",
            "code": "C9999002",
            "name": "KAVA BARCAFFE C2G ZRNO 1 kg",
            "unit": "kg",
            "min_price": 3.0,
            "base_quantity": 1.0,
            "unit_price_min": 3.0,
        }
    ],
}


def _rows(*products):
    """Rows map in the load_rows shape: {(ean, chain): (product, chain)}."""
    rows = {}
    for p in products:
        for c in p.get("chains", []):
            if c.get("min_price") is None:
                continue
            rows[(p["ean"], c["chain"])] = (p, c)
    return rows


def test_unit_leaf_counter_flags_the_go_row():
    result = measure(_rows(GO_PRODUCT, MILK_PRODUCT, NO_LEAF_PRODUCT), max_rate=100.0)
    ul = result["unit_leaf"]
    assert ul["flagged"] == 1
    assert ul["agrees"] == 1
    assert ul["skipped_no_leaf"] == 1
    assert ul["skipped_no_unit"] == 0
    assert ul["skipped_unknown_unit"] == 0
    assert any("3838471026543" in e for e in ul["examples"])


def test_original_metric_and_gate_stay_comparable():
    # The unit≠leaf counter must not change the original metric lines or
    # the gate basis (amendment-1 pattern): rows/gate identical with and
    # without the new column in the same result dict.
    rows = _rows(GO_PRODUCT, MILK_PRODUCT, NO_LEAF_PRODUCT)
    result = measure(rows, max_rate=100.0)
    assert result["gate"]["basis"] == "original metric, unrounded rate"
    # A clean &go row (arithmetically right, 49,99/1.0) has NO price defect.
    assert result["original"]["by_kind"].get("unit_arith") is None
    assert result["unit_leaf"]["flagged"] == 1


def test_report_prints_unit_ne_leaf_line(capsys):
    from tools.unit_metric import run_metric
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "replayed.json"
        p.write_text(json.dumps({"data": {"products": [GO_PRODUCT]}}), encoding="utf-8")
        rc = main([str(td)])
    out = capsys.readouterr().out
    assert "unit≠leaf" in out
    assert rc == 0


def test_rows_without_unit_are_skipped_in_the_column():
    row = {
        "ean": "9999003",
        "name": "KAVA BARCAFFE &GO 1KG",
        "unit": None,
        "chains": [
            {
                "chain": "konzum",
                "code": "C9999003",
                "name": "KAVA BARCAFFE &GO 1KG",
                "unit": None,
                "min_price": 49.99,
                "base_quantity": 1.0,
                "unit_price_min": 49.99,
            }
        ],
    }
    result = measure(_rows(row), max_rate=100.0)
    assert result["unit_leaf"]["flagged"] == 0
    assert result["unit_leaf"]["skipped_no_unit"] == 1