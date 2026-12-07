# basket-key-36 report — cjena-crawler#36 (S1)

**Issue:** bureksirovic-web/cjena-crawler#36 — when several retailer codes map
to one global product, basket endpoints overwrite the same (store_id, ean) key
without comparing rows; last row wins, so basket price depends on internal
code ordering (search advertises one price, basket charges another).

## Root cause

`service/routers/v2.py` built `price_index` twice with plain assignment:

- GET `/v2/basket/` (was line 1943–1947): `price_index[(store_id, ean)] = row`
- POST `/v2/basket/plan/` (was line 2527–2531): same overwrite for eff_price.

`_LATEST_PRICES_SQL` uses `DISTINCT ON (p.chain_product_id, p.store_id)`, so
one row per chain_product per store — but when two chain_products (retailer
codes of different products) resolve to the same EAN, both rows land on the
same `(store_id, ean)` key and the second one silently overwrites the first.
Row order comes from SQL, not price.

## Fix

New helper `_cheapest_price_rows(price_rows, ean_by_cp)` in `service/routers/v2.py`
(with a documenting comment). Deterministic rule, order-independent:

1. **Cheapest effective price wins** among rows sharing a `(store_id, ean)` key.
2. Rows with `NULL` eff_price rank last (kept only when no priced row exists).
3. Ties break on **lowest chain_product_id** (stable, not insertion order).

Both call sites now build `price_index` through the helper; the plan endpoint
keeps its `_f(row["eff_price"])` value shape via a dict comprehension over the
helper's rows. Response shapes, query parameters, and param semantics are
unchanged (additive logic only). `service/basket_opt.py` untouched (#40 lane
owns it).

## Tests — tests/test_basket_price_index_36.py (new, DB-free)

No cjena_api_test dependency:

- Helper-level: two retailer-code rows (chain_products 101/202) mapping to one
  EAN with different prices — cheapest wins in **both** insertion orders;
  tie-break is lowest chain_product_id regardless of order; NULL loses to any
  priced row; NULL kept when alone; no collisions across stores/EANs.
- Endpoint-level: `v2.basket()` called directly with `v2._v2db` monkeypatched
  by a scripted fake DB answering the five queries the endpoint makes. Asserts
  top-level and per-store/per-item key sets exactly (response shape unchanged)
  and that the charged price is 3.50 (the cheaper row) in both row orders —
  the exact bug: last-wins would charge 4.00 half the time.

Test-hygiene note: the file imports `service.routers.v2` lazily via
`_load_v2()` because v2 builds its rate limiter from settings at import time;
a collection-time import pins the limiter at 120/min and makes later
DB-backed tests trip 429s (reproduced: 44 failures; fixed: pair and full
suite green). `_load_v2()` raises the limit to conftest's value first, so the
guard holds even when this file runs first.

## Acceptance check (quoted)

Command: `cd /home/tomi/worktrees/cjena-crawler/basket-key-36 && uv run --frozen ruff check && uv run --frozen pytest -q -o addopts=`

```
All checks passed!
...
740 passed, 5 skipped, 17 warnings in 66.86s (0:01:06)
```

Full output: evidence/basket-key-36/acceptance.txt. Baseline before the fix
(same command, changes stashed): 734 passed / 5 skipped without this file's
tests; the 6 new tests bring the total to 740.

## Owned files committed

- service/routers/v2.py (fix)
- tests/test_basket_price_index_36.py (new tests)
- basket-key-36-report.md
- evidence/basket-key-36/acceptance.txt

Hard exclusions untouched: service/price_flags.py, crawler/store/konzum.py,
.github/workflows/ci.yml, tests/conftest.py, service/db/import.py,
common/barcodes.py, service/basket_opt.py, and the other lanes' test files.

## Data clearance

Public code only. Demo services :3210/:8123 untouched; :8123 not restarted.
No live DB writes — tests are DB-free (endpoint test uses a fake pool).