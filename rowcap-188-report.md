# rowcap-188 — row cap + pagination on public store-list endpoints

Issue: bureksirovic-web/cjena-hr#188 (S2) — "a large town with several chains
can produce hundreds of thousands of rows per request on the public
store/price endpoints. There is no pagination and no row cap… Proposed fix:
add a default LIMIT + pagination (or cursor) to the store/price list
endpoints; add a load test at realistic town sizes; document the cap in the
API docs."

Lane: `lane/rowcap-188`, worktree `/home/tomi/worktrees/cjena-crawler/rowcap-188`,
base `521b32e`. Owned files: `service/routers/v2.py` (store/price list
endpoints only), `tests/test_rowcap*.py`, this report,
`evidence/rowcap-188/*`.

## What changed (additive, backward-compatible)

Both public store-list endpoints already had a `LIMIT` (default 200,
`le=MAX_STORES_PER_TOWN`), so the "no cap" exposure was silent truncation:
a client could not see that rows were cut, nor page past the first page.
The change makes the cap explicit and pagination real, without altering any
pre-existing response key or row value:

1. **Hard row cap** `MAX_STORES_PER_TOWN` 500 → **2000**
   (`service/routers/v2.py:139`). 2000 is generously above the largest town
   in the live DB (Zagreb: 713 mapped stores / 702 joined rows, measured
   2026-12-07 via `cjena.store_town`), so **no current town truncates even
   at the maximum limit**; one request can never return more than 2000 rows.
   `limit` > 2000 → 422 before any SQL runs.
2. **`offset` query param** (`ge=0`) on both endpoints — page beyond the
   first `limit` rows.
3. **Additive response keys** (following the #130 precedent for additive
   keys on `/v2/stores/`):
   - `/v2/stores/`: `offset`, `has_more`, `total` (new); `count` keeps its
     existing page-length semantics.
   - `/v2/towns/{slug}/stores/`: `count`, `limit`, `offset`, `has_more`,
     `total` (all new; previously the response had only `town`,
     `town_name`, `stores`).
   `total`/`has_more` are computed with `count(*) OVER ()` **inside the
   existing page query** (window count over the full row space, before
   LIMIT/OFFSET) — no extra round-trip, exact for any offset, and the
   query-count invariants asserted by `tests/test_stores_radius_181.py`
   and `tests/test_api_basket_plan.py` (files not owned by this lane) stay
   satisfied.
4. **Docs**: cap + pagination documented in both endpoint docstrings and in
   the OpenAPI schema (`limit`/`offset` Query descriptions; verified in
   `evidence/rowcap-188/openapi-cap-docs.txt` and `after-openapi.json`).
   The `/v2/products/list/` endpoint already keyset-paginates
   (`cursor`/`limit ≤ 1000`, `has_more`, `next_cursor`) — scope-checked,
   unchanged.

Untouched (byte-identical regions verified by `git diff` hunk review):
search ranking code, `/v2/basket/plan/`, `/v2/products/{ean}/`,
`/v2/history/`, and the #130/#181 town_radius fallback **gate logic** in
`/v2/stores/` (only the fallback page SQL gained `OFFSET $6`, a no-op at
the default offset=0; the gate itself — `town_has_mapping` handling — is
unchanged).

## Demo preservation (demo is THIS AFTERNOON)

Demo towns: Virovitica (31 mapped stores) and Zagreb (713 mapped; the
deployed default limit returns 200). The default `limit` stays **200**, so
demo-town row sets are unchanged; only additive pagination keys appear.

Method: baselines captured from the deployed `:8123` **before** the change
(`evidence/rowcap-188/baseline/`, `capture-log.txt`); post-change captures
from a temp server running the **new code** on `:8130` against the **live
cjena DB** (`evidence/rowcap-188/after/`). The deployed `:8123` was never
restarted. Comparison script output:
`evidence/rowcap-188/demo-preservation-diff.txt`:

```
basketplan-virovitica.json: OK   search-*.json: OK   product-*.json: OK
stores-virovitica.json: OK   added_keys=['has_more','offset','total']
stores-zagreb.json: OK      added_keys=['has_more','offset','total']
towns-virovitica-stores.json: OK  added_keys=['count','has_more','limit','offset','total']
towns-zagreb-stores.json: OK      (same additive keys)
VERDICT: DEMO PRESERVED — all pre-existing keys and rows identical;
only additive pagination keys added
```

