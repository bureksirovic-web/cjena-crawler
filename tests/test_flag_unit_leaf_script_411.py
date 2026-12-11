"""Stateful unit≠leaf flag writer (crawler#411, CAT-9).

``scripts/flag_unit_leaf.py`` reads crawl product CSVs and writes the
unit-vs-leaf flag as NEW records — append-only JSONL or INSERT-only into
a scratch database (process rule 1: ``cjena_scratchdb_<pid>_<rand>``,
never ``cjena``, never a reserved ``cjena_*`` name). Source rows are
read-only: names, units, quantities, EANs and prices are never changed.

The DB-backed test skips with a visible count when no scratch DB can be
provisioned (createdb measured DENIED for role tomi on 2026-12-11; the
needs-admin issue carries the exact command). Set CJENA_REQUIRE_DB=1 to
fail closed instead of skipping.
"""

import csv
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests._db_provision import provision_scratch, deprovision

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "flag_unit_leaf.py"

# The real konzum crawl row for EAN 3838471026543 (crawl-root/data/
# 2026-12-06/konzum/products.csv, verbatim field order).
GO_ROW = [
    "90402546",
    "3838471026543",
    "KAVA BARCAFFE &GO 1KG",
    "BARCAFFE",
    "",
    "ko",
    "1.00 kg",
]
HEADER = ["product_id", "barcode", "name", "brand", "category", "unit", "quantity"]


def _write_csv(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        w.writerows(rows)


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        cwd=REPO,
        timeout=120,
    )


def test_go_row_is_flagged_and_source_csv_is_untouched(tmp_path):
    src = tmp_path / "konzum" / "products.csv"
    src.parent.mkdir()
    _write_csv(src, [GO_ROW])
    before = src.read_bytes()
    out = tmp_path / "flags.jsonl"
    r = _run("--csv", str(src), "--out", str(out))
    assert r.returncode == 0, r.stderr
    # Never overwrite: the source CSV is byte-identical after the run.
    assert src.read_bytes() == before
    recs = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert len(recs) == 1
    rec = recs[0]
    # The flag fires: leaf kava.napitak (unit l) vs the REAL parsed unit. The
    # unit column "ko" is a placeholder; the quantity "1.00 kg" carries the mass,
    # so the comparison unit is kg (Luna finding on PR #424: quantity mass/volume
    # wins over the unit column — kg vs l, not kom vs l).
    assert rec["unit_ne_leaf"] is True
    assert rec["leaf_id"] == "kava.napitak"
    assert rec["leaf_unit"] == "l"
    assert rec["parsed_unit"] == "kg"
    assert rec["status"] == "flagged"
    # Source facts are copied verbatim, never rewritten.
    assert rec["ean"] == "3838471026543"
    assert rec["name"] == "KAVA BARCAFFE &GO 1KG"
    assert rec["raw_unit"] == "ko"
    assert rec["raw_quantity"] == "1.00 kg"
    assert rec["source_chain"] == "konzum"


def test_agreeing_and_unclassified_rows_are_recorded_not_flagged(tmp_path):
    milk = ["M1", "111", "MLIJEKO 1,00L", "", "", "l", ""]
    zrno = ["M2", "222", "KAVA BARCAFFE C2G ZRNO 1 kg", "", "", "kg", ""]
    src = tmp_path / "x" / "products.csv"
    src.parent.mkdir()
    _write_csv(src, [milk, zrno])
    out = tmp_path / "flags.jsonl"
    r = _run("--csv", str(src), "--out", str(out))
    assert r.returncode == 0, r.stderr
    recs = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    by_ean = {rec["ean"]: rec for rec in recs}
    assert by_ean["111"]["unit_ne_leaf"] is False
    assert by_ean["111"]["status"] == "agrees"
    assert by_ean["222"]["unit_ne_leaf"] is False
    assert by_ean["222"]["status"] == "skipped_no_leaf"
    assert by_ean["222"]["leaf_id"] is None


