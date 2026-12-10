"""RC7-T2 (cjena-crawler#296): enrichment product names loader.

Red-pin discipline: these tests are written BEFORE ``service/enrichment_names.py``
exists; they fail on import and go green with the loader. They pin the three
behaviours the ticket mandates:

* LAZY — the CSV is read on the first call that needs it, never at import time;
* CACHED — one read per process per file; later calls return the same object
  and do not re-read even if the file changed on disk afterwards;
* MISSING-FILE SAFE — an absent (or unreadable) file yields an empty table,
  never an exception, so callers degrade to current behaviour.

Fixture: an inline CSV via ``tmp_path`` (ticket #296; 5 data rows + header).
No database, no network, no crawl.
"""

import importlib
from pathlib import Path

import pytest

import service.enrichment_names as enrichment_names

REPO = Path(__file__).resolve().parents[1]

#: Inline fixture: 5 data rows + header (the ticket's "5-row CSV"). Row 2
#: carries a zero-padded variant of row 1's barcode (same ``global_ean_key``,
#: LAST row wins); row 3 is a GS1 restricted-circulation code, row 4 an
#: all-zero slot, row 5 a synthetic ``chain:id`` code — the last three carry
#: no global key and must be skipped.
FIXTURE_CSV = """barcode,brand,name,unit,quantity
3850002950337,Bravo,Nektar Jabuka,L,2.00
03850002950337,Bravo,Nektar Jabuka Zero-padded,L,2.00
2100000000007,Local Store,In-store Only,L,1.00
0000000000000,Degenerate,All-zero Slot,L,1.00
chain:123,Synthetic,Chain Internal,L,1.00
"""

#: Only the globally-keyed row survives; the zero-padded duplicate wins
#: (last row wins), the restricted / all-zero / synthetic rows are skipped.
EXPECTED_TABLE = {
    "3850002950337": ("Bravo", "Nektar Jabuka Zero-padded"),
}


@pytest.fixture(autouse=True)
def _fresh_cache():
    """Isolate every test from the process-level cache."""
    enrichment_names.reset_enrichment_names_cache()
    yield
    enrichment_names.reset_enrichment_names_cache()


@pytest.fixture
def fixture_csv(tmp_path: Path) -> Path:
    path = tmp_path / "products.csv"
    path.write_text(FIXTURE_CSV, encoding="utf-8")
    return path


def test_missing_file_degrades_to_empty_table(tmp_path: Path) -> None:
    """Absent file -> empty table, never an error (ticket: missing-file safe)."""
    absent = tmp_path / "no-such-products.csv"
    assert enrichment_names.enrichment_names_table(path=absent) == {}
    # Lookups against the empty table degrade to None, not exceptions.
    assert enrichment_names.lookup_enrichment_name("3850002950337", path=absent) is None


def test_fixture_table_keyed_by_global_ean_key(fixture_csv: Path) -> None:
    """Rows are keyed by global_ean_key; unglobal codes are skipped."""
    table = enrichment_names.enrichment_names_table(path=fixture_csv)
    assert table == EXPECTED_TABLE
    assert len(table) == 1  # restricted, all-zero and synthetic rows skipped


def test_cache_hit_returns_same_object_without_rereading(fixture_csv: Path) -> None:
    """Cached: one read per process; the file is not re-read afterwards."""
    first = enrichment_names.enrichment_names_table(path=fixture_csv)
    assert first == EXPECTED_TABLE
    # Remove the file after the first load: if the loader re-read, this
    # would now yield an empty table.
    fixture_csv.unlink()
    second = enrichment_names.enrichment_names_table(path=fixture_csv)
    assert second is first  # same cached object, no re-read
    assert second == EXPECTED_TABLE


def test_load_happens_on_first_call_not_at_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lazy: a fresh import reads nothing; the file appearing AFTER import
    is still seen by the first call. An eager loader would cache an empty
    table at import time and never see the file."""
    module = importlib.reload(enrichment_names)  # fresh module execution
    csv_path = tmp_path / "late-products.csv"
    monkeypatch.setattr(module, "DEFAULT_ENRICHMENT_CSV", csv_path)
    # The file is created only AFTER the (re)import above.
    csv_path.write_text(FIXTURE_CSV, encoding="utf-8")
    table = module.enrichment_names_table()
    assert table == EXPECTED_TABLE


def test_lookup_normalizes_ean_forms(fixture_csv: Path) -> None:
    """Lookups go through global_ean_key: zero-padded forms resolve."""
    enrichment_names.enrichment_names_table(path=fixture_csv)  # warm the cache
    assert enrichment_names.lookup_enrichment_name(
        "3850002950337", path=fixture_csv
    ) == ("Bravo", "Nektar Jabuka Zero-padded")
    assert enrichment_names.lookup_enrichment_name(
        "03850002950337", path=fixture_csv
    ) == ("Bravo", "Nektar Jabuka Zero-padded")
    # Unglobalisable codes never resolve.
    assert (
        enrichment_names.lookup_enrichment_name("0000000000000", path=fixture_csv)
        is None
    )
    assert enrichment_names.lookup_enrichment_name(None, path=fixture_csv) is None


def test_missing_required_column_degrades_to_empty_table(tmp_path: Path) -> None:
    """Luna FIX on #347: a CSV missing one of the required headers
    (``barcode``, ``brand``, ``name``) is malformed — treat it as empty
    (with a warning log), not as rows of half-empty values."""
    malformed = tmp_path / "no-name-column.csv"
    malformed.write_text("barcode,brand,unit,quantity\n3850002950337,Bravo,L,2.00\n")
    assert enrichment_names.enrichment_names_table(path=malformed) == {}
    assert (
        enrichment_names.lookup_enrichment_name("3850002950337", path=malformed) is None
    )


def test_default_path_points_at_repo_enrichment_csv() -> None:
    """The default path is the repo's enrichment/products.csv.

    The path constant is asserted unconditionally; the presence check only
    runs when the file ships with the checkout (Luna FIX on #347: the test
    must not depend on the external file being present).
    """
    assert (
        enrichment_names.DEFAULT_ENRICHMENT_CSV == REPO / "enrichment" / "products.csv"
    )
    if not enrichment_names.DEFAULT_ENRICHMENT_CSV.is_file():
        pytest.skip("enrichment/products.csv not present in this checkout")
