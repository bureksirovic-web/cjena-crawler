"""Unit tests for scripts/fill_kiosk_store_fields.py (cjena-hr#30).

The fix: the 736 Tisak/iNovine rows of ``enrichment/stores.csv`` were
committed with ``address``/``city``/``zipcode`` empty, so town mapping fell
back to nearest-centroid inference (0.90-0.97) instead of a name match
(0.98+). These tests prove the heal carries the city (and address/zipcode)
from an existing crawl into the registry, and lock the healed registry in so
a later change that empties a kiosk field fails here.

No network and no database: the crawl source is a fixture, and the only file
read from the repo is the committed ``enrichment/stores.csv`` (a regression
lock). The script is loaded with importlib because ``scripts/`` is not a
package (same pattern as tests/test_freshness_backfill.py).
"""

import csv
import importlib.util
import io
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fill_kiosk_store_fields.py"
_spec = importlib.util.spec_from_file_location("fill_kiosk_store_fields", _SCRIPT)
assert _spec is not None and _spec.loader is not None
fks = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fks)

REGISTRY = Path(__file__).resolve().parents[1] / "enrichment" / "stores.csv"

# A real Tisak and a real iNovine store, as the 2026-12-06 crawl publishes
# them (the values the heal must carry into the registry).
TISAK_STORE = {
    "store_id": "900020",
    "type": "kiosk",
    "address": "Trg Bana Jelačića 15",
    "city": "Zagreb",
    "zipcode": "10000",
}
INOVINE_STORE = {
    "store_id": "009",
    "type": "kiosk",
    "address": "Vukovarska 120 (autobusna stanica)",
    "city": "Rijeka",
    "zipcode": "51000",
}

REG_COLUMNS = [
    "id",
    "chain_code",
    "code",
    "type",
    "address",
    "city",
    "zipcode",
    "lat",
    "lon",
    "phone",
]


def _registry_row(chain: str, code: str, **filled: str) -> dict[str, str]:
    """An empty (or partially filled) registry row for ``chain``/``code``."""
    row = {c: "" for c in REG_COLUMNS}
    row["chain_code"] = chain
    row["code"] = code
    row.update(filled)
    return row


def _crawl(chain: str, store: dict[str, str]) -> dict[str, dict[str, dict[str, str]]]:
    return {chain: {store["store_id"]: store}}


def test_sample_kiosk_row_city_survives():
    """cjena-hr#30, the core claim: a sample kiosk row keeps its city.

    Before the fix these rows had no city, so town mapping could only infer a
    town from the nearest centroid. After the heal the city (and address and
    zipcode) from the crawl are present, which is what a name match needs.
    """
    rows = [
        _registry_row("tisak", "900020", lat="45.8130569", lon="15.9766369"),
        _registry_row("inovine", "009", lat="45.3420136", lon="14.4143071"),
    ]
    crawl = {
        "tisak": {"900020": TISAK_STORE},
        "inovine": {"009": INOVINE_STORE},
    }

    filled, unfilled = fks.fill_rows(rows, crawl)

    assert filled == 2
    assert unfilled == []
    tisak, inovine = rows
    assert tisak["city"] == "Zagreb"
    assert tisak["address"] == "Trg Bana Jelačića 15"
    assert tisak["zipcode"] == "10000"
    assert inovine["city"] == "Rijeka"
    assert inovine["address"] == "Vukovarska 120 (autobusna stanica)"
    assert inovine["zipcode"] == "51000"
    # Coordinates and identity are never touched by the heal.
    assert tisak["lat"] == "45.8130569"
    assert tisak["lon"] == "15.9766369"
    assert tisak["code"] == "900020"


def test_non_kiosk_rows_are_never_touched():
    rows = [_registry_row("konzum", "3222", city="Daruvar", address="X 1")]
    crawl = {"konzum": {"3222": {"store_id": "3222", "city": "Other"}}}
    filled, unfilled = fks.fill_rows(rows, crawl)
    assert (filled, unfilled) == (0, [])
    assert rows[0]["city"] == "Daruvar"  # untouched even though crawl differs


def test_row_that_already_has_a_city_is_not_overwritten():
    """The registry is curated: a city present before the heal is kept."""
    rows = [_registry_row("tisak", "900020", city="Split", address="Riva 1")]
    crawl = {"tisak": {"900020": TISAK_STORE}}
    filled, unfilled = fks.fill_rows(rows, crawl)
    assert (filled, unfilled) == (0, [])
    assert rows[0]["city"] == "Split"
    assert rows[0]["address"] == "Riva 1"  # not replaced by the crawl's address


