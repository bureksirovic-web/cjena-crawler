"""Regression tests for the #314 lookup generator (fix lane).

Luna's review found that ``scripts/backfill_name_lemmas.py`` built
``public.query_lemma_lookup`` by lemmatising dictionary headwords — but
headwords are already base forms, so almost every mapping was an identity
and inflected query surfaces ("jogurta", "piva") never resolved. The fix
expands each headword's morphological tag through the bundled .aff rules
into spell-validated inflected surfaces.

These tests run the generator offline: the real ``service/data/hr``
dictionary + affix files and pyhunspell only — no CLASSLA, no torch, no
DB. The build runs once per module (shared fixture) and covers the six
folded mappings the DB-layer tests seed, plus ``kruha`` → ``kruh``.
"""

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backfill_name_lemmas.py"
_spec = importlib.util.spec_from_file_location("backfill_name_lemmas", _SCRIPT)
assert _spec is not None and _spec.loader is not None
bfl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bfl)

# The six folded surface->lemma mappings that tests/test_search_lemmas_314.py
# seeds into query_lemma_lookup; the generator must emit the same space.
_REQUIRED = {
    "jogurta": "jogurt",
    "piva": "pivo",
    "pelene": "pelena",
    "sira": "sir",
    "keksa": "keks",
    "deterdzenta": "deterdzent",
}


@pytest.fixture(scope="module")
def lookup() -> dict[str, list[str]]:
    # Luna review FIX round 8 (PR #396): the generator stores every
    # (surface, lemma) pair, so one surface may carry several lemmas.
    # Group the rows per surface instead of collapsing to one dict value.
    rows = bfl._build_lookup_rows(1_000_000)
    assert rows, "lookup generator produced no rows"
    grouped: dict[str, list[str]] = {}
    for surface, lemma in rows:
        grouped.setdefault(surface, []).append(lemma)
    return grouped


def test_required_inflected_mappings(lookup):
    """The six seeded surfaces must resolve to their base lemmas."""
    missing = {
        surface: lookup.get(surface)
        for surface, lemma in _REQUIRED.items()
        if lemma not in lookup.get(surface, [])
    }
    assert not missing, f"missing/wrong mappings: {missing}"


def test_kruh_inflection(lookup):
    """The lead's extra seed: genitive/locative of kruh must resolve."""
    assert "kruh" in lookup.get("kruha", [])
    assert "kruh" in lookup.get("kruhu", [])


def test_rows_are_folded_non_identity_and_alphabetic(lookup):
    for surface, lemmas in lookup.items():
        for lemma in lemmas:
            assert surface != lemma, f"identity row: {surface}"
            assert surface.isalpha() and lemma.isalpha(), (surface, lemma)
            assert surface == surface.lower() and lemma == lemma.lower()


def test_lookup_is_substantial(lookup):
    """The old headword-lemma approach produced ~11k rows; the fix must
    produce the full spell-validated expansion (~760k), not a trickle."""
    assert len(lookup) > 100_000


def test_cap_bounds_the_output():
    rows = bfl._build_lookup_rows(50)
    assert 0 < len(rows) <= 50


def test_condition_matches_tests_original_word():
    # Hunspell conditions evaluate the ORIGINAL word's last character:
    # a bare literal means "ends with", a char set means "last char in".
    assert bfl._condition_matches(None, "anything")
    assert bfl._condition_matches(("lit", "a"), "jogurta")
    assert not bfl._condition_matches(("lit", "a"), "pivo")
    chars, negated = bfl._parse_condition("[abc]")
    assert bfl._condition_matches((chars, negated), "abc")
    assert not bfl._condition_matches((chars, negated), "pivo")
    neg_chars, neg_negated = bfl._parse_condition("[^abc]")
    assert bfl._condition_matches((neg_chars, neg_negated), "pivo")
    assert not bfl._condition_matches((neg_chars, neg_negated), "abc")
    assert bfl._parse_condition(".") is None


def test_apply_rule_literal_strip():
    # SFX with a literal suffix strip: stem + add.
    assert bfl._apply_rule("SFX", "a", "ovi", None, "kava") == "kavovi"
    assert bfl._apply_rule("SFX", "a", "ovi", None, "pivo") is None
    # PFX prepends add.
    assert bfl._apply_rule("PFX", "0", "ne", None, "kava") == "nekava"


def test_flag_chunks_resolves_af_map():
    af_map = {"331": "UU", "205": "WVXYZ"}
    assert bfl._flag_chunks("331", af_map) == ["UU"]
    assert bfl._flag_chunks("205", af_map) == ["WV", "XY", "Z"]
    assert bfl._flag_chunks("", af_map) == []
    # An unmapped tag falls back to its raw characters.
    assert bfl._flag_chunks("999", af_map) == ["9", "9", "9"]
