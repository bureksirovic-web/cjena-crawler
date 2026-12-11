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
    osm_municipality._load_cached.cache_clear()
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


def test_malformed_assignment_rows_are_skipped_not_raised():
    """Luna FIX (PR #371, round 4): a VALID JSON artifact with a malformed
    assignment row (``null``, a bare string, a list) must not raise
    ``AttributeError`` at ``row.get`` — the live lookup does not catch it,
    so it would 500 the nearby request. The malformed rows are skipped
    (fail-soft); the valid rows keep working."""
    art = {
        "counts": {"stores_total": 4, "assigned": 1},
        "assignment": {
            "s1": {"municipality": "A", "reason": None},  # valid
            "s2": None,  # the finding's case: {"assignment": {"store": null}}
            "s3": "oops",  # non-dict row of any kind
            "s4": ["not", "a", "dict"],
        },
        "adjacency": [["A", "B"]],
    }
    # adjacent_store_keys (the live lookup's widening input): no raise, the
    # valid row still resolves, the malformed rows are skipped.
    assert osm_municipality.adjacent_store_keys("A", art) == set()
    art2 = {
        "counts": {"stores_total": 4, "assigned": 1},
        "assignment": {
            "s1": {"municipality": "A", "reason": None},
            "s2": None,
            "s3": "oops",
            "s4": ["not", "a", "dict"],
            "s5": {"municipality": "B", "reason": None},  # valid, in B
        },
        "adjacency": [["A", "B"]],
    }
    assert osm_municipality.adjacent_store_keys("A", art2) == {"s5"}
    # store_municipality: a malformed row reads as unassigned, never raises.
    assert osm_municipality.store_municipality("s2", art) is None
    assert osm_municipality.store_municipality("s3", art) is None
    assert osm_municipality.store_municipality("s1", art) == "A"
    # stores_in_municipality / municipality_store_groups: malformed rows
    # skipped, valid rows kept.
    assert osm_municipality.stores_in_municipality("A", art) == {"s1"}
    assert osm_municipality.stores_in_municipality("B", art) == set()
    assert osm_municipality.municipality_store_groups(art) == {"A": {"s1"}}


def test_non_dict_assignment_member_is_treated_as_empty():
    """The whole ``assignment`` member malformed (a list, a string): treated
    as empty — no raise (Luna FIX PR #371 round 4)."""
    for bad in ([], "oops", 42, None):
        art = {"assignment": bad, "adjacency": [["A", "B"]]}
        assert osm_municipality.adjacent_store_keys("A", art) == set()
        assert osm_municipality.store_municipality("s1", art) is None
        assert osm_municipality.stores_in_municipality("A", art) == set()
        assert osm_municipality.municipality_store_groups(art) == {}


def test_non_object_root_degrades_to_empty_artifact(tmp_path, monkeypatch):
    """Luna FIX (PR #371, round 7): a VALID JSON artifact whose root is not an
    object (``[]``, ``null``, a bare string/number) must not raise
    ``AttributeError`` when a reader calls ``.get`` on it — the nearby route
    does not catch it, so it would 500. The root is validated: a non-object
    root degrades to an empty artifact (empty adjacency, no stores), never a
    raise. A MISSING artifact still fails loudly (separate test)."""
    for i, bad_root in enumerate(("[]", "null", '"oops"', "42")):
        p = tmp_path / f"root_{i}.json"
        p.write_text(bad_root)
        osm_municipality._load_cached.cache_clear()
        monkeypatch.setattr(osm_municipality, "_DEFAULT_ARTIFACT", p)
        monkeypatch.delenv(osm_municipality.ARTIFACT_ENV_VAR, raising=False)
        # load_artifact degrades to an empty dict — no AttributeError.
        assert osm_municipality.load_artifact() == {}
        # The nearby route's widening input degrades to an empty set.
        assert osm_municipality.adjacent_store_keys("A") == set()
        # The other readers degrade gracefully too.
        assert osm_municipality.store_municipality("s1") is None
        assert osm_municipality.adjacent_municipalities("A") == set()
        assert osm_municipality.stores_in_municipality("A") == set()
        assert osm_municipality.municipality_store_groups() == {}