def test_quantity_only_row_falls_back_to_quantity_unit(tmp_path):
    # unit column empty, quantity carries the unit: parsed from quantity.
    row = ["M3", "333", "KAVA BARCAFFE &GO 1KG", "", "", "", "1.00 kg"]
    src = tmp_path / "y" / "products.csv"
    src.parent.mkdir()
    _write_csv(src, [row])
    out = tmp_path / "flags.jsonl"
    r = _run("--csv", str(src), "--out", str(out))
    assert r.returncode == 0, r.stderr
    rec = json.loads(out.read_text(encoding="utf-8"))
    assert rec["parsed_unit"] == "kg"
    assert rec["unit_ne_leaf"] is True  # kg vs leaf l


@pytest.mark.parametrize(
    "db_name,ok",
    [
        ("cjena_scratchdb_12345_abc123", True),
        ("cjena_scratchdb_99_f", True),
        ("cjena", False),
        ("cjena_integration_proof", False),
        ("cjena_prod", False),
        ("mydb", False),
    ],
)
def test_db_name_gate_rejects_non_scratch_names(db_name, ok):
    from scripts.flag_unit_leaf import validate_scratch_db_name

    assert validate_scratch_db_name(db_name) == ok


def test_db_url_with_reserved_name_fails_before_connecting(tmp_path):
    src = tmp_path / "z" / "products.csv"
    src.parent.mkdir()
    _write_csv(src, [GO_ROW])
    r = _run(
        "--csv",
        str(src),
        "--db-url",
        "postgresql://tomi@localhost:5432/cjena",
    )
    assert r.returncode == 2
    assert "cjena_scratchdb_" in r.stderr


def test_db_write_is_insert_only_and_scratch_gated(tmp_path):
    provision = provision_scratch()  # skips visibly when no local postgres
    try:
        src = tmp_path / "w" / "products.csv"
        src.parent.mkdir()
        _write_csv(src, [GO_ROW])
        dsn = provision.dsn
        r = _run("--csv", str(src), "--db-url", dsn)
        assert r.returncode == 0, r.stderr
        # Re-running appends nothing new (INSERT ... ON CONFLICT DO NOTHING).
        r2 = _run("--csv", str(src), "--db-url", dsn)
        assert r2.returncode == 0, r2.stderr
        import asyncpg

        async def _count():
            conn = await asyncpg.connect(dsn)
            try:
                cur = await conn.fetchval("SELECT current_database()")
                n = await conn.fetchval("SELECT count(*) FROM unit_leaf_flags")
                units = await conn.fetch(
                    "SELECT raw_unit, name FROM unit_leaf_flags WHERE ean = $1",
                    "3838471026543",
                )
                return cur, n, units
            finally:
                await conn.close()

        cur_db, n, units = __import__("asyncio").run(_count())
        assert cur_db == provision.database
        assert n == 1  # the second run did not duplicate
        assert units[0]["raw_unit"] == "ko"  # source unit preserved
        assert units[0]["name"] == "KAVA BARCAFFE &GO 1KG"
    finally:
        deprovision(provision)


def test_parsed_unit_quantity_mass_volume_wins_over_unit_column():
    # Luna finding on PR #424: a placeholder unit column ("ko") must not win
    # over a quantity that states a mass/volume unit ("1.00 kg") — the real
    # signal is the quantity. Regression for the &go row.
    from scripts.flag_unit_leaf import _parsed_unit

    # &go row: unit "ko" (placeholder), quantity "1.00 kg" (the mass) -> kg.
    assert _parsed_unit({"unit": "ko", "quantity": "1.00 kg"}) == "kg"
    # A count quantity does NOT override the unit column.
    assert _parsed_unit({"unit": "ko", "quantity": "10 kom"}) == "kom"
    # Empty unit column falls back to a mass/volume quantity.
    assert _parsed_unit({"unit": "", "quantity": "0,5 l"}) == "l"
    # No quantity signal falls back to the unit column.
    assert _parsed_unit({"unit": "l", "quantity": ""}) == "l"
    # Neither gives a unit -> skipped, never guessed.
    assert _parsed_unit({"unit": "", "quantity": ""}) is None
