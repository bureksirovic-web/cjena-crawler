# v2-avail-34 — cjena-crawler #34: unavailable product revived its older available price

Lane `v2-avail-34`, branch `lane/v2-avail-34`. Issue: bureksirovic-web/cjena-crawler#34
(F01, S1, audit-frontier 2026-12-07, W1 CONFIRMED).

## Claim (verified before fixing)

The serving query `_LATEST_PRICES_SQL` in `service/routers/v2.py` filtered
`available` in its WHERE clause **before** `DISTINCT ON (chain_product_id, store_id)`
picked the latest row. A product whose newest row says `available = FALSE` could
therefore fall back to an **older** available row: search/basket quoted the
obsolete price and counted that store as complete.

Mechanically reproduced against the seeded `cjena_api_test` DB (read-only,
synthetic rows injected via a VALUES CTE — see `evidence/v2-avail-34/before-after.out`):

- OLD query: store 10 (latest row 12-06 unavailable) **revived** the 12-05 row @2.99.
- NEW query: store 10 correctly **excluded**; store 20 (available) kept.

## What changed

**`service/routers/v2.py`** — `_LATEST_PRICES_SQL` restructured into a
two-level query (one file, one SQL constant; no caller signature changed):

1. The **inner** query is unchanged except the availability predicate is
   removed: `DISTINCT ON (p.chain_product_id, p.store_id) ... ORDER BY
   p.chain_product_id, p.store_id, p.price_date DESC` now always picks the
   true latest row per (chain_product_id, store_id), and additionally
   exports `p.available` inside the subquery.
2. The **outer** query drops a row only if that **latest** row says
   `available IS DISTINCT FROM FALSE`, gated by the same `$4::bool`
   (include_unavailable) flag as before. Parameter numbering ($1..$4) and
   the returned row shape are unchanged, so every caller
   (`_latest_prices` → search/product detail/basket/plan paths) keeps
   identical semantics; `include_unavailable=True` still returns the latest
   row whatever its availability.

The audit's second citation ("inside `async def _latest_prices`") is the same
constant: `_latest_prices` formats `_LATEST_PRICES_SQL`; there is exactly one
availability predicate of this form in the serving path. `_HISTORY_PRICES_SQL`
(line ~766, the akcija fake-discount history window) keeps its per-row
availability filter deliberately — it aggregates every observation in a
window, not a latest-row pick, and the code comment documents that intent.
The town-chart `days_cte` filter (line ~1599) likewise filters daily
observations, not latest rows; left untouched.

## Why this order is correct

`prices` has `UNIQUE (chain_product_id, store_id, price_date)` (verified on
cjena_api_test via pg_constraint), so "latest row per group" is deterministic;
`price_date DESC` ordering is untouched. `IS DISTINCT FROM FALSE` preserves
the NULL-means-available semantics of the original predicate exactly.

## Tests — `tests/test_avail_unavailable.py` (new, 13 tests)

Three layers, first two need **no database**:

1. **SQL-structure (offline):** capture the exact SQL string `_latest_prices`
   builds and assert (a) exactly one availability predicate, now outside the
   DISTINCT ON subquery and after its ORDER BY; (b) the inner WHERE carries no
   availability filter any more; (c) DISTINCT ON / ORDER BY / $1..$4 bindings
   unchanged; (d) runtime capture via a recording fake DB shows the
   include_unavailable flag is passed as the 4th argument and the SQL equals
   the module constant.
2. **Plain-dict semantics (offline):** a reference model of the fixed
   selection run against the issue scenarios: unavailable-latest-row
   excluded (older 2.99 does NOT revive), `include_unavailable=True` keeps
   the latest row, latest-available-over-older-unavailable works, NULL
   available counts as available, availability is per-store not per-product.
3. **DB-backed (skip when no `cjena_api_test` DSN):** the real `_latest_prices`
   against the seeded test DB — (a) equivalence with an explicitly written
   latest-row-wins probe query; (b) the exact SQL string run against
   synthetic multi-day rows injected read-only via a CTE (the seed slice
   holds a single price_date, so the revival scenario cannot exist in it);
   (c) real-data check that groups whose latest row is unavailable are
   excluded by default and present with the flag, and the flag only adds.

Offline proof (DB blocked by a failing `sudo` on PATH): `10 passed, 3 skipped`.
With the seeded DB present: `13 passed`.

## Proof commands and outputs

```
$ uv sync --frozen                      # setup, frozen lock
$ uv run --frozen ruff check            # All checks passed!
$ uv run --frozen pytest -q -o addopts= # 746 passed, 5 skipped (full suite)
$ uv run --frozen pytest -q -o addopts= tests/test_avail_unavailable.py
                                        # 13 passed (DB present)
$ env -u CJENA_V2_TEST_DSN PATH=/tmp/nodb-bin:$PATH uv run --frozen \
    pytest -q -o addopts= tests/test_avail_unavailable.py
                                        # 10 passed, 3 skipped (DB absent)
$ uv run --frozen ty check              # All checks passed! (pre-commit hook)
```

Full outputs: `evidence/v2-avail-34/acceptance.out`,
`evidence/v2-avail-34/before-after.sql` + `before-after.out` (the OLD-vs-NEW
demonstration quoted above).

## Data clearance

Public code and the seeded public-price test slice only (cjena_api_test,
read-only role `cjena_ro`); no client or personal data. Live API (:8123),
:3210 and any service restart untouched.

## Rollback

`git revert` of the single commit on this lane, or `git checkout main --
service/routers/v2.py` — the change is one SQL constant plus a new test file;
no schema, config or deployment change.

## Post-lane-done addendum (board correction)

`lane-done` titles the PR "Fixes bureksirovic-web/cjena-hr#34", but issue #34
lives in **cjena-crawler** (this repo), not cjena-hr (cjena-hr#34 is a different
issue). Per the lead's addendum and the precedent of crawler PR #46, the PR body
was corrected after lane-done ran:

```
$ gh pr edit 49 -R bureksirovic-web/cjena-crawler --body "Fixes bureksirovic-web/cjena-crawler#34 ..."
```

The first line of PR #49's body is now `Fixes bureksirovic-web/cjena-crawler#34`,
followed by the original body unchanged. Verified:

```
$ gh pr view 49 -R bureksirovic-web/cjena-crawler --json body -q .body | head -1
Fixes bureksirovic-web/cjena-crawler#34
```

## Done-checklist notes

- Acceptance criteria (issue #34 fix + offline tests): proven above.
- Rollback: named above.
- No CHANGELOG/wiki change needed (query-level fix, no port/unit/path/rule
  change).