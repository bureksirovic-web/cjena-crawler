"""Regression tests for Luna's BLOCK on PR #396: the spell filter and the
stored lookup key must use the SAME normalization.

Luna's finding (VERDICT: BLOCK on head 38df774a): ``HunSpell.spell()`` sees
``hr_HR.aff``'s ``ICONV`` rules, which fold accented vowels but do NOT
remove Croatian diacritics (č ć š ž đ). ``_build_lookup_rows`` validated
each generated surface with ``checker.spell(surface)`` on the RAW form but
stored it under ``fold_name(surface)`` — so a surface whose raw form carries
a Croatian diacritic was rejected even though its folded key is a dictionary
word (headword ``Babić`` expands to ``babića``: ``spell`` fails because
ICONV does not fold ``ć``, while the fold ``babica`` IS a dictionary
headword). The row never reached ``public.query_lemma_lookup``, and the
query side — which folds query tokens with ``fold_name``
(``service/lemma_lookup.py``) — missed the lookup for ``babica``.

Fix under test: the spell filter accepts a surface when the dictionary
recognises it in EITHER its raw or its folded form; the stored key stays
``fold_name(surface)`` — validation and insertion now use one normalization
space. Offline: the real bundled ``service/data/hr`` dictionary + affix
files and pyhunspell only — no CLASSLA, no torch, no DB.
"""

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backfill_name_lemmas.py"
_spec = importlib.util.spec_from_file_location("backfill_name_lemmas", _SCRIPT)
assert _spec is not None and _spec.loader is not None
bfl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bfl)

# The fold the script stores lookup keys under — and the very function the
# query side (service/lemma_lookup.py) applies to query tokens.
fold_name = bfl.fold_name


@pytest.fixture(scope="module")
def checker():
    from hunspell import HunSpell  # type: ignore  # C extension, no stubs

    return HunSpell(str(bfl._dictionary_path()), str(bfl._affix_path()))


@pytest.fixture(scope="module")
def lookup() -> dict[str, list[str]]:
    # Luna review FIX round 8 (PR #396): one surface may carry multiple
    # lemmas (the generator stores every (surface, lemma) pair); group
    # the rows per surface instead of collapsing to one dict value.
    rows = bfl._build_lookup_rows(1_000_000)
    assert rows, "lookup generator produced no rows"
    grouped: dict[str, list[str]] = {}
    for surface, lemma in rows:
        grouped.setdefault(surface, []).append(lemma)
    return grouped


def test_iconv_does_not_fold_croatian_diacritics(checker):
    """The mechanism of the BLOCK: spell() rejects the accented surface
    while its fold_name key is a dictionary word."""
    assert not checker.spell("babića")
    assert checker.spell("babica")
    assert not checker.spell("begovića")
    assert checker.spell("begovica")


def test_diacritic_surface_folds_reach_the_lookup(lookup):
    """RED at head 38df774a: 'babića'/'begovića' were rejected by the raw
    spell filter, so their folded keys never reached the lookup."""
    assert "babic" in lookup.get("babica", [])
    assert "begovic" in lookup.get("begovica", [])


def test_previously_valid_surfaces_stay(lookup):
    """The filter fix must not drop rows the raw spell check already
    accepted (fold-only validation would lose ~323k raw-valid surfaces,
    e.g. 'abače' whose fold 'abace' is not a dictionary word). Every key
    the raw filter accepted still resolves — to dictionary-valid lemmas.

    Under the Luna round-8 pair-key fix a surface keeps ALL of its lemmas
    instead of the first-wins winner: 'paze' now carries both pag and
    paziti, 'vojnica'/'vojnicu' carry both vojnic and vojnik. Every
    previously-valid resolution is still present (superset, never a
    regression)."""
    for surface in ("paze", "vojnica", "vojnicu", "kruha", "babicu", "begovicu"):
        assert lookup.get(surface), f"{surface} lost its lookup row"
    assert "kruh" in lookup.get("kruha", [])
    assert "pag" in lookup.get("paze", [])
    assert "paziti" in lookup.get("paze", [])
    assert "vojnic" in lookup.get("vojnica", [])
    assert "vojnik" in lookup.get("vojnica", [])
    assert "vojnic" in lookup.get("vojnicu", [])


def test_stored_key_is_the_folded_query_form():
    """Storage and query must agree on the key space: the query side folds
    query tokens with fold_name, so the stored key is exactly that."""
    assert fold_name("Babića") == "babica"
    assert fold_name("Begoviću") == "begovicu"
