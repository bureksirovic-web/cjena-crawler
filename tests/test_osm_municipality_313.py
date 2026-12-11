"""Tests for the service-side OSM municipality artifact reader (#313 part 1).

Hermetic: these build a tiny in-memory artifact fixture and point the reader at
it, so they do not depend on the real ``data/osm_municipality.json`` or the OSM
extract. They pin the read-path contract the nearby lookup will use:
store -> municipality, municipality -> adjacent municipalities, and the
municipality -> store-groups index.
"""

from __future__ import annotations

import json

import pytest

from service import osm_municipality

FIXTURE = {
    "counts": {
        "stores_total": 3,
        "assigned": 2,
        "no_coordinate": 1,
        "no_polygon_match": 0,
    },
    "assignment": {
        "s1": {"municipality": "A", "reason": None},
        "s2": {"municipality": "B", "reason": None},
        "s3": {"municipality": None, "reason": "no_coordinate"},
    },
    "adjacency": [["A", "B"], ["A", "C"]],
}


@pytest.fixture
def artifact(tmp_path):
    p = tmp_path / "osm_municipality.json"
    p.write_text(json.dumps(FIXTURE))
    osm_municipality.load_artifact.cache_clear()
    return p


def test_load_artifact_reads_json(artifact):
    art = osm_municipality.load_artifact(artifact)
    assert art["counts"]["stores_total"] == 3


def test_store_municipality_assigned(artifact):
    art = osm_municipality.load_artifact(artifact)
    assert osm_municipality.store_municipality("s1", art) == "A"
    assert osm_municipality.store_municipality("s2", art) == "B"


def test_store_municipality_unassigned_is_none(artifact):
    art = osm_municipality.load_artifact(artifact)
    assert osm_municipality.store_municipality("s3", art) is None
    assert osm_municipality.store_municipality("missing", art) is None


def test_adjacent_municipalities_symmetric(artifact):
    art = osm_municipality.load_artifact(artifact)
    # A is adjacent to B and C.
    assert osm_municipality.adjacent_municipalities("A", art) == {"B", "C"}
    # B is adjacent to A (symmetric closure).
    assert osm_municipality.adjacent_municipalities("B", art) == {"A"}
    # C is adjacent to A.
    assert osm_municipality.adjacent_municipalities("C", art) == {"A"}
    # Unknown municipality -> empty set (caller falls back to ring behaviour).
    assert osm_municipality.adjacent_municipalities("Zzz", art) == set()


def test_stores_in_municipality(artifact):
    art = osm_municipality.load_artifact(artifact)
    assert osm_municipality.stores_in_municipality("A", art) == {"s1"}
    assert osm_municipality.stores_in_municipality("B", art) == {"s2"}
    assert osm_municipality.stores_in_municipality("C", art) == set()


def test_municipality_store_groups(artifact):
    art = osm_municipality.load_artifact(artifact)
    groups = osm_municipality.municipality_store_groups(art)
    assert groups == {"A": {"s1"}, "B": {"s2"}}


def test_default_artifact_missing_fails_loudly(tmp_path, monkeypatch):
    """The artifact is deploy-time generated (``data/`` is gitignored) and not
    committed; the zero-arg default path must raise ``FileNotFoundError``
    naming the generator, never silently return an empty artifact."""
    absent = tmp_path / "absent" / "osm_municipality.json"
    monkeypatch.setattr(osm_municipality, "_DEFAULT_ARTIFACT", absent)
    osm_municipality.load_artifact.cache_clear()
    with pytest.raises(FileNotFoundError) as excinfo:
        osm_municipality.load_artifact()
    msg = str(excinfo.value)
    assert "osm_municipality_assign.py" in msg
    assert "--osm" in msg and "--stores" in msg and "--out" in msg
    # The zero-arg convenience wrappers propagate the same loud failure.
    with pytest.raises(FileNotFoundError):
        osm_municipality.store_municipality("s1")
