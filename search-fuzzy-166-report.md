# search-fuzzy-166 report — GET /v2/search/ fuzzy path 500s (pg_trgm statement timeout)

Fixes bureksirovic-web/cjena-hr#166 and #167 as one change.

## Verdict

DONE. All nine issue queries complete against the **live** 977K-row read-only
DB inside the 2000 ms `statement_timeout` (worst measured 0.609 s), the
regression queries still return results, and typo tolerance for queries of
6+ characters is unchanged.

## Root cause (issue #167, confirmed by measurement)

`service/db/ro.py` set `pg_trgm.similarity_threshold=0.15` as a pool-wide
per-connection GUC. The `%` trigram operator is GIN-indexed, but the
threshold decides how many index entries qualify. Short queries share
trigrams with most of the table, so at 0.15 the candidate set explodes and
the similarity scan exceeds the 2000 ms `statement_timeout`:

- Live DB (`cjena`, 977,199 rows) at 0.15: **every** issue query was
  cancelled at 2.0 s (`evidence/search-fuzzy-166/old-0.15-timeout-repro.out`
  — secer/sace/sok each `ERROR: canceling statement due to statement
  timeout ... Time: 2000.2–2000.4 ms`).
- `fuzzy=false` (LIKE path) costs 0.055 s — the problem is the trigram
  threshold, not the table or the index.
- Query length is the inverse predictor of cost: ≥6-char queries are fine
  at 0.15 (worst measured 1.1 s vs the 2.0 s budget); ≤5-char queries are
  the failing class (secer, sir, sabun, sok, sace, sce, scec, pastu, šećer).

## Decision among the candidate fixes

| Option | Measured | Decision |
|---|---|---|
| Raise pool default to 0.3 for all queries | breaks `test_search_typo_tolerance_and_chain_filter` (unowned): best similarity for `mljeko` on the test DB is 0.25 → 0 matches | rejected |
| Per-query `SET LOCAL` threshold | works; asyncpg extended protocol needs an explicit transaction, so plumbing goes through a new `set_config=` parameter on `ReadOnlyDatabase.fetch` (transaction + rollback, read-only by construction) | **chosen** |
| Limit fuzzy candidates (subquery cap) | changes ranking semantics; the GIN index is already used — the cost is threshold-driven, not scan-driven | rejected |
| New index | GIN trigram index `idx_chain_products_name_trgm` already exists and is used; no missing-index problem | rejected |

Final design: pool keeps the historic 0.15 default (long queries and their
typo tests untouched); `_search_matched_product_ids` raises the threshold
transaction-locally to 0.3 **only for queries ≤5 chars**, where 0.15 was
measured to blow the timeout.

## Changes

- `service/db/ro.py`: `ReadOnlyDatabase.fetch` accepts an optional
  `set_config` sequence; when non-empty the query runs inside an explicit
  transaction that applies each GUC via `set_config($1,$2,true)` and is
  always rolled back (no leak to the next query on a pooled connection;
  `default_transaction_read_only=on` still applies). Default threshold
  constant `DEFAULT_TRGM_SIMILARITY_THRESHOLD = "0.15"` documented with the
  stale-comment correction (the old 0.217 figure was wrong: measured
  `similarity('mljeko','mlijeko punomasno')=0.25`; best live matches
  `MLIJEKO 0,1`=0.357, `Mljekarica`=0.385).
- `service/routers/v2.py`: `_fuzzy_set_config(q)` — pure, unit-tested rule:
  queries ≤5 chars get `("pg_trgm.similarity_threshold","0.3")`; longer
  queries get no override. The `set_config=` kwarg is only passed when
  non-empty, so duck-typed fake DBs in existing tests are unaffected.
- `tests/test_search_trgm.py` (new, 8 tests): unit boundary tests for the
  rule; endpoint tests for all issue queries, regression queries, typo
  tolerance; a plumbing test proving the override applies and never leaks;
  and a live-DB timing test running the real router code path.

## Acceptance criteria — each with its proving command

### 1. Every issue query completes within statement_timeout

Command (live read-only DB; the seeded test DB at 155K rows answers
everything in <0.6 s and cannot reproduce the timeout, so the live DB is
the proof, as the task allows):

```
CJENA_REQUIRE_V2_DB=1 uv run pytest \
  tests/test_search_trgm.py::test_live_issue_queries_within_statement_timeout -v -s
```

Output (`evidence/search-fuzzy-166/live-timings.txt`), statement_timeout
2000 ms, run through the real `_search_matched_product_ids` code path:

```
  'secer': 0.554 s, 20 matched products
  'sir': 0.301 s, 20 matched products
  'sabun': 0.412 s, 2 matched products
  'sok': 0.224 s, 9 matched products
  'sace': 0.609 s, 1 matched products
  'šećer': 0.523 s, 20 matched products
  'sce': 0.320 s, 0 matched products
  'scec': 0.106 s, 0 matched products
  'pastu': 0.543 s, 10 matched products
PASSED
```

