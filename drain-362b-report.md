# drain-362b report — PR #362 Luna VERDICT FIX round 2 (issue #275)

Lane: drain-362b, worktree ~/worktrees/cjena-crawler/drain-362b, branched from
gh/lane/rc1-t7 @ a7247b52 (VERIFY-FIRST confirmed head unchanged and the
posted verdict is the round-2 FIX verdict). Push target: lane/rc1-t7, normal
push (updates PR #362). NOT merged. No production touched.

## Verify-first result

- `gh pr view 362 --json headRefOid,mergeable` → headRefOid
  a7247b525004531b16ea4d333f72a40a5767f8fb, MERGEABLE, OPEN — matches the
  verdict's sha; no newer verdict. Not already fixed: both findings were
  open at that head.
- Baseline before changes: `uv run pytest tests/test_basket_lines.py
  tests/test_town_offers_264.py -q` → 90 passed.

## Finding 1 — duplicate EAN lines share one lookup

Verdict: "`unresolved_listings` is keyed by EAN, so duplicate lines with the
same EAN but different quantities share one nearby lookup… serialize the SAME
offer independently on EVERY unresolved line with that EAN."

State at a7247b52 (measured, not assumed): the per-cell mirror was already
tracked per LINE INDEX (`nearby_attached` holds `line.index`), so both
duplicate lines' cells DID carry the mirror, each priced at its own qty. The
real gap was that duplicate lines produced no INDEPENDENT per-line entries
anywhere in the response (there was no per-line structure at all — finding 2).

Fix: every unresolved EAN line index is now recorded in
`unresolved_line_indexes` alongside the shared EAN-keyed lookup. The
dedicated `nearby_suggestions` structure (finding 2) emits one entry PER
LINE — duplicates included — each priced at that line's own qty. The
EAN-keyed lookup is computed once per EAN (verdict permits "compute offers
by EAN if desired"); serialization is independent per line.

Regression test (red before fix, green after):
`tests/test_basket_lines.py::test_duplicate_ean_lines_each_serialize_the_nearby_offer_independently`
— two lines, same EAN (OIL), qty 1 and 2, town drenje; asserts both lines
are missing, both carry the nearby object on their own cell (1.99 and 3.98),
and `nearby_suggestions` has two independent entries with prices [1.99,
3.98].

## Finding 2 — no dedicated per-line response structure

Verdict: "`nearby_attached` only tracks whether the suggestion was attached,
while the API stores it inside a store cell's `lines` array; clients
rendering one line per store can miss the suggestion… Fix: put the
line-level suggestion in a dedicated PER-LINE response structure (preferred…)"

Fix (preferred option taken): the response now carries a top-level
`nearby_suggestions: list` — one entry per unresolved EAN line, addressed by
its line index, each entry:

    {line, ean, chain, store_code, town_name, distance_km, price,
     offer_scope: "nearby"}

This matches Astra B5 ("separate nearby object per line") and makes the
structure the canonical carrier: a client rendering one line per store finds
the suggestion regardless of which cell mirrors it. The existing per-cell
`nearby` mirror on the first unresolved cell is kept (documented in the
`rule` string and code comments as a convenience duplicate for inline
rendering), so no client breaks and the response contract documents both
representations. The key is always present (empty list when nothing is
unresolved), pinning a stable contract. Store set, totals and ranking
unchanged (B5).

Regression tests (red before fix, green after):
- `tests/test_basket_lines.py::test_nearby_suggestions_live_in_a_dedicated_per_line_structure`
  — valpovo/OIL (unresolved in BOTH cells): the per-line structure carries
  the gorjani 1.29 entry addressed by line 0; a client rendering only the
  non-mirror cell still finds it; store set unchanged. Plus a resolved-line
  request (valpovo/PAPRIKA) pins `nearby_suggestions == []`.

## Proof (red → green)

- Before fix: both new tests FAILED (KeyError: 'nearby_suggestions') —
  red confirmed: `2 failed, 79 deselected`.
- After fix, proving command:
  `uv run pytest tests/test_basket_lines.py tests/test_town_offers_264.py -q`
  → **92 passed, 1 warning** (9.94 s).
- `uv run ruff check` → All checks passed.
- `uv run ruff format --check` → 2 files already formatted.
- `uv run ty check` → All checks passed.
- Full suite `uv run pytest -q`: **2704 passed, 1 failed, 6 skipped** (19:41).
  The single failure is `tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`
  — PRE-EXISTING and unrelated: it fails identically at the base commit
  (a7247b52) with my changes stashed, in 0.07 s, and asserts on
  cjena-hr data/towns.csv header drift (an additive column beyond the known
  `non_spatial`). It is not in my owned globs and is not caused by this diff.
  All 92 tests in the proving command are green.

## Owned globs respected

Committed only: service/basket_lines.py, tests/test_basket_lines.py,
drain-362b-report.md. v2.py, test_town_offers_264.py (PR #363), basket_opt.py,
CHANGELOG.md untouched. Staging DB used read-only via the
tests/_db_provision.py scratch pattern (throwaway DBs only).

## Blockers

None.