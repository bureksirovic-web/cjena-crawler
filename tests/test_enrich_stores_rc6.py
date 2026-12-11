"""RC6-T9 tests for scripts/enrich_stores_from_crawl.py (cjena-crawler#292).

Fixture crawl directory -> expected enrichment rows. Only rows with a KNOWN
(non-empty) address are added; code-only stores (babycenter, bauhaus in the
2026-12-10 crawl) are left for a later geocoding pass, never guessed. The
script is idempotent: a (chain_code, code) pair already present in the
enrichment file is skipped, so re-running adds nothing. No network, no crawl.
"""

import csv
import runpy
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "enrich_stores_from_crawl.py"
HEADER = [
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

LINKS_CSV = (
    "store_id,type,address,city,zipcode,lat,lon\n"
    "1,prodavaonica,Glamocka 1,Zagreb,,,\n"
    "X1,prodavaonica,Some Street 2,,,,\n"
    'WS,webshop,"Sv. Nedelja, Ljubljanska 2",Sveta Nedelja,,,\n'
    "99,prodavaonica,,,,,\n"
)
CAKOVEC_CSV = (
    "store_id,type,address,city,zipcode,lat,lon\n"
    "cakovec-i,pharmacy,Valenta Morandinija 1,Čakovec,40000,,\n"
)
BABYCENTER_CSV = (
    "store_id,type,address,city,zipcode,lat,lon\nBU01,store,,,,,\nBU02,store,,,,,\n"
)
BAUHAUS_CSV = "store_id,type,address,city,zipcode,lat,lon\n951,store,,,,,\n"

# Seed file: one unrelated row and one existing links row (store "1" must be
# skipped as already known; ids start from max(existing)+1).
ENRICH_SEED = (
    "id,chain_code,code,type,address,city,zipcode,lat,lon,phone\n"
    "10635,konzum,3222,supermarket,Trg Kralja Tomislava 17,Daruvar,43500,45.59,17.22,\n"
    "10636,links,1,prodavaonica,Glamocka 1,Zagreb,,,\n"
)


@pytest.fixture
def crawl_dir(tmp_path):
    for chain, content in (
        ("links", LINKS_CSV),
        ("cakovec", CAKOVEC_CSV),
        ("babycenter", BABYCENTER_CSV),
        ("bauhaus", BAUHAUS_CSV),
    ):
        d = tmp_path / chain
        d.mkdir()
        (d / "stores.csv").write_text(content, encoding="utf-8")
    return tmp_path


@pytest.fixture
def enrichment(tmp_path):
    path = tmp_path / "stores.csv"
    path.write_text(ENRICH_SEED, encoding="utf-8")
    return path


def run_script(crawl_dir, enrichment, *extra):
    argv = [
        str(SCRIPT),
        "--crawl-dir",
        str(crawl_dir),
        "--enrichment",
        str(enrichment),
        *extra,
    ]
    saved = sys.argv
    sys.argv = argv
    try:
        runpy.run_path(str(SCRIPT), run_name="__main__")
        code = 0
    except SystemExit as exc:
        code = exc.code or 0
    finally:
        sys.argv = saved
    assert code == 0
    with enrichment.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    for row in rows:
        assert list(row.keys()) == HEADER
    return rows


def test_adds_only_known_address_rows(crawl_dir, enrichment):
    rows = run_script(crawl_dir, enrichment)
    added = {(r["chain_code"], r["code"]): r for r in rows[2:]}
    # Known addresses added; the existing links store "1" is not duplicated.
    assert set(added) == {("links", "X1"), ("links", "WS"), ("cakovec", "cakovec-i")}
    assert sum(1 for r in rows if r["chain_code"] == "links" and r["code"] == "1") == 1
    x1 = added[("links", "X1")]
    assert x1["address"] == "Some Street 2"
    assert x1["city"] == ""  # unknown city stays empty, never guessed
    assert x1["lat"] == "" and x1["lon"] == "" and x1["phone"] == ""
    cak = added[("cakovec", "cakovec-i")]
    assert (cak["address"], cak["city"], cak["zipcode"]) == (
        "Valenta Morandinija 1",
        "Čakovec",  # UTF-8 diacritics survive the round trip
        "40000",
    )
    assert cak["type"] == "pharmacy"


def test_ids_continue_from_max(crawl_dir, enrichment):
    rows = run_script(crawl_dir, enrichment)
    ids = [int(r["id"]) for r in rows[2:]]
    assert ids == [10637, 10638, 10639]  # seed max id is 10636; 3 rows added


def test_code_only_stores_not_added(crawl_dir, enrichment):
    rows = run_script(crawl_dir, enrichment)
    pairs = {(r["chain_code"], r["code"]) for r in rows}
    for code_only in (
        ("babycenter", "BU01"),
        ("babycenter", "BU02"),
        ("bauhaus", "951"),
        ("links", "99"),
    ):
        assert code_only not in pairs


def test_comma_address_roundtrips(crawl_dir, enrichment):
    rows = run_script(crawl_dir, enrichment)
    ws = next(r for r in rows if r["code"] == "WS")
    assert ws["address"] == "Sv. Nedelja, Ljubljanska 2"
    assert ws["city"] == "Sveta Nedelja"


def test_idempotent_second_run_adds_nothing(crawl_dir, enrichment):
    run_script(crawl_dir, enrichment)
    before = enrichment.read_bytes()
    run_script(crawl_dir, enrichment)
    assert enrichment.read_bytes() == before


def test_dry_run_writes_nothing(crawl_dir, enrichment):
    before = enrichment.read_bytes()
    run_script(crawl_dir, enrichment, "--dry-run")
    assert enrichment.read_bytes() == before


def test_missing_chain_dir_is_skipped(crawl_dir, enrichment):
    (crawl_dir / "bauhaus" / "stores.csv").unlink()
    rows = run_script(crawl_dir, enrichment)
    assert {r["chain_code"] for r in rows[2:]} == {"links", "cakovec"}
