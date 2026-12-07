"""Issue #93: the crawler passes store coordinates through when the store
source publishes them, and keeps None when it does not — never invents one.

Two fixture maps pin both directions:

* ``enrichment_with_coords.csv`` carries lat/lon columns with values, plus a
  row whose coordinate cells are empty.
* ``enrichment_without_coords.csv`` has no lat/lon columns at all — the shape
  of the 2026-12-06 crawl archive and of every chain price file surveyed for
  #93 (studenac XML, konzum index titles, tommy/lidl/ntl filenames, boso
  dropdown: none carries coordinates).

The output side is pinned too: stores.csv gains lat/lon columns at the end
(public-format rule), carrying the values or empty cells — never a guess.
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from crawler.store import utils
from crawler.store.base import BaseCrawler
from crawler.store.models import Store
from crawler.store.output import STORE_COLUMNS, ChainWriter, store_row

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


class _MapCrawler(BaseCrawler):
    """Minimal crawler exercising get_mapped_store; makes no requests."""

    CHAIN = "testchain"
    BASE_URL = "https://example.invalid"
    PRICE_MAP: dict = {}
    FIELD_MAP: dict = {}
    REQUIRED_COLUMNS: list = []


@pytest.fixture
def use_store_map(monkeypatch):
    """Point load_store_map at a fixture file; clear the lru_cache around it.

    The cache is keyed on the chain argument only, so a stale entry from a
    previous test (or the real enrichment file) would mask the fixture.
    """

    def _use(path: Path):
        monkeypatch.setattr(utils, "_STORES_CSV", path)
        utils.load_store_map.cache_clear()

    yield _use
    utils.load_store_map.cache_clear()


# --- get_mapped_store: coordinates present -------------------------------


def test_mapped_store_passes_through_published_coordinates(use_store_map):
    use_store_map(FIXTURES / "enrichment_with_coords.csv")
    store = _MapCrawler().get_mapped_store("0001", "Testchain 0001")
    assert store.lat == pytest.approx(45.815399)
    assert store.lon == pytest.approx(15.966595)


def test_mapped_store_second_row_keeps_its_own_coordinates(use_store_map):
    use_store_map(FIXTURES / "enrichment_with_coords.csv")
    store = _MapCrawler().get_mapped_store("0002", "Testchain 0002")
    assert store.lat == pytest.approx(43.508133)
    assert store.lon == pytest.approx(16.440194)


# --- get_mapped_store: coordinates absent, None preserved ----------------


def test_mapped_store_without_coord_columns_keeps_none(use_store_map):
    # The map has no lat/lon columns at all: the store must come out with
    # None, never a zero, centroid or interpolated value.
    use_store_map(FIXTURES / "enrichment_without_coords.csv")
    store = _MapCrawler().get_mapped_store("0001", "Testchain 0001")
    assert store.lat is None
    assert store.lon is None


def test_mapped_store_empty_coord_cells_keep_none(use_store_map):
    # Row 0003 of the with-coords fixture has the columns but empty cells.
    use_store_map(FIXTURES / "enrichment_with_coords.csv")
    store = _MapCrawler().get_mapped_store("0003", "Testchain 0003")
    assert store.lat is None
    assert store.lon is None


def test_mapped_store_unknown_store_keeps_none(use_store_map):
    use_store_map(FIXTURES / "enrichment_with_coords.csv")
    store = _MapCrawler().get_mapped_store("9999", "Testchain 9999")
    assert store.lat is None
    assert store.lon is None
    # The store is still kept, so its prices are not lost.
    assert store.store_id == "9999"


# --- parse_coord: the parser itself --------------------------------------


def test_parse_coord_accepts_dot_and_comma_decimals():
    crawler = _MapCrawler()
    assert crawler.parse_coord("45.815399", 90.0) == pytest.approx(45.815399)
    assert crawler.parse_coord("45,815399", 90.0) == pytest.approx(45.815399)
    assert crawler.parse_coord(" -15.966595 ", 180.0) == pytest.approx(-15.966595)


def test_parse_coord_rejects_absent_empty_and_garbage():
    crawler = _MapCrawler()
    assert crawler.parse_coord(None, 90.0) is None
    assert crawler.parse_coord("", 90.0) is None
    assert crawler.parse_coord("   ", 90.0) is None
    assert crawler.parse_coord("N/A", 90.0) is None
    assert crawler.parse_coord("45.8.1", 90.0) is None


def test_parse_coord_rejects_out_of_range():
    crawler = _MapCrawler()
    # 999 is not a latitude; 200 is not a longitude.
    assert crawler.parse_coord("999.0", 90.0) is None
    assert crawler.parse_coord("200.0", 180.0) is None
    # The boundary values themselves are valid.
    assert crawler.parse_coord("90.0", 90.0) == pytest.approx(90.0)
    assert crawler.parse_coord("-180.0", 180.0) == pytest.approx(-180.0)


# --- the Store model ------------------------------------------------------


def test_store_model_defaults_to_no_coordinates():
    store = Store(
        chain="testchain",
        store_id="0001",
        name="Testchain 0001",
        store_type="supermarket",
        city="Zagreb",
        street_address="Testna 1",
    )
    assert store.lat is None
    assert store.lon is None


# --- the archive output ---------------------------------------------------


def _store(store_id="0001", lat=None, lon=None) -> Store:
    return Store(
        chain="testchain",
        store_id=store_id,
        name=f"Testchain {store_id}",
        store_type="supermarket",
        city="Zagreb",
        street_address="Testna 1",
        zipcode="10000",
        lat=lat,
        lon=lon,
    )


def test_store_columns_append_lat_lon_at_the_end():
    # stores.csv is a public format: the five original columns keep their
    # order, lat/lon are appended (same rule as PRICE_COLUMNS).
    assert STORE_COLUMNS[:5] == ["store_id", "type", "address", "city", "zipcode"]
    assert STORE_COLUMNS[5:] == ["lat", "lon"]


def test_store_row_carries_coordinates_when_published():
    row = store_row(_store(lat=45.815399, lon=15.966595))
    assert row["lat"] == 45.815399
    assert row["lon"] == 15.966595


def test_store_row_keeps_none_when_not_published():
    row = store_row(_store())
    assert row["lat"] is None
    assert row["lon"] is None


def test_chain_writer_writes_coordinates_and_empty_cells(tmp_path):
    writer = ChainWriter(tmp_path / "testchain")
    writer.add(_store("0001", lat=45.815399, lon=15.966595))
    writer.add(_store("0002"))  # no coordinates published
    writer.add(_store("0003"))
    writer.finish()

    with open(tmp_path / "testchain" / "stores.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    assert list(rows[0].keys()) == STORE_COLUMNS
    assert rows[0]["lat"] == "45.815399"
    assert rows[0]["lon"] == "15.966595"
    # No coordinate published -> empty cell, never a fabricated value.
    assert rows[1]["lat"] == ""
    assert rows[1]["lon"] == ""
    assert rows[2]["lat"] == ""
    assert rows[2]["lon"] == ""
