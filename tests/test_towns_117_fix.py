"""cjena-hr#117 — regression tests for the towns.csv duplicate-name reorder.

The data fix is a reorder patch (evidence/towns-117/towns-117-fix.py moves the
municipality-matching row to the front of every duplicate-name group). The
crawler-side fix is an ORDER BY change in service/routers/v2.py (search_towns);
it shipped as evidence/towns-117/v2-search-towns-municipality.patch and is now
applied on this branch, so the API tests below run.

These tests protect both halves:

  1. the corrected register (evidence/towns-117/towns-117-fix.csv) puts the
     municipality-matching row first in every duplicate-name group that has
     one — including the four cases named in the issue;
  2. the corrected register is a pure row reorder of the original (same row
     multiset projected onto the fixed columns; the fixed header is a prefix
     of the live register's header, tolerating only the known additive
     'non_spatial' and 'status' columns, cjena-hr#747/#1064 — see issue #223); skipped with a
     measured reason when the cjena-hr working copy is absent;
  3. the patch script is idempotent: re-running it on the corrected register
     verifies PASS and changes no order;
  4. GET /v2/towns/ ranks the municipality-matching row first (senj/porec/
     sibenik/vodice) and exact-match ordering does not regress (varazdin);
     runs now that the v2.py ORDER BY fix is applied (DB-gated).

Run (from the repo root):
    uv run --frozen pytest tests/test_towns_117_fix.py -v
"""

from __future__ import annotations

import csv
import subprocess
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FIX_SCRIPT = REPO_ROOT / "evidence" / "towns-117" / "towns-117-fix.py"
FIXED_CSV = REPO_ROOT / "evidence" / "towns-117" / "towns-117-fix.csv"
# The original register lives in the cjena-hr job checkout, not in this repo.
ORIGINAL_CSV = Path("/home/tomi/Research/jobs/2026-12-06-cjena-hr/data/towns.csv")

# Known additive columns the live register may carry beyond the fixed
# snapshot's header, with the VALUES measured in the live register
# (cjena-hr data/towns.csv, header + value census checked 2026-12-12:
# non_spatial is true/false; status is '' or 'retired' — one retired row,
# the zadar-2 remap from cjena-hr#1064). Tolerating the COLUMNS is required
# (they are present in the live register), but their values are validated,
# not blindly trusted: an unmeasured value fails the test and forces a
# re-evaluation of the towns-117 snapshot instead of silent schema drift.
TOLERATED_EXTRA_COLUMN_VALUES: dict[str, frozenset[str]] = {
    "non_spatial": frozenset({"true", "false"}),
    "status": frozenset({"", "retired"}),
}


def check_tolerated_extra_columns(
    header_o: list[str], rows_o: list[list[str]], n: int
) -> None:
    """Assert the columns past the fixed header (index ``n``) are exactly the
    known additive ones AND that every row's value in those columns is within
    the measured allowed set. Raises AssertionError otherwise."""
    extra = header_o[n:]
    assert set(extra) <= set(TOLERATED_EXTRA_COLUMN_VALUES), (
        f"live register gained unexpected columns {extra!r} beyond the known "
        "additive columns (cjena-hr#747/#1064); re-evaluate the "
        "towns-117 snapshot instead of silently tolerating them"
    )
    for col in extra:
        allowed = TOLERATED_EXTRA_COLUMN_VALUES[col]
        idx = header_o.index(col)
        bad = {row[idx] for row in rows_o} - allowed
        assert not bad, (
            f"tolerated column {col!r} carries unmeasured values "
            f"{sorted(bad)!r}; allowed: {sorted(allowed)!r} — re-evaluate "
            "the towns-117 snapshot instead of silently tolerating schema "
            "drift"
        )


def test_tolerated_extra_column_values_are_validated() -> None:
    """Pin the value validation itself — runs WITHOUT the cjena-hr working
    copy (the pure-reorder test skips there; this one never does)."""
    base_header = ["slug", "name", "source"]
    # Measured values pass (live register: non_spatial true/false; status
    # ''/'retired').
    check_tolerated_extra_columns(
        base_header + ["non_spatial", "status"],
        [["a", "A", "s", "false", ""], ["b", "B", "s", "true", "retired"]],
        3,
    )
    # An unknown extra column fails.
    with pytest.raises(AssertionError):
        check_tolerated_extra_columns(
            base_header + ["bogus"], [["a", "A", "s", "x"]], 3
        )
    # A known column with an unmeasured value fails (e.g. a future
    # 'stable' status would force a re-evaluation, not silent tolerance).
    with pytest.raises(AssertionError):
        check_tolerated_extra_columns(
            base_header + ["status"], [["a", "A", "s", "stable"]], 3
        )
    # A known column with a wrong-typed value for non_spatial fails.
    with pytest.raises(AssertionError):
        check_tolerated_extra_columns(
            base_header + ["non_spatial"], [["a", "A", "s", "yes"]], 3
        )