Every pre-existing key (`town`, `town_name`, `radius_km`, `count`, `limit`,
`stores`, `source`, `radius_applied_km`) and every row value is identical
before/after for `?town=virovitica` and `?town=zagreb` on `/v2/stores/`,
and for both demo basket-plan POSTs, three search queries, and two product
details. Zagreb is never truncated at the cap: `limit=2000` returns all 702
joined rows (load test below); at the unchanged default 200 it returns the
same 200 rows as before.

## Load test at realistic town sizes

`evidence/rowcap-188/loadtest.py` (run: `uv run --frozen python
evidence/rowcap-188/loadtest.py` against the temp server `:8130`, live DB;
output archived in `loadtest-output.txt`). Towns: the 8 largest in the live
DB (zagreb 713, split 167, rijeka 132, osijek 117, zadar 96, sisak 88,
pula 83, slavonski-brod 79) + demo town virovitica (31).

Results (16 concurrent requests per scenario):

```
cap: limit=2000 -> 200; limit=2001 -> 422
coverage: zagreb paginated in 15 pages, 702 rows returned,
          endpoint total=702, independent SQL rows=702  (multiset-equal)
town              scenario        p50 ms   p95 ms   max ms   rows
zagreb            default(200)      29.5     34.5     36.1    200
zagreb            cap(2000)         44.2     76.0     82.4    702
split             default(200)      27.1     33.5     35.9    163
... (all towns: p50 14-27 ms, p95 <= 76 ms, max <= 83 ms)
virovitica        default(200)      18.8     25.5     25.7     31
VERDICT: PASS
```

- **Bound**: every response ≤ `limit` rows; 2001 → 422.
- **Coverage**: full pagination of the largest town returns a multiset
  identical to an independent SQL count of the same join (702 = 702; the
  one duplicate pair `tommy/10142` is a legitimate duplicate mapping row,
  not a pagination artifact).
- **Latency**: worst case (Zagreb at the 2000 cap, 702 rows) p95 = 76 ms,
  max = 83 ms — far inside the pool statement_timeout.

## Acceptance criteria — proof commands

1. **Demo preservation** — `python3` diff of `evidence/rowcap-188/baseline/`
   vs `evidence/rowcap-188/after/` (script inlined in the diff output;
   result file `demo-preservation-diff.txt`): all pre-existing keys and rows
   identical; only additive keys added. ✓
2. **Cap bounds a request** — `curl "http://127.0.0.1:8130/v2/stores/?town=zagreb&limit=2001"`
   → 422 (`Input should be less than or equal to 2000`); `limit=2000` →
   200 with 702 rows. Also `tests/test_rowcap188.py::test_cap_constant_is_2000`,
   `test_cap_and_offset_validation`, `test_live_cap_accepts_documented_maximum`. ✓
3. **Pagination works (subset + has_more/total)** —
   `tests/test_rowcap188.py::test_town_stores_indicators`,
   `test_stores_mapping_path_indicators`, `test_stores_fallback_path_indicators`
   (offline FakePool) and `test_live_stores_pagination_covers_every_row`,
   `test_live_towns_stores_pagination_covers_every_row`,
   `test_live_total_respects_chain_filter` (live test DB, independent SQL).
   Plus the load-test coverage crawl above (15 pages, 702/702 rows). ✓
4. **Search/basket-plan/product-detail unchanged** — full suite green
   (`635 passed, 1 skipped`) and the before/after diff above shows those
   responses byte-identical. ✓
5. **Full checks green**:
   - `CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest -q` → `635 passed, 1 skipped`
   - `uv run --frozen ruff check service tests` → `All checks passed!`
   - `uv run --frozen ruff format --check service tests` → `60 files already formatted`
   - `uv run --frozen ty check service` → `All checks passed!` ✓

## Evidence index (`evidence/rowcap-188/`)

- `capture.sh` — baseline/post capture script (demo-town endpoints).
- `baseline/`, `after/` — captured responses + `capture-log.txt` each.
- `demo-preservation-diff.txt` — before/after comparison verdict.
- `loadtest.py`, `loadtest-output.txt` — load test + archived output.
- `openapi-cap-docs.txt`, `after-openapi.json`, `baseline-openapi-params.txt`
  — cap/pagination documented in OpenAPI before vs after.
- `temp-server.log` — temp server (`:8130`, new code, live DB) log.

## Notes / known issues

- The #193 `cjena_rw` auth race did not occur during this lane; no retry
  needed. `_db_provision.py` untouched, per instruction.
- Deployed `:8123` was never restarted; the new code is verified via the
  temp server `:8130` and the pytest suite, and reaches production on the
  normal deploy of this PR.
- Rollback: `git revert` of this PR's merge commit on `main` (single-file
  change plus additive tests/evidence); no DB migration involved.