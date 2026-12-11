"""In-repo unit metric and replay accounting (crawler#281, RC3-T4a).

Inline fixtures: one clean row, one row per defect kind (zero_price,
no_unit_price, unit_arith, name_vs_base_qty, multipack_count), one
matched and one unmatched replay row, plus the unrounded gate and the
coverage-drop gate. These tests fail while tools/unit_metric.py and
tools/replay_sweep.py do not exist.
"""

import json

import pytest

from tools.replay_sweep import price_row_for, replay
from tools.unit_metric import (
    COVERAGE_BASELINE_PCT,
    main,
    measure,
    run_metric,
)


def _row(
    ean: str,
    *,
    name: str,
    unit: str | None,
    min_price: float | None,
    base_quantity: float | None,
    unit_price_min: float | None,
    chain: str = "konzum",
) -> dict:
    """One priced (ean, chain) row in the cached /v2/search response shape."""
    return {
        "ean": ean,
        "name": name,
        "unit": unit,
        "chains": [
            {
                "chain": chain,
                "code": f"C{ean}",
                "name": name,
                "unit": unit,
                "min_price": min_price,
                "base_quantity": base_quantity,
                "unit_price_min": unit_price_min,
            }
        ],
    }


CLEAN = _row(
    "1001",
    name="MLIJEKO 1,00L",
    unit="L",
    min_price=1.02,
    base_quantity=1.0,
    unit_price_min=1.02,
)
ZERO_PRICE = _row(
    "1002",
    name="KAVA 250G",
    unit="kg",
    min_price=0.0,
    base_quantity=None,
    unit_price_min=None,
)
NO_UNIT_PRICE = _row(
    "1003",
    name="KRUH ŠNITA",
    unit=None,
    min_price=2.0,
    base_quantity=1.0,
    unit_price_min=None,
)
UNIT_ARITH = _row(
    "1004",
    name="MLIJEKO 1,00L",
    unit="L",
    min_price=2.0,
    base_quantity=1.0,
    unit_price_min=1.5,
)
NAME_VS_BASE_QTY = _row(
    "1005",
    name="MLIJEKO 2,00L",
    unit="L",
    min_price=1.0,
    base_quantity=1.0,
    unit_price_min=1.0,
)
MULTIPACK = _row(
    "1006",
    name="MLIJEKO 1,00L -12/1-",
    unit="L",
    min_price=1.02,
    base_quantity=1.0,
    unit_price_min=1.02,
)
SINGLE_ONE_OVER_ONE = _row(
    "1007",
    name="MLIJEKO 1/1 1,00L",
    unit="L",
    min_price=1.03,
    base_quantity=1.0,
    unit_price_min=1.03,
)


def _write(tmp_path, products):
    (tmp_path / "replayed.json").write_text(
        json.dumps({"data": {"products": products}}), encoding="utf-8"
    )
    return tmp_path


def _clean_row(ean: str, i: int) -> dict:
    """A judged, defect-free row used to lift fixture coverage above the
    stored baseline (the coverage gate is not a CLI knob, crawler#302)."""
    return _row(
        ean,
        name=f"MLIJEKO 1,00L {i}",
        unit="L",
        min_price=1.02 + i / 1000,
        base_quantity=1.0,
        unit_price_min=1.02 + i / 1000,
    )


def test_each_defect_kind_and_clean_row(tmp_path):
    _write(
        tmp_path,
        [
            CLEAN,
            ZERO_PRICE,
            NO_UNIT_PRICE,
            UNIT_ARITH,
            NAME_VS_BASE_QTY,
            MULTIPACK,
            SINGLE_ONE_OVER_ONE,
        ],
    )
    result = run_metric(tmp_path, max_rate=100.0)
    assert result["rows"] == 7
    # Original kinds unchanged; multipack_count is an ADDITIONAL kind only.
    assert result["original"]["by_kind"] == {
        "zero_price": 1,
        "no_unit_price": 1,
        "unit_arith": 1,
        "name_vs_base_qty": 1,
    }
    assert result["original"]["defects"] == 4
    assert "multipack_count" not in result["original"]["by_kind"]
    assert result["with_multipack_count"]["by_kind"] == {
        "zero_price": 1,
        "no_unit_price": 1,
        "unit_arith": 1,
        "name_vs_base_qty": 1,
        "multipack_count": 1,
    }
    assert result["with_multipack_count"]["defects"] == 5