# The four concrete wrong-resolution cases from issue #117.
ISSUE_CASES = {
    "senj": "senj-2",
    "porec": "porec-2",
    "sibenik": "sibenik-2",
    "vodice": "vodice-3",
}


def fold(text: str) -> str:
    """Name key equivalent to cjena.towns.name_norm (f_unaccent + lower)."""
    s = text.lower().replace("đ", "d").replace("Đ", "d")
    return "".join(
        c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn"
    )


def _read(path: Path) -> tuple[list[str], list[list[str]]]:
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader)
        return header, [row for row in reader]


def test_fixed_csv_first_row_is_municipality_matching_row():
    """Every duplicate-name group with a self-municipality row must lead with it."""
    header, rows = _read(FIXED_CSV)
    name_i, muni_i = header.index("name"), header.index("municipality")
    groups: dict[str, list[list[str]]] = defaultdict(list)
    for row in rows:
        groups[fold(row[name_i])].append(row)
    checked = 0
    for key, members in groups.items():
        if len(members) < 2:
            continue
        if any(fold(m[muni_i]) == key for m in members):
            assert fold(members[0][muni_i]) == key, (
                f"group '{key}': first row municipality {members[0][muni_i]!r} != name"
            )
            checked += 1
    # Measured 2026-12-07: 58 of 328 duplicate groups have a
    # municipality-matching row; all 58 must now lead with it.
    assert checked == 58, f"expected 58 fixable groups, checked {checked}"


def test_issue_cases_resolve_to_real_towns():
    """senj/porec/sibenik/vodice first matches must be the real towns."""
    header, rows = _read(FIXED_CSV)
    slug_i, name_i, muni_i = (
        header.index("slug"),
        header.index("name"),
        header.index("municipality"),
    )
    first: dict[str, list[str]] = {}
    for row in rows:
        first.setdefault(fold(row[name_i]), row)
    for case, expected_slug in ISSUE_CASES.items():
        row = first[fold(case)]
        assert row[slug_i] == expected_slug, (
            f"{case}: first match is {row[slug_i]!r}, expected {expected_slug!r}"
        )
        assert fold(row[muni_i]) == fold(case), (
            f"{case}: first match municipality {row[muni_i]!r} != name"
        )


def test_fixed_csv_is_a_pure_reorder_of_the_original():
    """Fixed CSV must be a pure row reorder of the original register.

    Issue #223: the live register (cjena-hr data/towns.csv) legitimately
    gained an ADDITIVE column after the towns-117 snapshot was taken —
    'non_spatial' (cjena-hr ce32b538, towns-47 / cjena-hr#747, 2026-12-09:
    marks the 397 coord-less towns) and 'status' (cjena-hr#1064). The fix
    script (towns-117-fix.py) is a reorder-only patch and can neither know
    about nor reproduce later schema evolution, so an exact header equality
    check is stale by design. The tolerance is MEASURED, not speculative:
    the live register header (checked 2026-12-12) is
    slug,name,municipality,county,postal_codes,lat,lon,source,non_spatial,status.

    The invariant is kept at full strength for the data that existed at fix
    time: the fixed header must be a PREFIX of the original header, the only
    tolerated extra columns are the known additive 'non_spatial' and 'status',
    AND those tolerated columns' values must be within the measured allowed
    sets (:data:`TOLERATED_EXTRA_COLUMN_VALUES`) — an unexpected value fails
    and forces a re-evaluation of the snapshot. Projecting the original rows
    onto the fixed columns must yield the exact same row multiset (same rows,
    same counts — only order changed). Any other extra column, removed row,
    or altered value still fails.
    """
    if not ORIGINAL_CSV.is_file():
        pytest.skip(
            f"cjena-hr register absent at {ORIGINAL_CSV} (this test only "
            "runs where the job checkout exists)"
        )
    header_o, rows_o = _read(ORIGINAL_CSV)
    header_f, rows_f = _read(FIXED_CSV)
    n = len(header_f)
    assert header_o[:n] == header_f, (
        f"fixed header must be a prefix of the original header: "
        f"orig {header_o!r} vs fixed {header_f!r}"
    )
    check_tolerated_extra_columns(header_o, rows_o, n)
    assert Counter(tuple(r[:n]) for r in rows_o) == Counter(map(tuple, rows_f))


