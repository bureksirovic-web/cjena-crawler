# discount-low-38 report — per-branch discount reference scope

Issue: bureksirovic-web/cjena-crawler#38 (audit-frontier F07, S2)
Lane: `lane/discount-low-38` off main@26a4b39
Date: 2026-12-07 wave

## Defect (confirmed)

The v2 fake-discount verdict (`/v2/products/{ean}/` → `chains[].akcija`)
compared ONE branch's akcija sale against chain-wide minimums:

1. **Reference**: `chain_best = min(best_price_30)` over ALL the chain's
   store rows — a branch's published 30-day low is a per-store feed field,
   so another branch's lower published figure could mark a genuine
   reduction at the claimed branch as `not-genuine`.
2. **History**: `_HISTORY_PRICES_SQL` did not select `p.store_id`, and the
   call site merged every history row of all the product's chain products
   regardless of store — the same cross-store contamination in the
   history-derived reference.

Audit trail: TRIAGE.md F07; `out/astra.md` fix proposal ("Evaluate each
offer against that store's published reference and history window");
`triage/verdict-W1.txt`: "F07: CONFIRMED — chain_best=min over all rows;
claim row from one store compared chain-wide." Audit-cited lines
v2.py:454 (claim selection) / v2.py:583 (history SQL) are at audit
checkout db1bb87; in current main the same code sits at ~593 and ~795.

## Fix (service/routers/v2.py — sole-owned by this lane)

Applied the issue's proposed fix at the router's scoping of inputs;
`service/price_flags.py` (pure classifier, not owned by this lane) is
unchanged.

1. `_HISTORY_PRICES_SQL` now selects `p.store_id` (NOT NULL in
   `service/db/psql.sql`, so every production row is attributable).
2. The history fetch call site stores `(store_id, HistoryRow)` pairs per
   chain product instead of bare rows.
3. `_chain_akcija` evaluates the claim against the claimed branch's own
   scope:
   - reference: the claim's **own store's** minimum published
     `best_price_30`; falls back to the chain-wide published minimum only
     when the claimed branch publishes no figure of its own — keeping the
     #104 semantics pinned by
     `tests/test_v2_akcija_wiring.py::test_chain_best_spans_all_stores`.
   - history: keeps rows attributed to the claim's `store_id`, plus rows
     with no attribution (synthetic rows only; dropping them unproven
     would over-filter). `classify_akcija` still re-filters to the exact
     `[claim_date − 30d, claim_date)` window, so date scope is unchanged.
   - claim selection (cheapest special row, ties newest-then-store) and the
     payload keys (`verdict`, `current_price`, `best_price_30`,
     `regular_price`, `history_min`, `history_days`, `reference_min`,
     `reference`, `reason`) are unchanged — shape stability preserved.

## Tests (tests/test_discount_low_38.py — owned; DB-free)

FakePool dispatched on SQL text, monkeypatched over `v2._v2db` (same
pattern as tests/test_v2_akcija_wiring.py and tests/test_basket_qty_40.py);
no database, no network, no clock (claim date pinned), lazy v2 import with
limiter reset per tests/test_v2_search_39.py. All fixture values synthetic.

Falsifiers — FAIL on pre-fix code, PASS with the fix (evidence:
`evidence/discount-low-38/prefix-test-run.txt` vs
`postfix-test-run.txt`):

- `test_branch_own_30d_low_beats_another_branch_low` — branch 10 akcija
  9.99 vs own published low 12.99; branch 11 published 7.99. Pre-fix:
  not-genuine (7.99). Fixed: genuine (reference 12.99).
- `test_history_is_the_claimed_branch_own` — branch 10 sale 9.99, own
  history floor 12.99; branch 11 history 7.99. Pre-fix: not-genuine
  (history_min 7.99). Fixed: genuine (history_min 12.99).
- `test_history_query_selects_store_id` — the history SQL SELECT now
  carries `store_id` (the claim's named mechanism).

Guards/control — pass on BOTH pre-fix and fixed code (prove no
over-correction):

- `test_fallback_chain_wide_when_branch_publishes_nothing` — #104 chain-wide
  fallback still fires when the claimed branch publishes no figure.
- `test_branch_own_history_still_accuses` — the branch's own cheap history
  (8.99) still marks a 9.99 sale not-genuine.
- `test_unattributed_history_rows_are_kept` — rows without store
  attribution are kept, not silently dropped.
- `test_payload_shape_unchanged` — the #104 payload key set is unchanged.

Pre-fix run: `3 failed, 4 passed` — the 3 falsifiers fail exactly as
claimed, the guards pass. Post-fix run: `7 passed`.

Existing suites: `tests/test_v2_akcija_wiring.py`, `tests/test_price_flags.py`,
`tests/test_unit_headline_45.py` — 61 passed before AND after the change
(no owned-file edits needed outside the 4 lane paths; no cross-lane test
file touched).

## Checks

- `uv run --frozen ruff check .` — All checks passed
- `uv run --frozen ruff format --check .` — 143 files already formatted
- `uv run --frozen pytest tests/test_discount_low_38.py -q -o addopts=` — 7 passed
- Full suite: `uv run --frozen pytest tests/ -q` — **817 passed, 6 skipped**
  (baseline ~810 passed, 6 skipped + 7 new tests; no flakes this run).

## Data clearance

Public code + public price data only. No :3210/:3211/:8123 touched. Tests
DB-free. All fixture prices synthetic.

## PR

- PR: https://github.com/bureksirovic-web/cjena-crawler/pull/56 (CI: GREEN —
  build 3.13 ubuntu-24.04 pass, 24s)
- lane-done opened the PR; body first line corrected to
  `Fixes bureksirovic-web/cjena-crawler#38` with the cross-repo note
  (precedent PRs #46/#54/#55) — lane-done's template hardcodes
  cjena-hr#38 (wrong repo).
- PR URL: https://github.com/bureksirovic-web/cjena-crawler/pull/56
- Rollback: revert the merge commit; behaviour is confined to
  service/routers/v2.py (`_chain_akcija`, `_HISTORY_PRICES_SQL`, history
  fetch call site, `_aggregate_chains` docstring/annotation).
