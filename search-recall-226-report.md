# search-recall-226 report — v1 search recall fix (cjena-hr #226)

Verdict: **DONE (lane scope)**. `search_products` (v1 search path) now returns
EAN `3858881320017` (TOST 500 g ZP KLARA) for query "tost" at the production
default limit of 20 on both the test DB and the live cjena DB; all five
regression queries ("kruh", "klara", "toast", "secer", "mlijeko") keep their
previous behavior; response shape unchanged. The deployed :8123 `/v2/search/`
endpoint does **not** route through `psql.py` (see "Out of lane scope" below)
— that gap is filed as an issue per P9.

## Root cause (measured, corrects the issue body)

Issue #226 proposes matching `products.name`, lowering the trigram threshold,
or normalising tost↔toast. Measured on the live cjena DB, none of those is the
actual gap:

- `products.name` is NULL/empty for **all 615,693 products** on the live DB
  (evidence/search-recall-226/data-facts.txt). The names live only in
  `chain_products.name` (977,199 rows). So "match products.name" is a no-op.
- The EAN's product (id 37742) has 20 chain rows: 3 "TOST …" spellings and 17
  "TOAST …" spellings. "toast" therefore passes literally; the v2 threshold
  fix direction is unnecessary.
- Real defect: `search_products` ordered results by plain substring
  `match_count DESC` with **no tiebreaker**. Substring noise ("TOSTER",
  "TOSTIĆ" toaster products, match_count 4–7) outranked the genuine whole-word
  matches, and equal match_counts resolved non-deterministically. Measured
  before-fix: "tost" at limit=20 → EAN **absent**; at limit=100 → rank 30
  (evidence/search-recall-226/measurements-before.txt).

## Fix

`service/db/psql.py::search_products` only (fuzzy_search_products untouched):

1. Added `word_count` — `COUNT(*) FILTER` counting rows where **every query
   word appears as a whole word** (word-boundary regex `(^|[^a-z0-9])word([^a-z0-9]|$)`
   over the same `lower(immutable_unaccent(...))` expression; regex metachars
   escaped; diacritics folded via immutable_unaccent; multi-word queries bound
   every word).
2. Inner and outer `ORDER BY` now `word_count DESC, match_count DESC,
   product_id ASC` — deterministic ties, substring-only matches demoted.
3. WHERE clause **byte-identical**, so the GIN trigram index still drives the
   scan (#56/#128 constraints).

The fix is general: no product- or EAN-specific literals (unit-tested).

## Verification

- Before/after measurements on both DBs: evidence/search-recall-226/measurements-{before,after}.txt.
  Live "tost" limit=20: EAN **absent → rank 16 PRESENT**; every regression row
  unchanged (klara rank 3→4, toast rank 4→4, kruh/secer/mlijeko non-empty).
- EXPLAIN (ANALYZE): Execution Time **9.77 ms**, Bitmap Index Scan on
  `idx_chain_products_name_trgm` confirmed — evidence/search-recall-226/explain-analyze.txt.
  Budget 2000 ms (production statement_timeout), margin ~200×.
- Tests: `tests/test_search_recall_226.py` — 16 tests, 3 layers:
  1. unit (no DB): ranking keys, tiebreak, LIKE predicate preserved for the
     GIN index, metachar escaping, wildcard stripping, multi-word binding,
     no hardcoded literals, empty-query short-circuit;
  2. test-DB acceptance (skips without `CJENA_V2_TEST_DSN`): EAN at default
     limit, regressions non-empty, klara/toast keep the EAN, response shape,
     deterministic ordering;
  3. live-DB acceptance (skips when live DB unreachable, same pattern as
     `tests/test_search_trgm.py`): the issue's exact failing case under the
     2000 ms budget.
  All 16 pass locally (both DBs reachable).
- Falsification notes are in the test module docstring (each layer fails on a
  named regression of the fix).

## Checks (all green, evidence/search-recall-226/checks.txt)

- `ruff check`: All checks passed
- `ruff format --check`: 116 files already formatted
- `ty check`: All checks passed
- `pytest` full suite: **638 passed, 1 skipped** (the skip is the pre-existing
  `tests/test_town_filter.py:97`, unrelated to this lane)

## Out of lane scope — filed per P9

The deployed :8123 `/v2/search/` endpoint (`service/routers/v2.py`,
`_search_matched_product_ids`, line ~639) does **not** call `psql.py`; it has
its own inline trigram SQL with `_SHORT_QUERY_MAX_LEN=5` threshold logic.
A psql.py-only change cannot alter the live v2 response, and `v2.py` is owned
by the rowcap-188 lane (live uncommitted edits there; their diff touches only
store/town endpoints). Filed per P9 as **cjena-hr#251** with the measured
evidence: the demo item's best trigram similarity to "tost" is 0.2941, just
under the 0.3 short-query threshold, so every row for product 37742 is
excluded at any limit (live :8123 probe: 7 results at limit=20 and at
limit=100, none the demo item).

## DoD notes

- CHANGELOG entry under Unreleased: CHANGELOG.md is not in this lane's owned
  globs (pre-commit hook refuses); noted here per lane rules — the lead/merge
  lane should add: `Fixed: v1 product search ("GET /v1/products/") ranks
  whole-word matches first, restoring recall for queries like "tost"
  (cjena-hr #226)`.
- No rollback needed beyond `git revert` of the single commit; the change is
  ranking-only, no schema or data change.
- The #193 race (cjena_rw auth/connection failures on shared Postgres) did
  not occur during this lane; no retries needed.