"""Regression tests for Luna's FIX round 9 on PR #396 (head 3e1a534).

``scripts/backfill_name_lemmas.py`` parsed a Hunspell rule condition with
``_parse_condition``. A condition may COMBINE a character class with a
literal suffix — e.g. ``[^e]dac`` or ``[bčz]uti`` — meaning "the word ends
with the literal suffix AND the character immediately before that suffix is
in (or out of) the class". The old parser only recognised a token as a
character class when the WHOLE token was ``[...]``; a mixed token like
``[^e]dac`` starts with ``[`` but ends with ``dac``, so it fell through to
``("lit", "[^e]dac")`` — an ends-with check against the literal string
"[^e]dac", which never matches a real surface. The nine mixed conditions in
the bundled ``service/data/hr/hr_HR.aff`` therefore never fired and their
valid inflections never entered the lookup:

    [bčz]uti  [^čćs]ak  [^čćšjžđ]i  [čćšjžđ]i  [čšsj]ak
    [^e]dac   [e]dac    [^o]sti     [o]sti

Semantics were verified against the hunspell binary (1.7.5), not assumed:
for a mixed condition the character class tests the character immediately
BEFORE the literal suffix in the ORIGINAL word (not the word's final
character), the word must still end with the literal suffix, and a word that
is exactly the suffix (nothing before it) does not fire. Pure classes
(``[abc]`` / ``[^abc]``) and bare literals keep their existing meaning.

These tests run offline against the REAL bundled dictionary/affix files —
no CLASSLA, no DB. RED at 3e1a534: the real-inflection assertions fail
because the mixed-condition rules never fire.
"""

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backfill_name_lemmas.py"
_spec = importlib.util.spec_from_file_location("backfill_name_lemmas", _SCRIPT)
assert _spec is not None and _spec.loader is not None
bfl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bfl)


def test_mixed_condition_is_not_a_literal():
    """RED at 3e1a534: a mixed token must not parse as ("lit", token).

    The bundled hr_HR.aff carries nine such conditions; each was being read
    as an ends-with-literal against its own bracket text, so the rule never
    matched any word.
    """
    for token in (
        "[^e]dac",
        "[e]dac",
        "[bčz]uti",
        "[^o]sti",
        "[o]sti",
        "[^čćs]ak",
        "[čšsj]ak",
        "[^čćšjžđ]i",
        "[čćšjžđ]i",
    ):
        cond = bfl._parse_condition(token)
        assert cond is not None, token
        assert cond != ("lit", token), f"{token} still parsed as a literal"


def test_mixed_condition_matches_class_before_suffix():
    """The class tests the character immediately BEFORE the literal suffix.

    Verified against hunspell 1.7.5: ``SFX A dac cem [^e]dac`` fires on
    "vodac" (char before "dac" is "o") and not on "sedac" (char is "e");
    a word that is exactly the suffix does not fire.
    """
    # [^e]dac: word ends with "dac" and the char before it is not "e".
    cond = bfl._parse_condition("[^e]dac")
    assert bfl._condition_matches(cond, "povodac")  # 'o' before 'dac' -> fires
    assert not bfl._condition_matches(cond, "sedac")  # 'e' before 'dac' -> no
    assert not bfl._condition_matches(cond, "dac")  # nothing before suffix
    assert not bfl._condition_matches(cond, "piva")  # wrong ending

    # [e]dac: mirror image — only an 'e' before the suffix fires.
    cond = bfl._parse_condition("[e]dac")
    assert bfl._condition_matches(cond, "sedac")
    assert not bfl._condition_matches(cond, "povodac")

    # [bčz]uti: char before "uti" must be b/č/z.
    cond = bfl._parse_condition("[bčz]uti")
    assert bfl._condition_matches(cond, "čuti")  # 'č' in {b,č,z}
    assert bfl._condition_matches(cond, "buti")  # 'b' in {b,č,z}
    assert not bfl._condition_matches(cond, "suti")  # 's' not in class
    assert not bfl._condition_matches(cond, "uti")  # nothing before suffix


def test_pure_class_and_literal_still_work():
    """The fix must not break the unconditional, pure-class or literal cases."""
    assert bfl._parse_condition("") is None
    assert bfl._parse_condition(".") is None
    # pure class: final character in / not in the set
    chars, negated = bfl._parse_condition("[abc]")
    assert bfl._condition_matches((chars, negated), "abc")
    assert not bfl._condition_matches((chars, negated), "pivo")
    neg_chars, neg_negated = bfl._parse_condition("[^abc]")
    assert bfl._condition_matches((neg_chars, neg_negated), "pivo")
    assert not bfl._condition_matches((neg_chars, neg_negated), "abc")
    # bare literal: ends-with
    assert bfl._condition_matches(("lit", "ti"), "čuti")
    assert not bfl._condition_matches(("lit", "ti"), "pivo")


def test_real_mixed_inflections_enter_the_lookup():
    """RED at 3e1a534: real inflections from mixed conditions must reach
    the lookup.

    "povodac" -> "povocem" (rule ``SFX VL dac cem [^e]dac``) and
    "čuti" -> "čujem" (rule ``SFX WW ti jem [bčz]uti``) are generated by
    rules that never fired before this fix, so the pairs are absent from the
    lookup built at head 3e1a534. Both surfaces are real hunspell-validated
    inflections of dictionary headwords.
    """
    rows = bfl._build_lookup_rows(1_000_000)
    rowset = set(rows)
    assert ("povocem", "povodac") in rowset, "[^e]dac inflection missing"
    assert ("cujem", "cuti") in rowset, "[bčz]uti inflection missing"
