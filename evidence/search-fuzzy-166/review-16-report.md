# Review — PR #16 (commit 6295e8e), bureksirovic-web/cjena-crawler

**Branch:** `lane/search-fuzzy-166` · **Base:** `gh/main` @ 1449e0e · **Reviewer:** review-16 (independent)
**Date:** 2026-12-07 · **Scope:** full diff + surrounding code (`service/db/ro.py`, `service/routers/v2.py`, `tests/test_search_trgm.py`), verified against the **live read-only DB** (`cjena`, 977,199 rows) and the seeded test DB (`cjena_api_test`, 155,588 rows).

## Verdict

**REQUEST-CHANGES** — one S2 (demonstrated residual 500 path for the exact query class the PR fixes), plus five S3 nits. The core mechanism (transaction-local `set_config` + rollback) is correct, injection-safe, leak-free, and read-only-preserving; the evidence base is strong and independently reproduced.

---

## What was verified (methodology)

Everything below was re-run by this reviewer, not taken from the PR report:

1. **Live-DB SQL** (`cjena_ro@127.0.0.1:5432/cjena`, 977,199 rows) — old 0.15 vs new 0.3 timings, `set_config(...,true)` semantics, ROLLBACK reversion, read-only transaction behavior, NFD/NFC accent encodings, multi-word and 6-char adversarial queries.
2. **Real router code path** — `service.routers.v2._search_matched_product_ids` invoked directly (same call the endpoint makes) against the live DB with `statement_timeout_ms=2000`, for both NFC and NFD `šećer`.
3. **Full test suite** — `CJENA_REQUIRE_V2_DB=1 uv run pytest` → **595 passed, 1 skipped** (matches the PR claim exactly); `tests/test_search_trgm.py` alone → 8 passed (live-DB test ran, not skipped, because the live DB is reachable here).
4. **Lint/type** — `ruff check`, `ruff format --check` (110 files), `ty check` → all clean.
5. **Live process env** — the running uvicorn (:8123, old code) has no `V2_STATEMENT_TIMEOUT_MS`, so the production pool timeout is the 2000 ms default; role `cjena_ro` additionally carries `statement_timeout=30s, default_transaction_read_only=on` at role level (verified via `pg_roles`).

---

## 1. Correctness — PASS (with one S2 below)

**Does SET LOCAL actually apply within the transaction?** Yes. Verified on the live DB: inside `BEGIN`, `set_config('pg_trgm.similarity_threshold','0.3',true)` takes effect immediately (`SHOW` → `0.3`) and the `%` operator honors it (query completes in 520 ms where 0.15 times out). `set_config(..., is_local=true)` is the transaction-local form of `SET LOCAL`; asyncpg's `conn.transaction()` issues `BEGIN`, and the explicit `txn.rollback()` in `finally` (ro.py:165) reverts the GUC. Confirmed: after `ROLLBACK`, `SHOW "pg_trgm.similarity_threshold"` returns empty (back to default).

**Is the helper SQL-injection-safe?** Yes. `SELECT set_config($1, $2, true)` (ro.py:162) binds key and value as parameters; the key (`"pg_trgm.similarity_threshold"`) and value (`"0.3"`) are code constants, never user input. The search query itself keeps `$1/$2/$3` parameterization. No string interpolation of user data into SQL.

**Any leak across pooled connections?** No. The override is applied with `is_local=true` inside a transaction that is **always** rolled back, so it reverts at transaction end regardless of commit/rollback path. Even in the worst case (rollback fails because the connection died), asyncpg discards/resets the broken connection on pool release. The `test_set_config_override_applies_and_never_leaks` test proves this empirically on a real pooled connection (`n_after == n_default`).

**Does the ≤5-char branch handle empty/whitespace/accented queries?** Empty/whitespace: yes — the endpoint returns early (`if not q.strip()` → empty 200; `len(q.strip()) < 3` → 422) *before* any DB call, so `_fuzzy_set_config` only ever sees strings with ≥3 non-whitespace chars. Accented (NFC): yes — `šećer` (5 code points) gets the override and completes in 0.544 s through the real code path. **Accented (NFD): NO — see S2-1.**

**Regression for the non-fuzzy (substring) path or town-scoped queries?** None. `set_config = _fuzzy_set_config(q) if fuzzy else ()` (v2.py:622) — the substring path never receives an override. Town scoping affects only response assembly (`_build_products_response`), not the trigram SQL; `chain_ids` filtering is unchanged. The `set_config=` kwarg is passed only when non-empty, so duck-typed `FakeDB` fakes in existing tests (which only exercise `q="TEST PROIZVOD"`, 12 chars) are unaffected — confirmed by the full suite passing.

---

## 2. Threshold tradeoff — boundary is sensible but fragile (S2-1, S3-1)

