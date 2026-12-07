# qty-validate-40 report — basket quantity validation BEFORE summing (issue #40, F09/S2)

## Issue

bureksirovic-web/cjena-crawler#40 (audit-frontier 2026-12-07, F09, S2, found by sol,
W1 CONFIRMED): "Basket quantities are summed BEFORE validation: raw quantities are
added together, only the merged value is checked, and no upper bound is set — an
invalid individual quantity disappears into a valid-looking sum." Cited:
`service/routers/v2.py:2194` (the duplicate-EAN summation) + `service/basket_opt.py:421`
(the optimiser's merged-value check).

## Defect (pre-fix behaviour, `POST /v2/basket/plan/`)

The endpoint summed duplicate EANs first and let the optimiser validate only the
MERGED value (`_validate_basket`: int-only, `>= 1`, no upper bound). Consequences:

- `[{X, 0}, {X, 5}]` → merged 5 → **200**, the garbage 0-line vanished;
- `[{X, -3}, {X, 10}]` → merged 7 → **200**;
- `[{X, true}, {X, 1}]` → `True + 1 == 2` (an int!) → **200**;
- `[{X, 10**6}]` → no bound existed → **200**, unbounded qty.

## Fix (service/routers/v2.py only; basket_opt.py untouched)

Each line's qty is now validated BEFORE any summing, in the existing summation loop:

- non-int (incl. `bool`, `str`, `float`, `None`) → 400, message mirrors the
  optimiser's own wording (`quantity for ean <ean!r> must be an int, got <type>`);
- `qty < 1` → 400 (`must be >= 1`);
- `qty > MAX_BASKET_LINE_QTY` (new constant, 999) → 400 (`must be <= 999`) —
  the upper bound the issue said was missing. A clear 400 error was chosen over
  a silent clamp, per the seam contract "a malformed qty anywhere is a 400, never
  silently dropped" (endpoint docstring).

Genuine duplicates still sum (first occurrence kept untouched, no arithmetic);
the optimiser remains the final validator of merged values; response shape is
unchanged (all #40 keys additive-free, no new fields). Docstrings of
`BasketPlanItem` and `basket_plan` updated to state the new validation order.
`service/basket_opt.py` is owned by this lane but needed no change: its
merged-value validation is exactly what the issue cites as the ONLY check; the
fix belongs at the summation site.

## Tests (tests/test_basket_qty_40.py, 11 tests, DB-free/offline)

FakePool + lazy v2 import + monkeypatched limiter/get_v2_db — same pattern as
tests/test_api_basket_plan.py; no `cjena_api_test`, no :3210/:3211/:8123.

Falsification: the garbage-duplicate tests fail pre-fix (merged value looked
valid → 200) and pass post-fix (400 per line):

- zero/negative/bool/string/float/None qty lines rejected even when the sum
  would be valid;
- garbage line poisons the whole basket (valid sibling cannot launder it);
- absurd qty (10**6) and cap+1 (1000) rejected with the cap in the message;
  qty == 999 (cap boundary) passes;
- valid duplicates (2 + 3) still sum: 200, `recommendation "single"`,
  `single.total == 5.00` (5 units × €1.00) — response shape stable.

## Acceptance check (quoted output)

```
$ uv run --frozen ruff check
All checks passed!
$ uv run --frozen ruff format --check . 2>&1 | tail -1
142 files already formatted
$ uv run --frozen pytest tests/test_basket_qty_40.py -q -o addopts= 2>&1 | tail -2
11 passed, 1 warning in 0.41s
$ uv run --frozen pytest tests/ -q -o addopts= 2>&1 | tail -2
810 passed, 6 skipped, 17 warnings in 143.95s
```

Baseline note: one earlier full-suite run showed
`tests/test_robustness.py::test_ensure_schema_self_heals_a_stale_scratch_db`
FAILED — an order-dependent flake in an excluded file (merged #53, not touched
by this diff). It passes in isolation WITH and WITHOUT the diff (`git stash`
verified), and the re-run of the full suite is fully green (810 passed,
6 skipped; baseline ~797 passed / 6 skipped offline + this lane's 11).

Evidence: `evidence/qty-validate-40/acceptance.txt`.

## Owned files touched

- `service/routers/v2.py` (fix + docstrings)
- `tests/test_basket_qty_40.py` (new)
- `qty-validate-40-report.md`, `evidence/qty-validate-40/*`

No exclusions touched (.github/workflows/ci.yml, tests/conftest.py,
tests/_db_provision.py, test_v2_search_39.py, test_robustness.py, test_fold.py,
.gitleaks.toml, web/**, cjena_etl/** all untouched).