def test_gate_uses_unrounded_rate_and_exits_on_threshold(tmp_path):
    # 2 defects / 3 rows = 66.666... % — the rounded display would hide it.
    _write(tmp_path, [CLEAN, NO_UNIT_PRICE, UNIT_ARITH])
    result = run_metric(tmp_path, max_rate=1.0)
    assert result["original"]["rate_pct"] == pytest.approx(100 * 2 / 3)
    assert result["original"]["rate_pct"] != 66.7
    assert result["gate"]["passed"] is False
    assert main([str(tmp_path), "--max-rate", "1.0"]) == 1


def test_rate_gate_passes_at_or_below_threshold(tmp_path):
    # The coverage gate is tied to the stored baseline (not a CLI knob), so
    # the fixture carries enough clean rows to clear it and isolates the rate
    # gate (crawler#302, Luna FIX).
    extra = [_clean_row(f"30{i:02d}", i) for i in range(20)]
    _write(tmp_path, [CLEAN, SINGLE_ONE_OVER_ONE, *extra])
    result = run_metric(tmp_path, max_rate=1.0)
    assert result["gate"]["passed"] is True
    assert result["gate"]["rate_pct"] == 0.0
    assert main([str(tmp_path), "--max-rate", "1.0"]) == 0


def test_coverage_counts_judged_vs_skipped_rows(tmp_path):
    no_unit = _row(
        "1008",
        name="SET JAJA",
        unit=None,
        min_price=6.99,
        base_quantity=None,
        unit_price_min=None,
    )
    _write(tmp_path, [CLEAN, MULTIPACK, no_unit])
    result = run_metric(tmp_path, max_rate=100.0, coverage_baseline=100.0)
    coverage = result["coverage"]
    assert coverage["rows"] == 3
    assert coverage["judged"] == 1
    assert coverage["skipped"] == 2
    assert coverage["skipped_multipack"] == 1
    assert coverage["skipped_missing_unit"] == 1
    assert coverage["pct"] == pytest.approx(100 / 3)


def test_n_over_one_retail_markers_are_skipped_as_multipacks(tmp_path):
    # crawler#302 regression pin: the retail "N/1" convention (e.g. "12/1",
    # "1/1", "6/1") is a multipack marker and must be skipped from coverage.
    # The MULTI character class [x×*/] already includes "/", so every N/1
    # form below is counted as skipped_multipack, never judged.
    six_over_one = _row(
        "2001",
        name="PIVO 6/1",
        unit="L",
        min_price=6.99,
        base_quantity=3.0,
        unit_price_min=2.33,
    )
    one_over_one = _row(
        "2002",
        name="MLIJEKO 1/1 1,00L",
        unit="L",
        min_price=1.03,
        base_quantity=1.0,
        unit_price_min=1.03,
    )
    twelve_over_one = _row(
        "2003",
        name="MLIJEKO 1,00L -12/1-",
        unit="L",
        min_price=1.02,
        base_quantity=1.0,
        unit_price_min=1.02,
    )
    _write(tmp_path, [six_over_one, one_over_one, twelve_over_one])
    result = run_metric(tmp_path, max_rate=100.0, coverage_baseline=100.0)
    coverage = result["coverage"]
    assert coverage["rows"] == 3
    assert coverage["judged"] == 0
    assert coverage["skipped_multipack"] == 3