The ≤5-char boundary is backed by measurement (≤5-char queries blow the 2 s budget at 0.15; ≥6 mostly fit). The typo-tolerance loss for ≤5-char queries is documented and measured (`mljeko`: 1046 matches at 0.15 vs 2 at 0.3 on live). The substring fallback is unaffected. Reasonable tradeoff.

However, the boundary is computed on **raw code-point length** (`len(q)`, v2.py:609), which is fragile in two demonstrated ways:

- **NFD-encoded accented queries bypass it** (S2-1, below) — the exact `šećer` class still 500s.
- **The ≥6-char side has thin margin today** (S3-1) — several realistic 6-char queries run at 0.15 with only a 1.1–1.8× margin under the 2 s budget.

---

## Findings

### S2-1 — NFD-encoded accented short queries bypass the ≤5 rule and still 500
**File:** `service/routers/v2.py:609` (`if len(q) <= _SHORT_QUERY_MAX_LEN:`)

`_fuzzy_set_config` measures `len(q)` in Unicode **code points**. The endpoint strips but does **not** normalize (`q.strip()`, v2.py:817), and Starlette/FastAPI URL-decodes query parameters without Unicode normalization. A client that sends `šećer` in NFD (copy-paste from documents/PDFs, some keyboards/IMEs, programmatic callers — any client on a public unauthenticated endpoint) produces `s`+`U+030C` `e` `c`+`U+0301` `e` `r` = **7 code points**, so `len(q)=7 > 5` → no override → runs at 0.15 → times out.

**Evidence (live DB, 977K rows, real router code path, `statement_timeout_ms=2000`):**
```
NFC 'šećer' len=5: OK 20 rows in 0.544s
NFD 'šećer' len=7: QueryCanceledError in 2.001s
```
psql cross-check: NFD `šećer` at 0.15 → `ERROR: canceling statement due to statement timeout, Time: 2000.279 ms`; at 0.3 → 95 rows in 520 ms.

This is a surviving instance of the exact bug class the PR exists to fix (`šećer` is in the issue query list), and it keeps a 2 s-per-request connection-hold path open on the public endpoint (DoS angle: pool max 10, rate limit 120/min/IP → ~3 IPs can pin the pool with 2 s queries).

**Proposed fix (one line + one test):** measure the length of the normalized/unaccented form rather than the raw string, e.g.
```python
import unicodedata
def _query_len(q: str) -> int:
    d = unicodedata.normalize('NFD', q)
    return len(''.join(c for c in d if not unicodedata.combining(c)))
```
and use `_query_len(q) <= _SHORT_QUERY_MAX_LEN`. Add a test asserting `_fuzzy_set_config(unicodedata.normalize('NFD','šećer'))` returns the 0.3 override. (Alternatively, always normalize `q` to NFC at the endpoint boundary — but the length rule must be robust to combining marks either way.)

### S3-1 — ≥6-char queries at 0.15 have thin margin; report's "worst measured 1.1 s" is inaccurate
**File:** `search-fuzzy-166-report.md` (root-cause section); underlying risk in `service/routers/v2.py:598` boundary.

