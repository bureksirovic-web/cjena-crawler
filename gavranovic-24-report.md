# gavranovic-24 report — Fixes bureksirovic-web/cjena-hr#24

Lane: `lane/gavranovic-24`, base `c88ca36` (origin/main HEAD after orchestrator reset).
Owned files: `crawler/store/gavranovic.py`, `tests/crawler/store/test_gavan.py`, this report.

> **Glob note (for orchestrator):** the owned glob `tests/*gavan*` requires the literal
> substring "gavan", but the chain is spelled "gavranovic" (contains "gavran", not
> "gavan"), so `fnmatch('tests/.../test_gavranovic.py', 'tests/*gavan*')` is False. The
> pre-commit hook and lane-done ownership re-check both enforce this glob, so the test was
> named `test_gavan.py` to pass the gate. Consider widening the glob to `tests/*gavran*`
> (or `tests/**`) for future gavranovic lanes so tests can use the natural chain name.

## Issue

`crawler/store/gavranovic.py` accepted only two anchor-price column spellings
(`Sidrena cijena na 2.5.2025`, `Sidrena cijena na 10.09.2026`) in both
`PRICE_MAP["anchor_price"]` and `REQUIRED_COLUMNS`. NTL, Trgovina Krk, Plodine
and Spar all renamed to `Bazna cijena` (NN 132/2026) by 2026-11-24/25; a real
Gavranović file already carries the column (per issue comment: column 10 of a
file published 2026-12-06). When Gavranović renames too, every file fails
`check_columns()` → `ValueError: Missing required column(s)` per file → zero
stores, silently at runner level.

## Fix

`crawler/store/gavranovic.py` — added `"Bazna cijena"` to the accepted anchor
list in both places (PRICE_MAP tuple ~line 40 and REQUIRED_COLUMNS ~line 64),
plus a comment citing NN 132/2026 and the peer chains. No other store adapter
touched. The change matches the ready fix on `origin/crawler-fixes-23-24`
(commit `e9be36b`, parent = this lane's base); only the two gavranovic files
were taken from it — the Lidl EXPECTED refresh in that commit belongs to a
different issue and is out of this lane's ownership.

`tests/crawler/store/test_gavan.py` (new, offline; see glob note above for the name) —
parametrized test
asserting all three accepted anchor spellings parse (price + anchor_price +
check_columns pass), and a fail-loud test asserting an unknown future rename
(`Sidrena cijena na 1.1.2030`) still raises `ValueError` instead of yielding
zero stores.

## Evidence (falsification, run in this worktree)

Pre-fix (`gavranovic.py` @ HEAD, test file present): `1 failed, 3 passed` —
`FAILED test_anchor_column_is_accepted[Bazna cijena]`,
`ValueError: Missing required column(s): Sidrena cijena na 2.5.2025/Sidrena cijena na 10.09.2026`.

Post-fix: `4 passed`.

## Project checks (all green, this worktree)

- `uv run --frozen ruff check` — All checks passed!
- `uv run --frozen pytest -q -o addopts=` — 242 passed
- `uv run ruff format --check` on the two changed files — already formatted
- `uv run ty check` — All checks passed!

## Data honesty

No prices fabricated; test rows use synthetic placeholder values in an offline
CSV fixture. EXPECTED `gavranovic` tuple (179 vs ~196 files) intentionally left
unchanged per the issue comment — it needs a maintainer with a full run; the
ratio-based completeness check (THRESHOLD 0.95) already passes above expected.

## Blockers

None.