def test_coverage_gate_fails_on_more_than_two_point_drop(tmp_path):
    # 10 priced rows, 2 without a unit -> coverage 80 % < baseline - 2 pts.
    no_unit = _row(
        "1008",
        name="SET JAJA",
        unit=None,
        min_price=6.99,
        base_quantity=6.0,
        unit_price_min=1.165,
    )
    # Distinct eans: rows are keyed by (ean, chain) like the cached feed.
    clean_rows = [
        _row(
            f"20{i:02d}",
            name=f"MLIJEKO 1,00L {i}",
            unit="L",
            min_price=1.02 + i / 1000,
            base_quantity=1.0,
            unit_price_min=1.02 + i / 1000,
        )
        for i in range(8)
    ]
    _write(
        tmp_path,
        clean_rows
        + [
            no_unit,
            _row(
                "1009",
                name="KAVA 250G",
                unit=None,
                min_price=3.0,
                base_quantity=0.25,
                unit_price_min=12.0,
            ),
        ],
    )
    result = run_metric(tmp_path, max_rate=100.0)
    assert result["coverage"]["pct"] == pytest.approx(80.0)
    assert result["coverage"]["baseline_pct"] == COVERAGE_BASELINE_PCT
    assert result["coverage_gate"]["passed"] is False
    assert main([str(tmp_path), "--max-rate", "100.0"]) == 1


def test_cli_cannot_lower_the_coverage_baseline(tmp_path):
    # crawler#302 (Luna FIX): the coverage gate is tied to the stored baseline
    # and is not a CLI knob — --coverage-baseline must be rejected, so a run
    # can never pass despite a coverage drop by lowering the baseline.
    _write(
        tmp_path,
        [
            CLEAN,
            _row(
                "1008",
                name="X",
                unit=None,
                min_price=1.0,
                base_quantity=1.0,
                unit_price_min=1.0,
            ),
        ],
    )
    with pytest.raises(SystemExit):
        main([str(tmp_path), "--max-rate", "100.0", "--coverage-baseline", "0"])
    # The test API can still inject a baseline (that is the supported seam).
    assert (
        run_metric(tmp_path, max_rate=100.0, coverage_baseline=0.0)["coverage_gate"][
            "passed"
        ]
        is True
    )


def test_output_keeps_original_metric_as_separate_line(tmp_path, capsys):
    # Clean rows lift coverage above the stored baseline so the run exits 0
    # with the coverage gate tied to COVERAGE_BASELINE_PCT (crawler#302).
    extra = [_clean_row(f"40{i:02d}", i) for i in range(20)]
    _write(tmp_path, [CLEAN, MULTIPACK, NO_UNIT_PRICE, *extra])
    assert main([str(tmp_path), "--max-rate", "100.0"]) == 0
    out = capsys.readouterr().out
    assert "original" in out
    assert "multipack_count" in out
    assert "judged" in out
    assert "skipped" in out
    # The JSON payload still carries both metrics.
    payload = json.loads(out[out.index("{") :])
    assert payload["original"]["defects"] == 1
    assert payload["with_multipack_count"]["defects"] == 2


def test_measure_is_pure_over_row_map():
    rows = {("1001", "konzum"): (CLEAN, CLEAN["chains"][0])}
    result = measure(rows, max_rate=1.0)
    assert result["rows"] == 1
    assert result["original"]["defects"] == 0


def test_price_row_for_matched_uses_the_single_raw_quote():
    row, matched = price_row_for({("2.50", "2.00", "1.25")}, 2.5)
    assert matched is True
    assert row["eff_price"] == 2.5
    assert row["regular_price"] == 2.5
    assert row["special_price"] == 2.0
    assert row["unit_price"] == 1.25


def test_price_row_for_unmatched_is_never_filled():
    # No archive quote at all: counted unmatched, every invented value None.
    row, matched = price_row_for(set(), 2.5)
    assert matched is False
    assert row["eff_price"] == 2.5
    assert row["regular_price"] is None
    assert row["special_price"] is None
    assert row["unit_price"] is None
    # More than one candidate quote is ambiguous, also never filled.
    row2, matched2 = price_row_for({("2.50", "", ""), ("2.50", "", "1.0")}, 2.5)
    assert matched2 is False
    assert row2["regular_price"] is None
    assert row2["unit_price"] is None


