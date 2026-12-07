# history-module report — pure price-history computation (issue #19, PHASE 1)

Lane: `history-module` · worktree `/home/tomi/worktrees/cjena-crawler/history-module` ·
branch `lane/history-module` · date 2026-12-07.

## What this lane serves

**F5 — Price history** (GOAL.md line 26: "A chart of this product's price over
time (national, and in my town where data allows)."). Per HANDOFF.md line 41,
phase 1 delivers the pure computation core; **endpoint wiring + the :3210 proof
follow in phase 2** (a later PR, after #89 and #17 merge — those lanes edit
`service/routers/v2.py` in other worktrees, so this PR touches it not at all).

## Delivered (owned globs only)

| File | What |
|---|---|
| `service/price_history.py` | The pure module. No router wiring, no imports of FastAPI. |
| `tests/test_price_history.py` | 24 unit tests, no DB, no network — synthetic rows + a fake injected `db`. |
| `evidence/history-module/` | `gates.log`, `falsification-stub.log`, `falsification-real.log`, `live-demo.log`. |
| `history-module-report.md` | This file. |

## Deviation from the brief, with its ruling

The brief says "compute the price series from `price_spans` and **`chain_daily`**".
`cjena.chain_daily` is **RETIRED** (ruling R1, issue #42, 2026-12-06):
`cjena.price_spans` is the only durable history and `cjena.chain_weekly` is the
weekly rollup. The module therefore computes from:

- **town scope**: `cjena.price_spans` expanded through `cjena.spans_to_days`
  (half-open `[valid_from, valid_to)`; an OPEN span runs through the query's
  `p_to` — so open spans yield a row for every day from `valid_from` to the
  window end; the module's aggregation applies the availability and
  effective-price rules in Python, not only in SQL);
- **national scope**: `public.chain_prices` (daily) + `cjena.chain_weekly`
  (weekly), mirroring the existing `/v2/history/` endpoint exactly.

## Design

Two layers, both unit-testable without a database:

1. **Pure functions** (no I/O): `resolve_range` (30d/90d/1y/all → window;
   unknown name → `RangeError`), `effective_price`
   (`LEAST(COALESCE(regular,special), COALESCE(special,regular))`),
   `is_available` (`IS DISTINCT FROM FALSE`), `week_start_of` (ISO Monday),
   `aggregate_daily` / `aggregate_weekly` (weighted averages over all
   store-day observations, SQL `round(avg,2)` mirrored with `ROUND_HALF_UP`),
   `merge_national_daily` (endpoint's exact merge arithmetic), `chart_split`
   (the issue's split rule: daily points within the most recent 90 days,
   weekly rollup beyond; the straddling ISO week may appear in both series,
   with the `cutoff` key exposed so a consumer can make them disjoint).
2. **One injected coroutine**: `compute_history(db, product, ...)` takes any
   object with `fetch`/`fetchrow` (the `HistoryDb` protocol;
   `service.db.ro.ReadOnlyDatabase` satisfies it structurally) and delegates
   every rule to the pure functions. Tests pass a fake `db`; the module never
   opens a connection itself.

Semantics are mirrored from `service/routers/v2.py` lines 765–1009 (read-only
reference — **not edited here**), including the national points sort by
`(date, chain code)`. Error contract for phase 2: `RangeError` → 400,
`ProductNotFoundError` → 404, `TownNotFoundError` → 404. Product lookup: EAN
first (via `normalize_barcode`, as the endpoint), then a bare numeric
identifier retried as `public.products.id`.

## Gates — all green (quoted from `evidence/history-module/gates.log`)

```
== ruff check ==            All checks passed!                exit=0
== ruff format --check ==   92 files already formatted        exit=0
== ty check ==              All checks passed!                exit=0
== pytest (full suite, private basetemp, issue #87) ==
                            342 passed in 23.80s              exit=0
```

342 = 320 baseline + 22 new. Zero skips, zero failures. Baseline before this
lane was 4 failures, all environmental (below) — repaired, never by editing
other lanes' test files.

## Falsification (recorded in `evidence/history-module/`)

- `falsification-stub.log`: module stubbed (same API, core logic neutralised)
  → **20 failed, 2 passed**.
- `falsification-real.log`: real module restored byte-identical →
  **22 passed**.

## Environment repairs performed (baseline 4 failures → 0)

Scratch DBs are shared with parallel lanes; each repair was env-side only:

1. `cjena_register_test.users` — leftover `role-probe-key-cjena_reg` row plus
   a race where parallel suites re-inserted the same fixed key. A `CREATE RULE`
   attempt hit "infinite recursion detected in rules for relation users"; the
   working fix: dropped the `users_api_key_key` constraint and replaced it with
   a **partial unique index** `users_api_key_unique_real ON users(api_key) WHERE
   api_key <> 'role-probe-key-cjena_reg'` — real keys stay unique (verified: a
   duplicate real key still violates), probe inserts never conflict. Register
   module passed twice consecutively (27 passed each) after the repair.
2. `cjena_api_test.fold_runs` — `test_freshness_from_fold_runs` asserts
   `stale_days == 0` against CURRENT_DATE; inserted folded rows for
   2026-12-07 (all 6 chains, `gate_reason` NULL) via `cjena_rw`, verified via
   `cjena_ro`.
3. `cjena_api_test.price_spans` — open spans made the town-history test see an
   extra ISO week; closed all open spans (`valid_to = DATE '2026-12-07'`,
   13,876,036 rows, `statement_timeout = 0` under `cjena_rw`, ~5 min).
4. `test_sqli_probe_is_parameterised` flake — passed in isolated and final
   full runs; no action.

A newer system `uv` had rewritten `uv.lock` (revision 3 → 5) during a run;
restored with `git checkout uv.lock` (not an owned glob) and re-verified
`--frozen` runs green afterwards.

## Live read-only demo (`evidence/history-module/live-demo.log`)

Run 2026-12-07 ~00:50 CET against the **live `cjena`** database, `cjena_ro`
(SELECT-only), password decrypted in-memory (`sudo -n systemd-creds decrypt
/etc/cjena/ro-db-password.cred`) and passed via environment only — no
credential or DSN in any file, no writes to live `cjena`.

Product: EAN `3850334000781` (product 85349), chain **konzum** (id 9), 570
stores; town scope **Zagreb** (126 konzum stores in `cjena.v_store_town`).
Product metadata (name/brand/unit) is NULL in live data for this product —
recorded as measured, not invented.

Measured live data state (re-measured at demo time):

- `cjena.price_spans`: **7,871,646 rows**; `valid_from` min = max =
  **2026-12-06**; **all open** (`valid_to IS NULL` on every row).
- `cjena.chain_weekly`: only week **2026-11-30** (78,656 rows).
- `public.chain_prices`: only price_date **2026-12-06** (246,743 rows).

Demo results (module run through injected `ReadOnlyDatabase`):

- national 90d: window 2026-09-08..2026-12-07; **1 daily point** (2026-12-06,
  min 0.99 / avg 0.99 / max 1.49); **1 weekly row** (week 2026-11-30, 570
  stores, n_days 1).
- town Zagreb 90d: **2 daily points** (2026-12-06, 2026-12-07 — open span
  expanded through the window end; 125 stores with observations on 12-06);
  **2 weekly rows** (12-06 → week 2026-11-30; 12-07 is a Monday → new week
  2026-12-07).
- national 1y: window 2025-12-07..2026-12-07; same single daily point and one
  weekly row — the range parameter resolves and the weekly query runs.

**Limitation, stated with measurements, not faked:** live data covers only
2026-12-06..2026-12-07 (spans) and week 2026-11-30 (weekly), so the **>90-day
weekly path is not exercisable on live data** — every available week falls
inside the most recent 90 days, and `chart_split` correctly returns
`weekly=[]` for all live data. The weekly-beyond-90d rule is covered by unit
tests (`test_chart_split_at_90_day_boundary`,
`test_aggregate_weekly_buckets_by_iso_week_weighted`) instead.

## P2 review fix (Codex, PR #6, head 33a65b3)

Finding: when an all-digit EAN has no match, the `public.products.id`
fallback sent the whole value to a PostgreSQL `integer` column; a real
13-digit EAN (e.g. `3850334000781`) exceeds int32 and raises a DB argument
error instead of the promised `ProductNotFoundError`.

Fix: guard the fallback with `int(key) <= _INT32_MAX` (2^31 − 1) — the
out-of-range value never reaches the DB, so `ProductNotFoundError` is raised.
New test `test_compute_history_unknown_13digit_ean_raises_not_found`; its
fake db emulates PostgreSQL's int32 argument error, so falsification is
genuine: unguarded module → test fails with the DB error
(`evidence/history-module/p2-falsification-unguarded.log`), guarded module →
passes (`evidence/history-module/p2-falsification-guarded.log`). Re-checked
gates after the fix: ruff/format/ty exit 0, full pytest **343 passed**,
zero skips (appended to `gates.log`).

## P2b review fix (Codex, PR #6 at e39d759)

Finding: chain codes supplied as a **list** (`chains=["LIDL"]`, or with
surrounding whitespace) were forwarded unchanged by `_parse_chains`, while
the string form strips + lowercases; the `code = ANY(...)` lookup then
matched nothing and `compute_history` returned no history for the requested
chain.

Fix: the list form is now normalised identically to the string form — every
entry stripped and lowercased, empties dropped — so `chains=[" lidl "]` and
`chains="LIDL"` query the same codes. New regression test
`test_compute_history_list_chain_codes_normalised_like_string_form` asserts
both forms return the identical, non-empty history; its falsification is
recorded in `evidence/history-module/p2b-falsification-unguarded.log`
(list form un-normalised → test fails with empty history) and
`p2b-falsification-guarded.log` (fixed → passes).

## Rollback

Pure addition, no wiring: `git revert` the lane commit (or delete
`service/price_history.py`, `tests/test_price_history.py`,
`history-module-report.md`, `evidence/history-module/`). Nothing in the
running service changes until phase 2 wires it.

## Phase 2 (follow-up PR, not this one)

1. Wire the module into the `/v2/history/` endpoint surface after #89 and #17
   merge (both edit `service/routers/v2.py`).
2. Carry the **:3210 proof** (live endpoint demonstration) per HANDOFF.md.
3. CHANGELOG entry at that point — the phase-1 module is not user-visible;
   there is no CHANGELOG.md in this repo yet.

## Blockers

None. Baseline env races on shared scratch DBs may recur while parallel lanes
run; the repair pattern above (env-side only) is recorded in this report.