def test_code_absent_from_the_crawl_is_reported_and_left_empty():
    rows = [_registry_row("inovine", "999")]
    crawl = {"inovine": {"009": INOVINE_STORE}}
    filled, unfilled = fks.fill_rows(rows, crawl)
    assert filled == 0
    assert unfilled == ["999"]
    assert rows[0]["city"] == ""  # left as-is, no invented value


def test_fill_is_idempotent():
    """A second run changes nothing (the --check guard relies on this)."""
    rows = [_registry_row("tisak", "900020")]
    crawl = {"tisak": {"900020": TISAK_STORE}}
    first, _ = fks.fill_rows(rows, crawl)
    second, _ = fks.fill_rows(rows, crawl)
    assert first == 1
    assert second == 0


def test_load_crawl_stores_reads_store_id_keyed_rows(tmp_path):
    crawl_dir = tmp_path / "crawl"
    (crawl_dir / "tisak").mkdir(parents=True)
    (crawl_dir / "tisak" / "stores.csv").write_text(
        "store_id,type,address,city,zipcode\n900020,kiosk,Trg,Zagreb,10000\n",
        encoding="utf-8",
    )
    stores = fks.load_crawl_stores(crawl_dir, "tisak")
    assert stores["900020"]["city"] == "Zagreb"


def test_load_crawl_stores_missing_chain_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        fks.load_crawl_stores(tmp_path, "inovine")


def test_main_writes_the_registry_and_is_idempotent(tmp_path):
    registry = tmp_path / "stores.csv"
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=REG_COLUMNS, lineterminator="\n")
    w.writeheader()
    w.writerow(_registry_row("tisak", "900020"))
    registry.write_text(buf.getvalue(), encoding="utf-8")

    crawl_dir = tmp_path / "crawl"
    (crawl_dir / "tisak").mkdir(parents=True)
    (crawl_dir / "tisak" / "stores.csv").write_text(
        "store_id,type,address,city,zipcode\n900020,kiosk,Trg,Zagreb,10000\n",
        encoding="utf-8",
    )
    (crawl_dir / "inovine").mkdir(parents=True)
    (crawl_dir / "inovine" / "stores.csv").write_text(
        "store_id,type,address,city,zipcode\n", encoding="utf-8"
    )

    # First run heals; --check then reports no change.
    assert fks.main(["--crawl-dir", str(crawl_dir), "--registry", str(registry)]) == 0
    assert (
        fks.main(
            ["--crawl-dir", str(crawl_dir), "--registry", str(registry), "--check"]
        )
        == 0
    )
    healed = list(csv.DictReader(registry.open(encoding="utf-8")))
    assert healed[0]["city"] == "Zagreb"


def test_main_check_fails_when_a_run_would_change(tmp_path):
    registry = tmp_path / "stores.csv"
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=REG_COLUMNS, lineterminator="\n")
    w.writeheader()
    w.writerow(_registry_row("tisak", "900020"))
    registry.write_text(buf.getvalue(), encoding="utf-8")

    crawl_dir = tmp_path / "crawl"
    (crawl_dir / "tisak").mkdir(parents=True)
    (crawl_dir / "tisak" / "stores.csv").write_text(
        "store_id,type,address,city,zipcode\n900020,kiosk,Trg,Zagreb,10000\n",
        encoding="utf-8",
    )
    (crawl_dir / "inovine").mkdir(parents=True)
    (crawl_dir / "inovine" / "stores.csv").write_text(
        "store_id,type,address,city,zipcode\n", encoding="utf-8"
    )

    assert (
        fks.main(
            ["--crawl-dir", str(crawl_dir), "--registry", str(registry), "--check"]
        )
        == 1
    )
    # --check wrote nothing.
    assert list(csv.DictReader(registry.open(encoding="utf-8")))[0]["city"] == ""


def test_committed_registry_has_no_empty_kiosk_fields():
    """Regression lock on the committed enrichment/stores.csv (cjena-hr#30).

    Every Tisak/iNovine row must carry city, address and zipcode; a change
    that empties one of them fails here.
    """
    rows = list(csv.DictReader(REGISTRY.open(encoding="utf-8")))
    kiosk = [r for r in rows if r["chain_code"] in fks.KIOSK_CHAINS]
    assert len(kiosk) == 736  # 555 Tisak + 181 iNovine, as the issue reports
    empty = [
        (r["chain_code"], r["code"], field)
        for r in kiosk
        for field in ("city", "address", "zipcode")
        if not r[field].strip()
    ]
    assert empty == []
    # The two sample stores named in the issue carry their real values.
    by_code = {(r["chain_code"], r["code"]): r for r in kiosk}
    assert by_code[("tisak", "900020")]["city"] == "Zagreb"
    assert by_code[("tisak", "900020")]["zipcode"] == "10000"
    assert by_code[("inovine", "009")]["city"] == "Rijeka"
    assert by_code[("inovine", "009")]["zipcode"] == "51000"