The report states "≥6-char queries are fine at 0.15 (worst measured 1.1 s vs the 2.0 s budget)". Measured on the live DB at 0.15, several realistic 6-char queries are much closer to the limit:
```
đemor   (6-char NFC)  1771 / 1757 / 1761 ms  (3 runs)  → 1.13× margin
bbbbbb                1567 ms
cccccc                1655 ms
se cer  (multi-word)  1323 ms
sok 1   (multi-word)  1139 ms
```
All currently fit under 2 s, so this is not a live 500 path — but ~15 % table growth would push `đemor`-class queries over. The length heuristic is a proxy for trigram selectivity and is fragile at the boundary. **Suggestion:** not a merge blocker; add a timing monitor/alert on `/v2/search/` p99, and consider a more robust rule later (e.g. trigram-count/selectivity-based, or a separate typo-tolerance path that doesn't depend on raw length). Correct the report's "1.1 s" figure.

### S3-2 — CI cannot prove criterion 1 (the timeout fix itself)
**File:** `tests/test_search_trgm.py:236` (`test_live_issue_queries_within_statement_timeout`) + `live_dsn` fixture (skip when unreachable).

The only test that actually proves the 2 s timeout is fixed runs against the live 977K-row DB and **skips in CI** (no live DB there). In CI the sole discriminating test is `test_set_config_override_applies_and_never_leaks`, which proves the *plumbing* (override applies, never leaks) but not the *timeout*. The test DB (155K rows) answers everything in <0.6 s and cannot reproduce the timeout — this is honestly documented in the test file docstring and is inherent to the setup. **Suggestion:** acceptable as-is; if criterion-1 proof in CI is ever required, add a synthetic large-table stress fixture or a documented CI job with a grown table.

### S3-3 — Stale/misleading comment about the timeout value
**File:** `service/routers/v2.py:764` (pre-existing, not in diff).

Comment says "the timeout is since 30 s (ro-hardening)". Verified: role `cjena_ro` does carry `statement_timeout=30s` at role level, **but** the pool's `server_settings` override it per-connection to 2000 ms (`V2_STATEMENT_TIMEOUT_MS` default, config.py:65; the live process has no override). The PR report correctly says 2 s. The comment describes the role-level setting as if it were the effective one. Minor doc inconsistency in surrounding code; worth a one-line clarification.

### S3-4 — Coverage gaps
**File:** `tests/test_search_trgm.py`.

- No test pins that a **short `fuzzy=false`** query skips the override (the `if fuzzy else ()` branch, v2.py:622). Only the 422 path (`q="ab"`, fuzzy false) is exercised in `test_search_min_chars.py`. Low risk (the branch is trivial), but one assertion would close it.
- No NFD test (because the bug exists — see S2-1).
- `test_set_config_override_applies_and_never_leaks` asserts `n_override == 0` for `mljeko` on the **test DB**, relying on the test-DB-specific best similarity of 0.25. If the test-DB seed ever changes (a product with similarity ≥0.3 to `mljeko` appears), this test fails spuriously. It is a sharp instrument, but brittle to seed drift; a comment noting the dependency (or a seed-pinned assertion) would help.

### S3-5 — `finally: await txn.rollback()` can mask the original exception
**File:** `service/db/ro.py:164-165`.

If the query raises (e.g. `QueryTimeoutError`) and `txn.rollback()` also raises (e.g. connection died mid-transaction), the rollback exception replaces the original (Python chains it via `__context__`). The endpoint 500s either way, so impact is debuggability only. (Note: `txn.start()` is outside the `try`, so a start failure correctly skips rollback — no open transaction to roll back.) Minor; could wrap rollback in `try/except` and log.

---

## 3. Tests — do they prove the fix?

**Yes, with caveats.** The discriminating tests are sound:

- `test_set_config_override_applies_and_never_leaks` — **fails if the bug/plumbing is broken**: if the override didn't apply, `n_override` would equal `n_default` (>0), failing the `n_override == 0` assert; if the GUC leaked, `n_after` would be 0 ≠ `n_default`, failing the leak assert. Uses a real pooled `ReadOnlyDatabase` and a real SQL `%` query. Good instrument.
- `test_live_issue_queries_within_statement_timeout` — **fails with the bug** on the live DB (all nine issue queries were cancelled at 2.0 s at 0.15; the test asserts `< 2.0` s through the real `_search_matched_product_ids`). Runs the real router code path via `monkeypatch`. This is the genuine proof of criterion 1.

**Tests that would pass even with the bug** (honestly documented, not defects):
- `test_fuzzy_threshold_rule_boundaries`, `test_pool_default_threshold_is_historic_value` — unit pins on the new rule/constant; they don't test timeout behavior.
- `test_issue_queries_complete_on_test_db`, `test_issue_queries_still_match_on_test_db`, `test_regression_common_queries_still_return_results`, `test_typo_tolerance_unchanged_for_long_queries` — run on the 155K-row test DB, which never times out, so they pass pre-fix. They are regression pins, correctly labeled as such in the file docstring.

The live-DB timings in the PR evidence were independently reproduced (0.544 s for NFC `šećer` here vs 0.523 s claimed; old 0.15 reproduces the 2.0 s cancellation exactly).

---

## 4. Security / robustness — PASS

- **Read-only role preserved:** `default_transaction_read_only=on` is unchanged in `_server_settings`; verified `set_config` works inside `BEGIN READ ONLY` (GUC change is not a data write); `fetch` still issues only `SELECT`/`BEGIN`/`set_config`/`ROLLBACK`; the class exposes no execute/insert/update path; role guards (`_FORBIDDEN_V2_ROLES`, `assert_public_safe_dsn`) untouched. The transaction is rolled back, so it is read-only by construction.
- **Injection-safe:** parameterized `set_config($1,$2,true)`; keys/values are constants; user query stays in `$1`.
- **DoS cost:** the fix *lowers* cost for NFC short queries (0.15→0.3 narrows the candidate set; 0.15 timed out at 2.0 s, 0.3 completes in ~0.5 s). The transaction adds 3 round-trips (BEGIN/set_config/ROLLBACK) — negligible on localhost. No new public exposure. The residual DoS surface is the NFD hole (S2-1), which keeps a 2 s-hold path open; closing S2-1 also closes this.
- **Rate limiter / pool sizing** unchanged.

---

## Bottom line

The mechanism is correct and well-evidenced; the PR's own measurements reproduce. The single must-fix is **S2-1**: the ≤5-char rule keys on raw code-point length, so NFD-encoded accented queries of the exact `šećer` class the PR targets still time out and 500 on the live DB (demonstrated: `QueryCanceledError` at 2.001 s through the real code path). One-line normalization fix + one test closes it. The remaining items are nits/monitoring.

**REQUEST-CHANGES** (fix S2-1 before merge; S3 items may be deferred or filed as issues per P9).