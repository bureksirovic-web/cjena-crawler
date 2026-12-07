# v2-search-251 — Fix /v2/search/ short-query trigram gap (bureksirovic-web/cjena-hr#251)

Lane: `lane/v2-search-251` in worktree `/home/tomi/worktrees/cjena-crawler/v2-search-251`.
Date: 2026-12-07. Base: `gh/main` @ c0a16f9 (fast-forwarded; lane started behind by 7 commits).

## Issue

On the deployed service (:8123), `GET /v2/search/?q=tost` never returns EAN
3858881320017 (TOST 500 g ZP KLARA), even at limit=100. The v2 endpoint
(`service/routers/v2.py::_search_matched_product_ids`) runs its own inline
trigram SQL and raises `pg_trgm.similarity_threshold` to 0.3 for queries of
≤5 base chars (`_fuzzy_set_config`, `_SHORT_QUERY_MAX_LEN=5`). The demo
item's best similarity to "tost" is **0.2941** — below 0.3 — so every row of
product 37742 was excluded. The v1 path was fixed by PR #27 (per-word
substring LIKE); the v2 path never got that fix.

## Chosen option and threshold

**Option (b) from the issue: add a literal-substring OR branch to the fuzzy
predicate, mirroring PR #27's v1 fix. The short-query threshold stays at
0.3** (option (a) rejected: lowering to 0.25 widens the trigram scan for
every ≤5-char query, against the #56/#128 perf constraints).

Change (only in `_search_matched_product_ids`, fuzzy branch):

```python
predicate = (
    f"({expr} % immutable_unaccent($1)"
    f" OR {expr} LIKE '%' || lower(immutable_unaccent($1)) || '%')"
)
```

Why this is safe and deterministic:

- **Ranking cannot regress.** A row matched ONLY by the LIKE branch has
  similarity below the %-threshold by construction (a literal substring of
  a long name cannot reach 0.3 similarity), and scoring is unchanged
  (`MAX(1 - distance)`), so LIKE-only rows necessarily sort BELOW all
  %-matched rows. Verified empirically: top-5 product ids identical
  before/after for kruh, klara, toast, secer, mlijeko on the live DB
  (kruh `79139,37742,...`; klara `1652,38757,...`; toast `34685,37742,...`;
  secer `39291,5716,...`; mlijeko `176543,123389,...` — unchanged).
- **Index still used.** Both operands are trigram-indexable; the planner
  chooses a `BitmapOr` of two bitmap index scans on
  `idx_chain_products_name_trgm`. Measured on the live 977K-row DB:
  **Execution Time 369 ms** vs the 2 s statement budget
  (`evidence/v2-search-251/explain-tost-live.txt`).
- **Deterministic.** Ordering is `score DESC, product_id` (total order);
  verified identical result lists across 3 probe runs.
- Threshold values unchanged: `_SHORT_QUERY_MAX_LEN = 5`,
  `_SHORT_QUERY_FUZZY_THRESHOLD = "0.3"`, long-query pool default 0.15.

## Owned-file scope

`git diff` confined to `service/routers/v2.py` (+21/−1, only the fuzzy
predicate region ~L704-724 plus a 3-line comment in the threshold-policy
block) and the new `tests/test_v2_search_251.py`. Search ranking block
(~L762-839, PR #23), basket_plan store-selection (~L1877-1935,
plan-cap-247), recommendation mapping (PR #26), parse functions,
store/list endpoints and add_ean (PR #25) untouched.

## Acceptance criteria (each with proving command/output)

**1. Red→green.**
- Red (pre-fix): `CJENA_REQUIRE_V2_DB=1 uv run pytest
  tests/test_v2_search_251.py -v` → `1 failed, 2 passed` —
  `test_tost_returns_demo_item` FAILS: "demo EAN 3858881320017 ... missing
  from q=tost&limit=20 results: got ['3856003952672']".
  Saved: `evidence/v2-search-251/prefix-run.log`.
- Green (post-fix): same command → **`3 passed`**.
  Saved: `evidence/v2-search-251/postfix-run.log`.

**2. Regressions non-empty (5 queries).**
`tests/test_v2_search_251.py::test_regression_queries_nonempty` passes
(kruh/klara/toast/secer/mlijeko all non-empty at limit=20 against the
seeded test DB), and live probes show all 5 returning 20 products with
identical top-5 vs the pre-fix :8123 baseline (see criterion 3).

**3. Live probe (read-only, no restart of :8123).**
Worktree code served by uvicorn on **:8201** (`evidence/v2-search-251/
probe_app.py`, V2_DB_DSN = live cjena RO DB, rate limiter relaxed for the
probe) against the SAME DB :8123 uses:
- `curl -sL "http://127.0.0.1:8201/v2/search/?q=tost&limit=20"` →
  **demo EAN 3858881320017 present at rank 8 of 20**
  (`evidence/v2-search-251/after-live-tost.json`).
- Regressions (`evidence/v2-search-251/after-live-{kruh,klara,toast,
  secer,mlijeko}.json`): all 20 products; `top5_identical=True` vs
  `before-live-*.json` captured from deployed :8123 pre-fix. (toast went
  16→20 rows — the substring branch added recall; top-5 unchanged.)
- Determinism: 3× identical q=tost result lists (`det-1.txt` == `det-2.txt`
  == `det-3.txt`, diff empty).
- Note: :8199 was already bound by another lane's probe server (basket-plan-
  async-180 worktree); my probe used :8201. First bind attempt on :8199
  failed with EADDRINUSE (visible in probe-server.log history) — no impact.
- Pre-fix live baseline (deployed :8123, unchanged code): q=tost returns 7
  products, demo EAN absent (`before-live-tost.json`).

**4. Suite + lint + scope.**
- Full suite: `CJENA_REQUIRE_V2_DB=1 uv run pytest` →
  **`671 passed, 5 skipped`** (0 failures; the #193 per-run-unique-DB fix
  from PR #24 is in base, no auth races observed).
- `uv run ruff check service/routers/v2.py tests/test_v2_search_251.py` →
  All checks passed; `ruff format --check` → both formatted (line-length 88).
- `uv run ty check service/routers/v2.py tests/test_v2_search_251.py` →
  All checks passed.
- `git diff --stat` → `service/routers/v2.py | 22 +++++++++++++++++++++-`
  plus new files `tests/test_v2_search_251.py`, this report, and
  `evidence/v2-search-251/*`.

## Evidence files

- `evidence/v2-search-251/prefix-run.log` — red pytest run (pre-fix)
- `evidence/v2-search-251/postfix-run.log` — green pytest run (post-fix)
- `evidence/v2-search-251/before-live-*.json` — deployed :8123 pre-fix baseline
- `evidence/v2-search-251/after-live-*.json` — :8201 worktree-code probe
- `evidence/v2-search-251/det-{1,2,3}.txt` — determinism runs
- `evidence/v2-search-251/explain-tost-live.txt` — EXPLAIN ANALYZE (BitmapOr,
  two bitmap index scans on idx_chain_products_name_trgm, 369 ms)
- `evidence/v2-search-251/probe_app.py`, `probe-server.log` — probe harness

## Rollback

`git revert` the single commit on this branch (one hunk in
`service/routers/v2.py`), redeploy. No schema, config or data changes.