def test_non_object_root_passed_explicitly_is_empty():
    """The same fail-soft rule when a non-object root is passed EXPLICITLY to
    a reader (Luna FIX PR #371 round 7): treated as an empty artifact, no
    raise. (``None`` is the readers' sentinel for "load from the default
    path", not a null root, so it is not in this list; the disk-path test
    above covers a JSON ``null`` root.)"""
    for bad in ([], "oops", 42):
        assert osm_municipality.adjacent_store_keys("A", bad) == set()
        assert osm_municipality.store_municipality("s1", bad) is None
        assert osm_municipality.adjacent_municipalities("A", bad) == set()
        assert osm_municipality.stores_in_municipality("A", bad) == set()
        assert osm_municipality.municipality_store_groups(bad) == {}


def test_default_artifact_missing_fails_loudly(tmp_path, monkeypatch):
    """The artifact is deploy-time generated (``data/`` is gitignored) and not
    committed; the zero-arg default path must raise ``FileNotFoundError``
    naming the generator, never silently return an empty artifact."""
    absent = tmp_path / "absent" / "osm_municipality.json"
    monkeypatch.setattr(osm_municipality, "_DEFAULT_ARTIFACT", absent)
    monkeypatch.delenv(osm_municipality.ARTIFACT_ENV_VAR, raising=False)
    osm_municipality._load_cached.cache_clear()
    with pytest.raises(FileNotFoundError) as excinfo:
        osm_municipality.load_artifact()
    msg = str(excinfo.value)
    assert "osm_municipality_assign.py" in msg
    assert "--osm" in msg and "--stores" in msg and "--out" in msg
    # The zero-arg convenience wrappers propagate the same loud failure.
    with pytest.raises(FileNotFoundError):
        osm_municipality.store_municipality("s1")


def test_env_var_overrides_default_path(tmp_path, monkeypatch):
    """Luna FIX (PR #371 round 2, finding 1): CJENA_OSM_MUNICIPALITY_JSON
    names the artifact path; the zero-arg call resolves through it."""
    p = tmp_path / "configured" / "municipality.json"
    p.parent.mkdir()
    p.write_text(json.dumps(FIXTURE))
    monkeypatch.setenv(osm_municipality.ARTIFACT_ENV_VAR, str(p))
    osm_municipality._load_cached.cache_clear()
    # The default path does not exist here; only the env var path resolves.
    monkeypatch.setattr(osm_municipality, "_DEFAULT_ARTIFACT", tmp_path / "absent.json")
    art = osm_municipality.load_artifact()
    assert art["counts"]["stores_total"] == 3
    assert osm_municipality.store_municipality("s1", art) == "A"


def test_explicit_path_beats_env_var(tmp_path, monkeypatch):
    """The explicit argument wins over the environment variable."""
    env_path = tmp_path / "env.json"
    env_path.write_text(json.dumps({"counts": {"stores_total": 99}}))
    explicit = tmp_path / "explicit.json"
    explicit.write_text(json.dumps(FIXTURE))
    monkeypatch.setenv(osm_municipality.ARTIFACT_ENV_VAR, str(env_path))
    osm_municipality._load_cached.cache_clear()
    art = osm_municipality.load_artifact(explicit)
    assert art["counts"]["stores_total"] == 3


def test_missing_env_var_path_fails_loudly(tmp_path, monkeypatch):
    """A configured-but-absent path still fails loudly naming the generator."""
    absent = tmp_path / "nowhere.json"
    monkeypatch.setenv(osm_municipality.ARTIFACT_ENV_VAR, str(absent))
    osm_municipality._load_cached.cache_clear()
    with pytest.raises(FileNotFoundError) as excinfo:
        osm_municipality.load_artifact()
    msg = str(excinfo.value)
    assert "osm_municipality_assign.py" in msg
    assert osm_municipality.ARTIFACT_ENV_VAR in msg