def test_replay_creates_a_missing_quote_cache_parent_dir(tmp_path):
    # crawler#302 (Luna FIX): a custom --quote-cache path whose parent
    # directory does not exist must not crash at write_bytes(); replay()
    # creates the parent before writing the pickle cache.
    cache = tmp_path / "cache"
    cache.mkdir()
    cache.joinpath("x.json").write_text(
        json.dumps(
            {
                "data": {
                    "products": [
                        {
                            "ean": "1001",
                            "name": "MLIJEKO 1,00L",
                            "unit": "L",
                            "chains": [
                                {
                                    "chain": "konzum",
                                    "code": "C1",
                                    "name": "MLIJEKO 1,00L",
                                    "quantity": None,
                                    "raw_unit": None,
                                    "brand": None,
                                    "category": None,
                                    "min_price": 1.02,
                                    "price_date": "2026-12-08",
                                }
                            ],
                        }
                    ]
                }
            }
        )
    )
    output = tmp_path / "out"
    archive = tmp_path / "archive"
    archive.mkdir()
    quote_cache = tmp_path / "nested" / "does" / "not" / "exist" / "quotes.pkl"
    assert not quote_cache.parent.exists()

    stats = replay(cache, output, archive, quote_cache)

    assert stats["rows"] == 1
    assert quote_cache.exists()
    assert quote_cache.parent.is_dir()


def test_replay_price_disagreement_is_impossible_by_construction(tmp_path):
    # crawler#302 (Luna BLOCK finding 1, dropped with measurement): archive
    # quotes are keyed by their effective price (special_price or price) and
    # the cached-row lookup key includes the cached min_price, so a match can
    # only occur when the cached price EQUALS the archive effective price.
    # The eff_price handed to price_row_for is exactly that value, so the
    # replayed price can never disagree with the matched quote; a row whose
    # min_price has no archive quote at that price is counted unmatched and
    # keeps its cached price (never filled from a different-priced quote).
    import csv
    import io
    import zipfile

    cache = tmp_path / "cache"
    cache.mkdir()
    cache.joinpath("x.json").write_text(
        json.dumps(
            {
                "data": {
                    "products": [
                        {
                            "ean": "A",
                            "name": "MLIJEKO 1,00L",
                            "unit": "L",
                            "chains": [
                                {
                                    "chain": "konzum",
                                    "code": "C1",
                                    "name": "MLIJEKO 1,00L",
                                    "quantity": None,
                                    "raw_unit": None,
                                    "brand": None,
                                    "category": None,
                                    "min_price": 1.02,
                                    "price_date": "2026-12-08",
                                }
                            ],
                        },
                        {
                            "ean": "B",
                            "name": "KAVA 250G",
                            "unit": "g",
                            "chains": [
                                {
                                    "chain": "konzum",
                                    "code": "C2",
                                    "name": "KAVA 250G",
                                    "quantity": None,
                                    "raw_unit": None,
                                    "brand": None,
                                    "category": None,
                                    "min_price": 2.5,
                                    "price_date": "2026-12-08",
                                }
                            ],
                        },
                    ]
                }
            }
        )
    )
    archive = tmp_path / "archive"
    archive.mkdir()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["product_id", "price", "special_price", "unit_price"])
    w.writerow(["C1", "1.20", "1.02", "0.90"])  # effective 1.02 == A's min_price
    w.writerow(["C2", "1.02", "", "0.80"])  # effective 1.02 != B's min_price
    with zipfile.ZipFile(archive / "2026-12-08.zip", "w") as zf:
        zf.writestr("konzum/prices.csv", buf.getvalue())

    stats = replay(cache, tmp_path / "out", archive, tmp_path / "qc" / "quotes.pkl")

    assert stats == {"rows": 2, "matched": 1, "unmatched": 1}
    products = json.loads((tmp_path / "out" / "replayed.json").read_text())["data"][
        "products"
    ]
    by_ean = {p["ean"]: p for p in products}
    # The matched row's replayed price equals the archive effective price.
    assert by_ean["A"]["chains"][0]["min_price"] == 1.02
    # The unmatched row keeps its cached price; it is never filled from the
    # archive quote at a different effective price.
    assert by_ean["B"]["chains"][0]["min_price"] == 2.5
