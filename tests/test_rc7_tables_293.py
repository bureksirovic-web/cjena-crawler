"""RC7-C1 (cjena-crawler#293): data-integrity pins for the shipped hr tables.

The three tables under ``service/data/hr/`` are reference data with no loader
on this branch yet (RC7-T1a owns the loader, cjena-crawler#294). These pins
guard the data itself so a row-count or content claim in a PR body, CHANGELOG,
or review can be checked mechanically instead of argued.

Provenance of every count below (measured, not asserted from memory):
- abbrev_hr.tsv: 35 data rows (2 comment lines + header + 35 rows = 38 lines;
  ``awk``/``grep``/loader-length all agree). Luna's "34 rows" claim on PR #356
  was refuted 2026-12-11 with three independent counts.
- A second Luna claim on PR #356 — that this test file is absent from the PR
  diff, so "the claimed regression pin will not ship" — was also refuted
  2026-12-11: ``gh pr diff 356 --name-only`` lists ``tests/test_rc7_tables_293.py``
  (new file, blob d8434b9), and the file's full content is in the diff. The pin
  ships with this PR.
- diacritics_hr.tsv: 33 data rows (header + 33 rows).
- keep_case.tsv: 5 tokens (UHT, PET, BIO, XL, XXL). Single-letter S/M/L are
  deliberately OMITTED (ambiguous with the Croatian preposition "s"); this pin
  encodes that decision so a later "add S/M/L" review finding is caught here.
"""

from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TABLES = REPO / "service" / "data" / "hr"


def _data_lines(name: str) -> list[str]:
    """Non-comment, non-blank lines of a table file."""
    text = (TABLES / name).read_text(encoding="utf-8")
    return [
        line
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_abbrev_hr_has_exactly_35_rows():
    # Header + 35 data rows; the header is the first non-comment line.
    lines = _data_lines("abbrev_hr.tsv")
    assert lines[0].split("\t") == ["abbrev", "expansion", "example"]
    assert len(lines) - 1 == 35


def test_abbrev_hr_rows_are_structurally_sound():
    lines = _data_lines("abbrev_hr.tsv")[1:]  # skip header
    keys = set()
    for line in lines:
        parts = line.split("\t")
        assert len(parts) == 3, f"row is not 3 columns: {line!r}"
        abbrev, expansion, example = parts
        assert abbrev and abbrev.strip() == abbrev, f"blank/untrimmed key: {line!r}"
        assert expansion and expansion.strip() == expansion, (
            f"blank expansion: {line!r}"
        )
        assert example and example.strip() == example, f"blank example: {line!r}"
        assert abbrev not in keys, f"duplicate abbrev key: {abbrev!r}"
        keys.add(abbrev)
    # The two deliberate decisions pinned in the file's own comments:
    assert "hr." not in keys, "bare 'hr.' must NOT be expanded (hrvatski vs hrskavi)"
    assert "kiki.hr." in keys, "compound 'kiki.hr.' must be present (kikiriki hrskavi)"


def test_diacritics_hr_has_exactly_33_rows():
    lines = _data_lines("diacritics_hr.tsv")
    assert lines[0].split("\t") == ["ascii", "correct"]
    assert len(lines) - 1 == 33


def test_keep_case_has_exactly_the_five_reviewed_tokens():
    tokens = _data_lines("keep_case.tsv")
    assert tokens == ["UHT", "PET", "BIO", "XL", "XXL"]
    # S/M/L deliberately omitted — ambiguous with the preposition "s".
    assert "S" not in tokens and "M" not in tokens and "L" not in tokens
