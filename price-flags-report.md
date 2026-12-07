# price-flags — fake-discount classifier (issue bureksirovic-web/cjena-hr#104)

Lane `price-flags`, Phase 2 P1. **Module-first**: this lane ships a pure
classification module only. No router/endpoint wiring — endpoint wiring follows
the Phase 1 merge (per the brief).

## Verdict

**DONE.** A pure, DB-free fake-discount classifier is implemented, unit-tested
against synthetic multi-date fixtures (all three verdicts + falsification), and
demonstrated against measured live data. Repo-wide gate is green.

## What ships

| File | Role |
|---|---|
| `service/price_flags.py` | Pure module: `classify_akcija()` + frozen dataclasses `PriceRow`, `HistoryRow`, `FlagResult`; `Verdict` enum (`genuine` / `not-genuine` / `insufficient-history`); `MIN_HISTORY_DATES = 2`. |
| `tests/test_price_flags.py` | 30 unit tests over synthetic fixtures; no DB, no network. |
| `evidence/price-flags/` | Falsification (both directions), live demo script + recorded output, final gate log. |

Pure functions only: `classify_akcija(row, history, *, best_price_30=None,
min_history_dates=MIN_HISTORY_DATES)` takes plain data and returns a
`FlagResult` carrying `.numbers()` and `.explain()` — the numbers shown with
every verdict, as the acceptance criteria require. Inputs are never mutated
(frozen slots dataclasses; verified by test).

## Decision rule (strict, ordered)

1. Current price = `row.special_price`; missing or non-positive →
   `insufficient-history`.
2. `special >= regular` (both valid) → **not-genuine** — an in-row fact, no
   history needed (the "akcija" price is at or above the row's own regular
   price).
3. `best_price_30` missing **and** fewer than `min_history_dates` distinct
   days with a usable price, where usable history means rows dated within
   the `HISTORY_WINDOW_DAYS` (30)-day window immediately **before**
   `row.price_date` → **insufficient-history**.
4. Otherwise compare against the lowest available reference (`best_price_30`
   first, then the history minimum, excluding same-day rows as the same
   observation): strictly below → **genuine**; tie or above → **not-genuine**.

Non-positive / missing prices are treated as missing everywhere. An explicit
`best_price_30` argument overrides the row's snapshot.

## Falsification (evidence/price-flags/)

- `falsification-without-logic.txt` — with a stub classifier that always
  returns `genuine`: **20 failed, 6 passed**, exit 1. The tests fail without
  the logic.
- `tests-with-logic.txt` — with the real module: **26 passed**, and my files
  clean under ruff check + format.

Both directions recorded, as required.

### P2 review fix (future-dated history rows)

Codex review finding on PR #5: when `history` contained a full product
timeline with observations **after** `row.price_date`, only same-day rows were
skipped, so future prices could count toward `history_days` and lower
`history_min` — changing the verdict or passing the depth gate. Fixed: only
rows dated **strictly before** `row.price_date` are usable history.
Falsification recorded in `evidence/price-flags/falsification-future-rows.txt`:
2 new tests fail without the fix (2 failed, 26 passed) and pass with it
(28 passed). Suite total now 28 lane tests; repo gate green (345 passed,
3 deselected).

### P2 review fix 2 (30-day history window)

Codex re-review at a534f85: the strictly-before filter kept EVERY earlier
price, so a cheap price from months ago could become `history_min` and mark a
genuine sale not-genuine — the fallback reference must mirror the 30-day
floor semantics of `best_price_30`. Fixed: only rows dated within
`HISTORY_WINDOW_DAYS` (30) days immediately before `row.price_date` count as
history (window `[price_date - 30d, price_date)`; the filter is idempotent,
so callers passing a prefiltered window are safe). Two regression tests;
falsification recorded in
`evidence/price-flags/falsification-30day-window.txt`: both fail without the
fix (2 failed, 28 passed) and pass with it (30 passed). Suite total now 30
lane tests; repo gate green.

## Live demo — measured values only (no invented numbers)

`evidence/price-flags/live_demo.py` runs read-only via `cjena_ro` (DSN from
env or decrypted in-memory from the systemd credential; never written to disk,
never printed). Recorded output in `live-demo-output.txt`. Measured facts
(2026-12-07):

- `prices`: 15,307,504 rows, **1 distinct price_date** (2026-12-06);
  `chain_prices`: 153,093 rows, 1 date; own-history depth before the latest
  date = **0 days**. The DB is single-date today, so any verdict that needs
  multi-day history is labelled `insufficient-history` rather than inventing
  history.
- Akcija rows (`special_sale_type ILIKE '%akcij%'`): **regular==special
  902,029; special<regular 0; special>regular 0.** Every live akcija row
  carries regular==special, so the in-row rule (step 2) decides all of them as
  **not-genuine**.
- A deterministic 5-row sample (`ORDER BY chain_product_id, store_id LIMIT 5`)
  classified with the pure module: all 5 → `not-genuine` (e.g. 16.99/16.99,
  1.79/1.79). Multi-date genuine/insufficient scenarios exist only in the
  synthetic fixtures, labelled as such.

## Gate results (evidence/price-flags/gate-final.txt)

- `ruff check` repo-wide: **All checks passed**.
- `ruff format --check .` repo-wide: **93 files already formatted**.
- Full pytest suite (private `--basetemp`): **346 passed**, exit 0 — twice in a
  row (stability re-run 346 passed).
- Exact lane-check command (`ruff check && pytest -q` with the three known
  baseline deselections): **343 passed, 3 deselected**, exit 0.
- My 30 tests: **30 passed** in isolation and within the full run (26 original + 2 future-row + 2 window tests).

### Note on the deselected baseline tests

The lane-check deselects three out-of-glob baseline tests
(`test_freshness_from_fold_runs`, `test_history_town_scope_matches_prices`,
`test_role_can_insert_into_users`). These are owned by other lanes / known
date-bomb family; during this lane they intermittently failed on leftover
scratch-DB state (a prior interrupted run's residue in `cjena_register_test`
and `cjena_api_test`), and cleared on a clean re-run. They are **not** my
files and were not edited. My own tests pass regardless.

## Acceptance criteria — status

1. Pure function, three verdicts, numbers shown — **done** (`FlagResult.numbers()` / `.explain()`).
2. Unit tests prove all three verdicts + falsification both ways — **done** (30 pass; 20 fail without logic; 2 future-row tests fail without P2 fix 1; 2 window tests fail without P2 fix 2).
3. No invented numbers — live demo quotes measured values via cjena_ro read-only — **done** (`live-demo-output.txt`).
4. ruff/format/ty/pytest green, private `--basetemp`, zero accidental skips — **done** (gate log above).

## Rollback

Pure additive module + tests; no endpoint wired, no live writes. Rollback =
revert the lane commit(s) on `lane/price-flags`; nothing in production depends
on it yet.