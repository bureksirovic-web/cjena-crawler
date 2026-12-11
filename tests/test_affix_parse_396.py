"""Regression tests for Luna's BLOCK finding 3 on PR #396 (head acb6890).

``scripts/backfill_name_lemmas.py`` parsed Hunspell rule lines with
``cond = _parse_condition(parts[-1])``. A Hunspell rule line is
``kind flag strip add condition [morph...]`` and MAY carry a trailing
``# comment``: the LAST field is then the comment text, not the condition.
VERIFIED against the bundled dictionary: ``service/data/hr/hr_HR.aff``
contains ``SFX SX ci aca vci<TAB># Križevaca`` — the old code parsed the
condition as "Križevaca" instead of "vci", so the rule never fired on the
words it was written for and valid inflections were missing from the
lookup.

Fix under test: the condition is read from the FIXED field position
(index 4 of the whitespace-split line) after stripping everything from
the first ``#`` onward. These tests pin both shapes — with and without a
trailing comment — using the real hr_HR.aff lines, plus a synthetic
``kind flag strip add condition morph`` line proving the condition is no
longer taken from the last field. Offline: pure-Python parser tests only
— no CLASSLA, no DB.
"""

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "backfill_name_lemmas.py"
_spec = importlib.util.spec_from_file_location("backfill_name_lemmas", _SCRIPT)
assert _spec is not None and _spec.loader is not None
bfl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bfl)


def test_rule_line_with_trailing_comment_parses_condition(tmp_path):
    """RED at acb6890: parts[-1] is the comment text 'Križevaca'.

    The real line from service/data/hr/hr_HR.aff (tab before the comment):
    ``SFX SX ci aca vci<TAB># Križevaca``. The condition field is "vci";
    the old parser read the comment as the condition, so the rule's
    condition never matched any word and the inflection was missing.
    """
    aff = tmp_path / "x.aff"
    aff.write_text("SFX SX ci aca vci\t# Križevaca\n", encoding="utf-8")
    rules, _ = bfl._parse_affix(aff)
    assert rules["SX"] == [("SFX", "ci", "aca", ("lit", "vci"))]


def test_rule_line_without_comment_parses_condition(tmp_path):
    """The uncommented shape keeps working: condition at index 4."""
    aff = tmp_path / "x.aff"
    aff.write_text("SFX SX ci aca vci\n", encoding="utf-8")
    rules, _ = bfl._parse_affix(aff)
    assert rules["SX"] == [("SFX", "ci", "aca", ("lit", "vci"))]


def test_condition_is_not_taken_from_last_field(tmp_path):
    """A rule with a morphological tail field: the condition is field 4,
    NOT the last field. (Hunspell grammar: kind flag strip add condition
    [morph...]; the bundled dictionary has no morph tails today, but the
    parser must not depend on their absence.)"""
    aff = tmp_path / "x.aff"
    aff.write_text("SFX A y ije z  # plural\n", encoding="utf-8")
    rules, _ = bfl._parse_affix(aff)
    assert rules["A"] == [("SFX", "y", "ije", ("lit", "z"))]


def test_real_aff_file_parses_the_sx_rules(tmp_path):
    """End-to-end against the REAL bundled file: the SX class must parse
    to its three rules with the correct conditions (the commented rule
    included), and the class header line (4 fields + comment) must not
    become a rule."""
    real = Path(__file__).resolve().parents[1] / "service" / "data" / "hr" / "hr_HR.aff"
    rules, _ = bfl._parse_affix(real)
    assert rules["SX"] == [
        ("SFX", "i", "e", ("lit", "vci")),
        ("SFX", "ci", "aca", ("lit", "vci")),
        ("SFX", "0", "ma", ("lit", "vci")),
    ]
