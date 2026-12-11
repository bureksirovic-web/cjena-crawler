"""Hermetic tests for the #313 generator and evidence-script inputs.

Covers the Luna FIX findings on PR #371 round 2:

  * finding 2 — ``scripts/osm_municipality_assign.py`` ``load_store_coords``
    validates coordinates per row: blank cells become ``no_coordinate`` rows,
    malformed non-empty cells are recorded (``invalid_coordinate``) instead of
    crashing the run, and valid rows proceed.
  * finding 3 — ``evidence/rc1-osm-313/compute_metric.py`` takes the artifact
    path as an explicit ``--artifact`` argument (the generated artifact is not
    committed) and fails loudly naming the generator when it is absent.

Also covers the Luna FIX on PR #371 round 3: ``scripts/osm_municipality_assign.py``
generates adjacency for ALL municipality polygons, including those without any
assigned store, so a town in a store-less municipality resolves neighbouring
municipality stores (test_adjacency_covers_storeless_municipalities).

No database, no network, no sudo: everything is built in ``tmp_path``.
"""

from __future__ import annotations

import csv
import importlib.util
import json
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]


def _load_script(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, _REPO / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Finding 2: load_store_coords validates coordinates per row.
# ---------------------------------------------------------------------------

assign = _load_script("_osm_assign", "scripts/osm_municipality_assign.py")


def _write_stores_csv(tmp_path: Path, rows: list[dict[str, str]]) -> Path:
    p = tmp_path / "stores.csv"
    with p.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["store", "lat", "lon"])
        w.writeheader()
        w.writerows(rows)
    return p


def test_load_store_coords_valid_rows_proceed(tmp_path):
    p = _write_stores_csv(
        tmp_path,
        [
            {"store": "s1", "lat": "45.8", "lon": "15.9"},
            {"store": "s2", "lat": "45.1", "lon": "18.0"},
        ],
    )
    stores, invalid = assign.load_store_coords(p)
    assert invalid == []
    assert [(s["key"], s["lat"], s["lon"]) for s in stores] == [
        ("s1", 45.8, 15.9),
        ("s2", 45.1, 18.0),
    ]


def test_load_store_coords_blank_coordinate_is_no_coordinate(tmp_path):
    # Blank lat/lon is a VALID "no coordinate" row, not a crash.
    p = _write_stores_csv(
        tmp_path,
        [{"store": "s1", "lat": "", "lon": ""}],
    )
    stores, invalid = assign.load_store_coords(p)
    assert invalid == []
    assert len(stores) == 1
    assert stores[0]["lat"] is None and stores[0]["lon"] is None


def test_load_store_coords_malformed_coordinate_is_recorded_not_fatal(tmp_path):
    # Luna FIX (finding 2): a malformed non-empty coordinate must not crash
    # the run; the row is recorded with a reason and valid rows still load.
    p = _write_stores_csv(
        tmp_path,
        [
            {"store": "good", "lat": "45.8", "lon": "15.9"},
            {"store": "bad-lat", "lat": "not-a-number", "lon": "15.9"},
            {"store": "bad-lon", "lat": "45.8", "lon": "abc"},
            {"store": "bad-both", "lat": "", "lon": "45.8, 16.0"},
        ],
    )
    stores, invalid = assign.load_store_coords(p)
    assert [s["key"] for s in stores] == ["good"]
    assert [k for k, _ in invalid] == ["bad-lat", "bad-lon", "bad-both"]
    assert all("invalid coordinate" in detail for _, detail in invalid)


def test_main_records_invalid_coordinate_reason(tmp_path, monkeypatch, capsys):
    """End-to-end: the run completes and the artifact records
    ``invalid_coordinate`` for the malformed row (finding 2)."""
    osm = {
        "admins": [
            {
                "level": "7",
                "name": "M",
                "wkt": "POLYGON ((0 0, 10 0, 10 10, 0 10, 0 0))",
            }
        ]
    }
    osm_path = tmp_path / "extract.json"
    osm_path.write_text(json.dumps(osm))
    stores_csv = _write_stores_csv(
        tmp_path,
        [
            {"store": "ok", "lat": "5.0", "lon": "5.0"},
            {"store": "bad", "lat": "oops", "lon": "5.0"},
        ],
    )
    out = tmp_path / "artifact.json"
    argv = [
        "osm_municipality_assign.py",
        "--osm",
        str(osm_path),
        "--stores",
        str(stores_csv),
        "--out",
        str(out),
    ]
    monkeypatch.setattr("sys.argv", argv)
    rc = assign.main()
    assert rc == 0
    art = json.loads(out.read_text())
    assert art["counts"]["invalid_coordinate"] == 1
    assert art["assignment"]["bad"]["reason"] == "invalid_coordinate"
    assert art["assignment"]["ok"]["municipality"] == "M"