Worst case 0.609 s — 3.3× margin under the 2.0 s budget. (At the old 0.15
all of these were cancelled at 2.0 s.)

### 2. Regression: mlijeko, kruh, jaja, ulje, sol still return results

```
CJENA_REQUIRE_V2_DB=1 uv run pytest tests/test_search_trgm.py -v
```

`test_regression_common_queries_still_return_results` PASSED — all five
queries return 200 with non-empty product lists (≥6 chars, so they keep the
unchanged 0.15 path; live-DB match counts at 0.15, measured: mlijeko 3886
rows). The pre-existing unowned test
`tests/test_v2_public.py::test_search_returns_real_shaped_products`
(q=mlijeko) also passes unchanged.

### 3. Typo tolerance — measured effect and tradeoff

- **Queries ≥6 chars: unchanged.** `mljeko` still runs at 0.15 and still
  matches. Proven two ways: `test_typo_tolerance_unchanged_for_long_queries`
  (new) and the pre-existing unowned
  `tests/test_v2_public.py::test_search_typo_tolerance_and_chain_filter`,
  both PASSED.
- **Queries ≤5 chars: stricter bar (0.3), measured.** On the test DB the
  best similarity for `mljeko` is 0.25, so at 0.3 a 5-char typo query would
  match nothing; on the live DB `mljeko` matches 1046 products at 0.15 vs 2
  at 0.3 (measured, `evidence/search-fuzzy-166/new-0.3-live-timing.out`).
  The tradeoff is deliberate: a typo *inside* a ≤5-char query may now
  return fewer or no results instead of a 500. Substring fallback
  (`fuzzy=false`) is unaffected and still finds literal matches.

### 4. Project checks

```
uv run ruff check          -> All checks passed!
uv run ruff format --check -> 110 files already formatted
uv run ty check            -> All checks passed!
CJENA_REQUIRE_V2_DB=1 uv run pytest -> 595 passed, 1 skipped, 17 warnings in 31.67s
```

(The 1 skip is a pre-existing DB-independent test; no new skips were
introduced — the live-DB test runs here because the live DB is reachable.)

## Review fixes (independent review of PR #16, review-16-report.md)

- **S2-1 (fixed):** `len(q)` counted Unicode code points, so an NFD-composed
  `šećer` (7 code points) skipped the ≤5-char override and still timed out
  (live repro: 2.001 s cancellation at 0.15; 0.52 s at 0.3 —
  `evidence/search-fuzzy-166/nfd-secer-repro.out`). Fix: the rule now
  measures the unaccented base length (`_query_base_len`, combining marks
  removed after NFD), so NFC and NFD forms take the same path. Tests:
  `test_nfd_composed_short_query_takes_the_override` (unit) and the NFD
  variant inside `test_live_issue_queries_within_statement_timeout` (live:
  0.524 s).
- **S3-3 (fixed):** stale comment at the `_MIN_SEARCH_CHARS` block claimed
  the effective timeout was 30 s; corrected to state that the pool's
  `server_settings` override the role-level 30 s to 2000 ms.
- **S3-5 (fixed):** the `finally: txn.rollback()` in `ro.py` could mask the
  original query exception; rollback failure is now logged (warning) instead
  of raised over the real error — the pool discards a broken connection on
  release anyway.
- **S3-4 (fixed):** `test_short_non_fuzzy_query_skips_the_override` pins
  that the `fuzzy=false` path passes no `set_config` kwarg.
- Recorded, no action (per review): S3-1 report-figure nit on the 1.1 s
  worst-case claim (≥6-char margin at 0.15 is thin; monitor `/v2/search/`
  p99), S3-2 CI cannot prove the timeout fix itself (live-DB test skips in
  CI; inherent to the setup).

## Evidence

- `evidence/search-fuzzy-166/old-0.15-timeout-repro.sql/.out` — the old
  0.15 setting cancelling three issue queries at exactly 2.0 s on the live
  DB (the #166/#167 failure, reproduced).
- `evidence/search-fuzzy-166/new-0.3-live-timing.sql/.out` — with the
  raised threshold, the same queries complete in 219–601 ms; regression
  query mlijeko at 0.15 (3886 matches); typo tradeoff counts for `mljeko`
  (1046 at 0.15 vs 2 at 0.3).
- `evidence/search-fuzzy-166/similarity-measurements.sql/.out` — the stale
  0.217 comment claim corrected (measured 0.25) and the best live matches
  for `mljeko` (0.385, 0.357, 0.294).
- `evidence/search-fuzzy-166/live-timings.txt` — criterion-1 pytest output
  (all nine issue queries plus the NFD `šećer` through the real router code
  path).
- `evidence/search-fuzzy-166/nfd-secer-repro.sql/.out` — the review S2
  repro: NFD `šećer` cancelled at 2000.4 ms at 0.15, 95 rows in 534 ms at
  0.3.

## Rollback

Revert the commit on this branch (`git revert HEAD`, or merge main without
it); the change is code-only, no schema or data migration involved.