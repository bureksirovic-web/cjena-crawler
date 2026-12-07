# assert-44 report — boundary assertions made exact and failable (issue #44, F38/S2)

Lane: assert-44 · branch lane/assert-44 · worktree /home/tomi/worktrees/cjena-crawler/assert-44
Date: 2026-12-07

## Claim (verified)

Both cited assertions were real:

1. `tests/test_api_basket.py::test_basket_bounds_and_validation` asserted
   `r.status_code in (200, 400)` for an exactly-50-item basket — it passed
   whether the API accepted at-limit requests or wrongly rejected them. (The
   51-item case was already exact at 400, but its detail check was only
   `"50" in detail`.)
2. `tests/test_basket_threshold.py::test_three_store_scan_cap_is_reported_not_crashed`
   asserted `res.recommendation in {"single", "pair"}` — true for either
   outcome of the optimiser under test.

## Contract established from the code (read-only)

- `service/routers/v2.py:131` — `MAX_BASKET_ITEMS = 50`. The basket endpoint
  rejects only `len(ean_list) > 50` with HTTP 400 and detail exactly
  `"Basket is limited to 50 items"`; the check runs BEFORE any DB access
  (v2.py:1877-1884, town resolution happens after). Exactly 50 items is
  accepted: the endpoint returns 200 with `items_requested: 50`, all synthetic
  EANs in `unknown_eans`, every store `complete: false` / `total: null`,
  `ranking: []`, `cheapest: null`.
- `service/basket_opt.py` — recommendation logic at lines 956-1104. For the
  scan-cap fixture (stores A-D each carrying only `x` at €1/€2/€3/€4,
  `max_triple_stores=2`): best single is A at €1.00; the best pair (A+B) also
  totals €1.00, so `saving_vs_single = €0.00`; threshold is
  `max(€2.00, 5% × €1.00) = €2.00`; a zero saving never clears it ("never
  claim a zero saving", line 977); the triple is capped out (`three_store is
  None`). Verified by direct execution: `recommendation == "single"`,
  `pair.total == 1.00`, `pair.saving_vs_single == 0.00`,
  `min_saving_required_eur == 2.00`.

## Changes (owned files only)

### tests/test_api_basket.py

- Over-limit (51 items): exact `status_code == 400` and exact detail
  `"Basket is limited to 50 items"` (was `"50" in detail`).
- At-limit (exactly 50 items): exact `status_code == 200` (was
  `in (200, 400)`) plus exact payload: `items_requested == 50`,
  `unknown_eans == <the 50 sent EANs>`, all stores incomplete with
  `total is None`, `ranking == []`, `cheapest is None`.
- NEW `test_basket_boundary_offline_fake_db`: offline companion that fakes
  the v2 pool (`monkeypatch` on `service.routers.v2._v2db`) and mounts the
  router on a bare FastAPI app (same `/v2` prefix as `service.main`). It
  proves, without any database: (a) 51 items → 400 with the exact detail and
  ZERO DB queries recorded (rejection happens before DB access); (b) exactly
  50 items → 200 with the exact honest payload (items_requested, unknown_eans
  equality, one fake store incomplete with missing_count 50, total null,
  empty ranking, cheapest null). This makes the fix provable offline even
  though the DB-backed tests skip without a seeded DB.

### tests/test_basket_threshold.py

- Scan-cap test: `assert res.recommendation == "single"` (exact), plus exact
  supporting values `single.total == 1.00`, `pair.total == 1.00`,
  `pair.saving_vs_single == 0.00`, `min_saving_required_eur == 2.00`, with a
  comment deriving each value from the fixture and the basket_opt rule.

## Failability proof (mutate → observe failure → revert)

Each mutation was applied to the READ-ONLY code under test, the tests run,
and the file reverted with `git checkout --` afterwards (working tree shows
only the two owned test files modified).

| # | Mutation to code under test | Test | Observed failure |
|---|---|---|---|
| A | `MAX_BASKET_ITEMS = 50` → `60` in v2.py | `test_basket_bounds_and_validation`, `test_basket_boundary_offline_fake_db` | `assert 200 == 400` (51-item request wrongly accepted) — both FAILED |
| B | `MAX_BASKET_ITEMS = 50` → `49` in v2.py | `test_basket_bounds_and_validation` | `AssertionError: assert 'Basket is li...d to 49 items' == 'Basket is li...d to 50 items'` — FAILED (also proves the exact-detail check; the at-limit 200 check fails too, as shown in run A/B logs) |
| C | `recommendation = "single"` → `"pair"` in basket_opt.py (the branch the fixture exercises) | `test_three_store_scan_cap_is_reported_not_crashed` | `AssertionError: assert 'pair' == 'single'` — FAILED (the old `in {"single","pair"}` would have passed) |
| D | limit check moved AFTER `_resolve_town` in v2.py | `test_basket_boundary_offline_fake_db` | `assert [('<town query>', ...)] == []` — FAILED ("over-limit basket must be rejected before DB access") |

Note on mutation C's first attempt: flipping only the pair-saving comparison
(`> 0` → `>= 0`) in basket_opt left the test passing, because in this fixture
the pair is `trustworthy=False` (coverage too thin), so that branch is not
executed — the mutation was retargeted at the `recommendation = "single"`
branch that actually runs. Recorded here because it shows the exact
assertion pins the value the fixture really exercises.

## Acceptance check (from worktree root)

```
uv run --frozen ruff check          -> All checks passed! (exit 0)
uv run --frozen pytest -q -o addopts=  -> 734 passed, 5 skipped (exit 0)
```

Full outputs saved to `evidence/assert-44/ruff.txt` and
`evidence/assert-44/pytest.txt`. Before the fix the two files contributed
20 passed; after, 21 passed (one new offline companion test). The DB was
available in this session, so the DB-backed tests ran (not skipped); the 5
skips elsewhere are pre-existing.

## Data clearance

Public code only — no client/personal data. Live API (:8123), :3210, and all
services untouched; tests use the seeded read-only test DB via the repo's own
conftest, or (new companion test) no DB at all.

## Blockers

None. Post-lane-done addendum (board correction): after `lane-done` creates
the PR, its title/body says "Fixes bureksirovic-web/cjena-hr#44", but issue
#44 lives in bureksirovic-web/cjena-crawler (this repo). Correction step:
`gh pr edit <N> -R bureksirovic-web/cjena-crawler --body "<new body>"` with
first line "Fixes bureksirovic-web/cjena-crawler#44" followed by the rest of
the original body (precedent: crawler PR #46). Executed after lane-done;
result recorded in the lane's final message.