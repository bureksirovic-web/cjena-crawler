# search-relevance-128 — Fix bureksirovic-web/cjena-hr#128 (S2)

**Lane:** `lane/search-relevance-128` (worktree `/home/tomi/worktrees/cjena-crawler/search-relevance-128`, base `35e7dd8`)
**Date:** 2026-12-07
**Verdict:** DONE — all acceptance criteria proven (commands + outputs below); evidence in `evidence/search-relevance-128/`.

## Issue

`GET /v2/search/?q=mlijeko&town=virovitica` ranked unpriced results at the top.
Measured pre-change against the live DB (`:8123`, cjena_ro, 977K `chain_products` rows,
evidence `baseline-mlijeko-virovitica.json`):

```
 1. MLIJEKO 0,1                       priced=False
 2. MLIJEKO 0,2 ZB                    priced=False
 3. VRČ ZA MLIJEKO                    priced=False   <- a milk JUG
 4. VRĆ ZA MLIJEKO                    priced=False   <- ditto
 5. VRČ ZA MLIJEKO                    priced=False   <- ditto
 6. MLIJE VINDI 2 l UHT 2,8 MM ČEP    priced=True    <- first priced result: rank 6
```

The first 5 of 10 results had `chains=0` (no price in the queried town).

## Change (service/routers/v2.py only — search ranking)

A deterministic tier key applied as a **stable post-sort** of the response list when
and only when `town` is given (`_apply_town_relevance_tiering`):

- **Tier 0:** payload carries ≥1 priced chain row (`min_price` not None). In a
  town-scoped response the chain rows ARE the town's prices (store-scoped inside
  `_build_products_response`), so this is exactly "priced in that town".
- **Within each tier:** existing similarity order preserved exactly (stable sort;
  SQL `ORDER BY score DESC, cp.product_id` untouched) — no wholesale rewrite.
- **Accessory demotion (best-effort):** names containing whole-word accessory
  markers (`_ACCESSORY_MARKER_WORDS = ("za", "vrc", "pokrov", "filter")`, stored
  unaccented) sink to the bottom of their tier. Data-driven, diacritic-folded,
  no product names hardcoded. Documented tradeoff: "MLIJEKO ZA DJECU" is demoted
  too, but still ranks above every unpriced result.
- **Town absent:** no tier key at all — byte-identical behaviour (criterion 2).
- **SQL shape / LIMIT / statement_timeout:** unchanged — the tier key adds zero DB
  round-trips (criterion 4; proven by `test_town_absent_sql_shape_unaffected`,
  which asserts the search SQL is identical town-given vs town-absent).

**Why post-sort, not SQL `ORDER BY priced_in_town`:** a SQL-side tier key changes
which products fall inside `LIMIT`. `tests/test_v2_public.py::test_search_town_scope`
(not owned by this lane) compares town-scoped vs national results per EAN and failed
(`KeyError: 'lidl'`) under the SQL-tier variant — it broke because the town query
returned a product the national query's LIMIT cut off. Post-sorting keeps membership
and LIMIT semantics identical. Documented tradeoff: a priced-in-town product whose
similarity ranks below `limit` stays outside the page; for the issue case the first
priced result was rank 6 of 10 — inside the page — so the demo fix holds.

**Not touched:** `_fuzzy_set_config`, `_MIN_SEARCH_CHARS`, `_SHORT_QUERY_MAX_LEN`,
`_SHORT_QUERY_FUZZY_THRESHOLD`, the 422 short-query logic (merged PR #16 territory) —
verified by `git diff` containing no changes to those regions.

## Acceptance criteria — proof commands

### 1. `q=mlijeko&town=virovitica` top positions priced (live DB)

Command: `pytest tests/test_search_relevance_128.py::test_live_town_search_priced_first_and_within_timeout -s`
(router code path, live cjena DB, 2000 ms statement_timeout):

```
mlijeko: 0.616 s, 20 results, first_priced=1
```

HTTP-level (temp server with the new code, `:8129`, evidence
`post-mlijeko-virovitica.json` + `summary.txt`):

```
 1. MLIJE VINDI 2 l UHT 2,8 MM ČEP   priced=True  min=1.68
 2. MLIJ. NIVEA 250 ML ZA TIJELO     priced=True  min=39.9
 3. MLIJEKO 0,1 ... (unpriced tail, VRČ variants demoted to the bottom)
```

### 2. Town-absent ordering identical (regression)

Command: comparison of `baseline-mlijeko-notown.json` (pre-change `:8123`) vs
`post-mlijeko-notown.json` (post-change) — output in `summary.txt`:

```
town-absent ordering identical (baseline vs post): True
```

Plus `test_town_absent_passthrough` and `test_town_absent_sql_shape_unaffected`
(no town-resolution queries issued at all when `town` is absent).

### 3. kruh, jaja, ulje, sol with town=virovitica — no priced below unpriced

Command: `pytest tests/test_search_relevance_128.py -s` asserts the invariant
("once an unpriced row appears, no priced row may follow") for all five queries;
HTTP evidence per query in `post-{kruh,jaja,ulje,sol}-virovitica.json`:

```
kruh: first_priced=1, invariant holds (PEKA KRUH and below unpriced)
jaja: first_priced=1, invariant holds
ulje: first_priced=1, invariant holds
sol:  first_priced=1, invariant holds
```

### 4. Pagination/limit semantics unchanged; statement_timeout still applies (measured)

- SQL shape identical town-given vs town-absent (`test_town_absent_sql_shape_unaffected`);
  no new DB round-trips.
- Measured endpoint latencies (limit=100, live DB, new code): mlijeko+town 0.77 s,
  mlijeko 1.01 s, sol+kruh+jaja+ulje+town 0.21–0.33 s — all ≪ 2.0 s
  (`evidence/search-relevance-128/summary.txt`).

## New tests — tests/test_search_relevance_128.py (10 tests)

- Unit (5): tier ordering, similarity stability within tier, marker demotion,
  priced-beats-demoted, diacritic folding + word boundaries.
- Wiring (4, FakeDB + real router): tiering on with town, town-absent passthrough,
  SQL shape unaffected, unknown town still 404.
- Live DB (1): acceptance criteria 1+3+4 through the real router path under the
  production 2000 ms budget (skipped when the live DB is unreachable, per repo pattern).

## Project checks (all green)

```
$ CJENA_REQUIRE_V2_DB=1 pytest -q
607 passed, 1 skipped, 17 warnings in 34.59s

$ ruff check .
All checks passed!

$ ruff format --check .
111 files already formatted

$ ty check
All checks passed!
```

(607 = 597 pre-existing passing + 10 new; the 1 skip is the pre-existing pattern.)

## Files owned / touched

- `service/routers/v2.py` — search ranking only (+`unicodedata`, `re` imports;
  no change to PR #16 threshold logic).
- `tests/test_search_relevance_128.py` — new.
- `search-relevance-128-report.md`, `evidence/search-relevance-128/` — this report + evidence.

## Rollback

`git revert` the single commit, or redeploy base `35e7dd8`; the change is pure
presentation ordering — no schema, no config, no data migration.

## Blockers

None.