def test_adjacency_covers_storeless_municipalities(tmp_path, monkeypatch):
    """Luna FIX (PR #371, round 3): adjacency is generated for ALL municipality
    polygons, including those without any assigned store. A town sitting in a
    store-less municipality used to get no adjacency entries, so the live
    lookup could not reach stores in neighbouring municipalities.

    Geometry: A and B each hold one store; C is polygon-adjacent to B (shared
    edge) and to A (shared corner) and has NO store. Pre-fix the adjacency
    list covers only the municipalities stores fall into ({A, B}), so C is
    absent from it and ``adjacent_store_keys("C")`` is empty. Post-fix C has
    adjacency entries and the town in C resolves the neighbouring stores.
    """
    osm = {
        "admins": [
            {"level": "7", "name": "A", "wkt": "POLYGON ((0 0, 1 0, 1 1, 0 1, 0 0))"},
            {"level": "7", "name": "B", "wkt": "POLYGON ((1 0, 2 0, 2 1, 1 1, 1 0))"},
            # C: polygon-adjacent to B (shared edge y=1) and to A (shared
            # corner (1,1)); NO store is assigned to it.
            {"level": "7", "name": "C", "wkt": "POLYGON ((1 1, 2 1, 2 2, 1 2, 1 1))"},
        ]
    }
    osm_path = tmp_path / "extract.json"
    osm_path.write_text(json.dumps(osm))
    stores_csv = _write_stores_csv(
        tmp_path,
        [
            # Polygons are in (lon, lat) space: sA inside A, sB inside B.
            {"store": "sA", "lat": "0.5", "lon": "0.5"},
            {"store": "sB", "lat": "0.5", "lon": "1.5"},
        ],
    )
    out = tmp_path / "artifact.json"
    monkeypatch.setattr(
        "sys.argv",
        [
            "osm_municipality_assign.py",
            "--osm",
            str(osm_path),
            "--stores",
            str(stores_csv),
            "--out",
            str(out),
        ],
    )
    rc = assign.main()
    assert rc == 0
    art = json.loads(out.read_text())
    # The store-less municipality C HAS adjacency entries ...
    pairs = {frozenset(p) for p in art["adjacency"]}
    assert frozenset({"B", "C"}) in pairs, (
        "the store-less municipality must appear in the adjacency list"
    )
    # ... so a town in C resolves the stores in the neighbouring
    # municipalities (the reader excludes C's own municipality, which has
    # none anyway). The repo root is already on sys.path (the script loader
    # inserts it); the reader is standalone and takes the artifact explicitly.
    from service import osm_municipality

    assert osm_municipality.adjacent_store_keys("C", art) == {"sA", "sB"}


# ---------------------------------------------------------------------------
# Finding 3: compute_metric.py consumes the artifact via an explicit argument.
# ---------------------------------------------------------------------------

metric = _load_script("_compute_metric", "evidence/rc1-osm-313/compute_metric.py")


def _write_sweep_run(tmp_path: Path) -> Path:
    run = tmp_path / "run"
    run.mkdir()
    with (run / "pairs.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["town", "nearest_store", "cls"])
        w.writeheader()
        w.writerow({"town": "T", "nearest_store": "s1", "cls": "empty_sold_nearby"})
    return run


def test_compute_metric_requires_artifact_argument(tmp_path, monkeypatch):
    """--artifact is required: without it argparse fails (exit 2), and with a
    missing artifact path the script fails loudly naming the generator."""
    towns = tmp_path / "towns.csv"
    towns.write_text("slug,lat,lon\nT,45.8,15.9\n")
    monkeypatch.setattr(metric, "TOWNS", towns)
    monkeypatch.setattr(metric, "RUN", _write_sweep_run(tmp_path))
    artifact = tmp_path / "artifact.json"
    artifact.write_text(json.dumps({"assignment": {"s1": {"municipality": "M"}}}))
    argv = [
        "compute_metric.py",
        "--osm",
        str(tmp_path / "extract.json"),
        "--artifact",
        str(artifact),
        "--out",
        str(tmp_path / "metric.json"),
    ]
    (tmp_path / "extract.json").write_text(
        json.dumps(
            {
                "admins": [
                    {
                        "level": "7",
                        "name": "M",
                        "wkt": "POLYGON ((0 0, 30 0, 30 30, 0 30, 0 0))",
                    }
                ]
            }
        )
    )
    monkeypatch.setattr("sys.argv", argv)
    rc = metric.main()
    assert rc == 0
    out = json.loads((tmp_path / "metric.json").read_text())
    assert out["source"]["store_municipality_artifact"] == str(artifact)


def test_compute_metric_missing_artifact_fails_loudly(tmp_path, monkeypatch):
    towns = tmp_path / "towns.csv"
    towns.write_text("slug,lat,lon\nT,45.8,15.9\n")
    monkeypatch.setattr(metric, "TOWNS", towns)
    monkeypatch.setattr(metric, "RUN", _write_sweep_run(tmp_path))
    (tmp_path / "extract.json").write_text(json.dumps({"admins": []}))
    absent = tmp_path / "nope.json"
    argv = [
        "compute_metric.py",
        "--osm",
        str(tmp_path / "extract.json"),
        "--artifact",
        str(absent),
        "--out",
        str(tmp_path / "metric.json"),
    ]
    monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(FileNotFoundError) as excinfo:
        metric.main()
    msg = str(excinfo.value)
    assert "osm_municipality_assign.py" in msg
    assert "--osm" in msg and "--stores" in msg and "--out" in msg