def test_patch_script_idempotent_on_corrected_register(tmp_path):
    """Re-running the script on the corrected file verifies PASS, order kept."""
    out = tmp_path / "refixed.csv"
    proc = subprocess.run(
        [
            sys.executable,
            str(FIX_SCRIPT),
            "--in",
            str(FIXED_CSV),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "verification: PASS" in proc.stdout
    _, rows_orig = _read(FIXED_CSV)
    _, rows_refixed = _read(out)
    assert rows_orig == rows_refixed, "re-running the fix changed the order"


def test_search_towns_prefers_self_municipality_row(client):
    """GET /v2/towns/?q= must rank the municipality-matching row first.

    cjena-hr#117: before the ORDER BY fix, q=sibenik returned the village
    'Sibenik' (muni Veliki Grđevac) above the city 'Šibenik' (muni Šibenik),
    and q=senj returned the Buzet settlement above the real Senj. The fix
    ranks rows whose municipality equals the town name above the rest.
    DB-backed: the v2.py ORDER BY fix (evidence/towns-117/
    v2-search-towns-municipality.patch) is applied on this branch, so this
    test runs and guards the ranking wherever the test DB holds the case
    towns. The CI fixture seed (service/db/cjena_seed.sql) is sparse and has
    none of them, so the test skips with a measured data-dependent reason
    there; the rig's full-register cjena_api_test (6,789 rows) runs it.
    """
    cases = [
        ("senj", "senj-2", "Senj"),
        ("porec", "porec-2", "Poreč"),
        ("sibenik", "sibenik-2", "Šibenik"),
        ("vodice", "vodice-3", "Vodice"),
    ]
    results = {
        q: client.get("/v2/towns/", params={"q": q, "limit": 10}).json()["towns"]
        for q, _slug, _muni in cases
    }
    present = [(q, slug, muni) for q, slug, muni in cases if results[q]]
    if not present:
        pytest.skip(
            "test DB has none of the #117 case towns (senj/porec/sibenik/"
            "vodice); the CI fixture seed is sparse and the full-register DB "
            "(rig cjena_api_test, 6,789 rows) is required to rank same-name "
            "towns — data-dependent skip, not a DB-availability skip"
        )
    for q, expected_slug, expected_muni in present:
        top = results[q][0]
        assert top["slug"] == expected_slug, (
            f"q={q}: first result {top['slug']!r} ({top['municipality']!r}), "
            f"expected {expected_slug!r} ({expected_muni!r})"
        )


def test_search_towns_exact_match_still_wins(client):
    """The pre-existing exact > prefix ordering must not regress (varazdin).

    Independent of the #117 fix: varazdin is a unique exact match and must
    stay first before and after the ORDER BY change. DB-backed.
    """
    body = client.get("/v2/towns/", params={"q": "varazdin"}).json()
    assert body["towns"][0]["slug"] == "varazdin"


def test_patch_script_moves_self_muni_row_from_last_to_first(tmp_path):
    """Mini register: the wrong row is FIRST, the right one LAST — the script
    must swap them; a file with no duplicate groups passes through unchanged.
    """
    src = tmp_path / "mini.csv"
    with src.open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(
            [
                ["slug", "name", "municipality"],
                ["senj", "Senj", "Buzet"],
                ["senj-2", "Senj", "Senj"],
            ]
        )
    out = tmp_path / "mini-fixed.csv"
    proc = subprocess.run(
        [sys.executable, str(FIX_SCRIPT), "--in", str(src), "--out", str(out)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    rows = list(csv.reader(out.open(newline="", encoding="utf-8")))[1:]
    assert rows[0][0] == "senj-2", "mini case: senj-2 must come first"
    assert rows[1][0] == "senj"

    # No duplicate groups: output must equal input exactly.
    uniq = tmp_path / "uniq.csv"
    with uniq.open("w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(
            [
                ["slug", "name", "municipality"],
                ["zagreb", "Zagreb", "Zagreb"],
                ["senj", "Senj", "Senj"],
            ]
        )
    out2 = tmp_path / "uniq-fixed.csv"
    proc = subprocess.run(
        [sys.executable, str(FIX_SCRIPT), "--in", str(uniq), "--out", str(out2)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert list(csv.reader(out2.open(newline="", encoding="utf-8"))) == list(
        csv.reader(uniq.open(newline="", encoding="utf-8"))
    ), "no-duplicate file must pass through unchanged"
