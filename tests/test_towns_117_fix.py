"""cjena-hr#117 — regression tests for the towns.csv duplicate-name reorder.

The data fix is a reorder patch (evidence/towns-117/towns-117-fix.py moves the
municipality-matching row to the front of every duplicate-name group). The
crawler-side fix is an ORDER BY change in service/routers/v2.py (search_towns);
that file is outside this lane's owned globs, so it ships as
evidence/towns-117/v2-search-towns-municipality.patch and the API tests below
skip (with a measured reason) until a v2.py-owning lane applies it.

These tests protect both halves:

  1. the corrected register (evidence/towns-117/towns-117-fix.csv) puts the
     municipality-matching row first in every duplicate-name group that has
     one — including the four cases named in the issue;
  2. the corrected register is a pure row reorder of the original (same row
     multiset, same header); skipped with a measured reason when the cjena-hr
     working copy is absent;
  3. the patch script is idempotent: re-running it on the corrected register
     verifies PASS and changes no order;
  4. GET /v2/towns/ ranks the municipality-matching row first (senj/porec/
     sibenik/vodice) and exact-match ordering does not regress (varazdin);
     skipped with a measured reason while the v2.py ORDER BY fix is absent.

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
V2_ROUTER = REPO_ROOT / "service" / "routers" / "v2.py"
# The original register lives in the cjena-hr job checkout, not in this repo.
ORIGINAL_CSV = Path("/home/tomi/Research/jobs/2026-12-06-cjena-hr/data/towns.csv")

# Sentinel identifying the crawler-side ORDER BY fix (cjena-hr#117). The fix
# lives in service/routers/v2.py, which is outside this lane's owned globs; it
# ships as evidence/towns-117/v2-search-towns-municipality.patch until a lane
# that owns v2.py applies it. The API tests below only run when the fix is
# present, so CI stays green on this branch.
_V2_FIX_SENTINEL = "DESC NULLS LAST"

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
    """Row multiset and header must be identical; only order changed."""
    if not ORIGINAL_CSV.is_file():
        pytest.skip(
            f"cjena-hr register absent at {ORIGINAL_CSV} (this test only "
            "runs where the job checkout exists)"
        )
    header_o, rows_o = _read(ORIGINAL_CSV)
    header_f, rows_f = _read(FIXED_CSV)
    assert header_o == header_f
    assert Counter(map(tuple, rows_o)) == Counter(map(tuple, rows_f))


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
    DB-backed: skips without the seeded cjena_api_test DB. Gated on the v2.py
    ORDER BY fix being present (evidence/towns-117/v2-search-towns-municipality.patch).
    """
    if _V2_FIX_SENTINEL not in V2_ROUTER.read_text(encoding="utf-8"):
        pytest.skip(
            "service/routers/v2.py ORDER BY fix not applied on this branch "
            "(lands via evidence/towns-117/v2-search-towns-municipality.patch; "
            "v2.py is outside this lane's owned globs)"
        )
    for q, expected_slug, expected_muni in [
        ("senj", "senj-2", "Senj"),
        ("porec", "porec-2", "Poreč"),
        ("sibenik", "sibenik-2", "Šibenik"),
        ("vodice", "vodice-3", "Vodice"),
    ]:
        body = client.get("/v2/towns/", params={"q": q, "limit": 10}).json()
        assert body["towns"], f"q={q}: no results"
        top = body["towns"][0]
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
