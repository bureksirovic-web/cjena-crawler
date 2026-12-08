# basket-dedup-113 — GET /v2/basket/ store_id dedup (cjena-crawler#113)

Lane: `basket-dedup-113` · branch `lane/basket-dedup-113` from `main` (b12bccb) · worktree
`/home/tomi/worktrees/cjena-crawler/basket-dedup-113` · date 2026-12-08.

## What

`GET /v2/basket/` built `store_rows` straight from the `cjena.store_town` join and never
deduplicated by `store_id`, while `POST /v2/basket/plan/` already collapses duplicate
mapping rows with a `seen_store_ids` set (service/routers/v2.py, the loop commented
"the duplicate rows are identical in every field read here", data-level duplicate filed
as cjena-crawler#10). API callers could therefore receive the same store twice in
`stores`/`ranking` from the GET endpoint (real data: Zagreb maps tommy:10142 twice —
"tommy:10142" and "tommy:10142#2" — both resolving to public.stores.id 701).

## Fix (what/where)

`service/routers/v2.py`, GET `/basket/` handler only (+16 lines, one hunk, right after
`store_rows = [dict(r) for r in store_rows]` and before the cjena-hr#607 radius fallback):
the identical `seen_store_ids` dedup used by POST `/basket/plan/` — first row wins,
duplicate rows are identical in every field read here. Commented with the cjena-crawler#113
and #10 pointers. Nothing else touched; no reformatting; no other endpoint changed. The
radius fallback (`_radius_widen_stores`) queries `public.stores` directly (one row per
store, no mapping join), so it cannot produce duplicates and needed no change.

Diff: `evidence/basket-dedup-113/v2-diff.patch`.

## Regression test

`tests/test_basket_dedup_113.py` (NEW file — cannot conflict with other lanes' test
edits). Mirrors the repo's existing offline DB-backed router-test pattern exactly
(the in-memory `FakePool` + `api` fixture of tests/test_api_basket_plan.py /
tests/test_nullprice609.py; no new harness invented):

1. `test_duplicate_store_row_appears_once_in_stores_and_ranking` — a town whose
   store_town mapping carries a duplicate store row (store_id 701 twice, mirroring the
   real tommy:10142 data) returns that store exactly once in `stores` and `ranking`; a
   distinct second store is untouched; the deduped store is complete, ranked with its
   real total and `cheapest`.
2. `test_town_mapped_only_to_duplicate_rows_returns_single_store` — extreme case: every
   mapping row resolves to the same store → exactly one store row in `stores`/`ranking`.

## Verification

Commands run from the worktree with `uv run --frozen` (see lock note below).

| Check | Command | Result |
|---|---|---|
| New tests, WITH fix | `uv run --frozen pytest tests/test_basket_dedup_113.py -v` | **2 passed** (evidence/new-test-with-fix.txt) |
| Falsification, WITHOUT fix (fix stashed) | same | **2 failed** — duplicate store listed twice (evidence/new-test-without-fix.txt) |
| Existing basket-related suite, WITH fix | 16 basket/v2 files incl. test_api_basket.py, test_api_basket_plan.py, test_storetype562.py, test_nullprice609.py, test_storeless607.py, test_alias602.py, test_v2_public.py, test_threat_controls.py | 179 passed, 4 skipped, 9 failed (evidence/existing-basket-tests.txt) |
| Same batch WITHOUT fix (main baseline) | same command, fix stashed | **identical** 9 failed / 179 passed / 4 skipped (evidence/existing-basket-tests-main-baseline.txt) |
| DB-backed files alone, WITH fix | `uv run --frozen pytest tests/test_v2_public.py tests/test_threat_controls.py -q` | **29 passed** (evidence/db-tests-alone-with-fix.txt) |

### The 9 batch failures are pre-existing, not from this diff

They reproduce identically with the fix stashed (main baseline evidence above). Cause:
the router-level rate limiter (`_limiter`, module-level) accumulates hits across a long
pytest session, so late DB-backed tests answer `429` where they expect `400`
(`assert 429 == 400` in test_threat_controls.py::test_history_range_is_capped; the other
8 are the same 429 bleed / ordering interference). Run alone, all 29 pass with the fix.
Not in scope for this lane (diff is 16 localized lines in GET /basket/ only); flagged
here so the orchestrator can file it if not already tracked.

### The 4 skips are pre-existing data conditions

tests/test_plan_radius_130.py:440 — gornji-bogicevci/arapovac/apsevci/begluci: "no
geocoded stores within 30 km in the test DB (cjena_api_test's slice has no earth_point
rows)". Identical with and without the fix.

### uv.lock note (issue #109 territory)

Plain `uv run` re-locked the stale `uv.lock` on first use (418 added lines; issue #109
stale-lock). Per lane rules the lock was NOT regenerated in this lane: `uv.lock` was
restored with `git checkout -- uv.lock` and every command above used `uv run --frozen`
(which works fine here — `uv sync --frozen` and frozen pytest runs are green). The
committed tree contains no uv.lock change.

## Files committed (lane-owned only)

- `service/routers/v2.py` — the +16-line dedup hunk (GET /basket/ only)
- `tests/test_basket_dedup_113.py` — new regression test file
- `basket-dedup-113-report.md` — this report
- `evidence/basket-dedup-113/*` — diff + all test outputs above

## Rollback

`git revert` the lane commit on main, or re-deploy the previous release tag; the change
is additive behavior (duplicate rows collapse) with no schema or config surface.

## Not done (by design)

- Data-level cleanup of the duplicate store_town mapping rows: tracked separately
  (cjena-crawler#10).
- Merge: left to the orchestrator (lane-done opens the PR; PR body repo reference fixed
  to `Fixes bureksirovic-web/cjena-crawler#113` per lane step 8).