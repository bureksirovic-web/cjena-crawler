# cjena-hr#822 (S2) — `GET /v2/search/` HTTP 500 (statement timeout) on common two-word queries

**Verdict: the fuzzy-scan timeout is now caught and degraded gracefully instead of hard-500ing.**
Fix shipped on branch `lane/search-timeout-822` (crawler repo `bureksirovic-web/cjena-crawler`).

## Symptom

`GET /v2/search/?q=secer+bijeli` (and the diacritic form `šećer bijeli`, and similar
two-word queries) returned **HTTP 500** on the live deployment: the pg_trgm fuzzy
predicate over the ~977K-row `chain_products` table was cancelled by the pool's 2 s
`statement_timeout`, and the unhandled `asyncpg.QueryCanceledError` surfaced as a
generic outage banner ("Veza s API-jem cijena nije dostupna.").

## Why #619 was not enough

#619 raised `pg_trgm.similarity_threshold` to 0.3 for short and multi-word queries
(`service/routers/v2.py`, `_fuzzy_set_config`). That only **shrinks** the candidate
set — it does not **cap** it. A high-frequency word pair, catalog growth, or load can
still push a fuzzy query past the 2 s budget, and before #822 any such query
hard-500ed. A read-only probe of the live DB (29 common queries, `statement_timeout_ms=2000`)
found no query over ~1.2 s on HEAD, so the residual failure is **latent**: it bites
under growth/load/rare pairs, not on today's median. That is why the regression test
forces the cancellation synthetically rather than waiting for a naturally slow query.

## Fix (minimal, `service/routers/v2.py`, +29/−1)

`search_products` now catches `QueryCanceledError` (SQLSTATE 57014) around the match
step and degrades instead of failing:

```python
degraded = False
try:
    matched = await _search_matched_product_ids(q.strip(), limit, chain_ids, fuzzy)
except QueryCanceledError:
    degraded = True
    try:
        matched = await _search_matched_product_ids(q.strip(), limit, chain_ids, False)
    except QueryCanceledError:
        matched = []
```

and, only on the degraded path, adds an additive envelope key:

```python
if degraded:
    body["degraded"] = True
```

Properties:

- **Bounded fallback.** The retry uses the substring-only branch (the LIKE predicate
  alone, no `%` operator) — index-friendly, measured ~39 ms for the issue repro on the
  live 977K-row DB.
- **Never a 500 from a timeout.** If the fallback ALSO times out, it returns an empty
  list with the flag rather than a 500.
- **Specific.** Only `QueryCanceledError` is caught; a genuine DB error still surfaces
  as a 5xx.
- **Shape-preserving.** `degraded` is present ONLY on a degraded search; normal
  responses stay byte-identical to the pre-#822 shape.
- **Bounded diff, no search redesign.** One file, one endpoint, no schema/config change.

Full diff: `evidence/search-timeout-822/fix_diff.txt`.

## Regression test — `tests/test_search_timeout_822.py` (new file)

Four tests, non-vacuous and non-flaky:

1. `test_fuzzy_timeout_degrades_with_capped_result` — forces `QueryCanceledError` on
   the fuzzy call via a wrapper DB; asserts HTTP 200, `degraded is True`, and a
   non-empty result from the bounded LIKE-only fallback against a **real** scratch DB.
2. `test_both_timeouts_return_empty_degraded` — forces the timeout on both branches;
   asserts HTTP 200, `degraded is True`, empty product list.
3. `test_normal_search_has_no_degraded_key` — shape preservation: a search that does
   not time out carries no `degraded` key.
4. `test_genuine_db_error_still_raises_500` — specificity: a non-cancellation
   `PostgresError` still surfaces as HTTP 500 (not swallowed into a degraded 200).

The timeout is **forced deterministically** (wrapper DB raises on the fuzzy search
call), so the guard does not depend on data volume or wall-clock timing. The bounded
fallback then runs against a real scratch DB provisioned by `tests/_db_provision.py`,
so the "capped result" is genuine, not canned.

### Falsification (required)

With the `try/except QueryCanceledError` reverted (`git stash push service/routers/v2.py`),
tests 1 and 2 **FAIL** — the `QueryCanceledError` propagates and the endpoint answers
HTTP 500 instead of 200 + `degraded`. Tests 3 and 4 still pass (they do not exercise
the guard). Restoring the fix makes all four pass.
Evidence: `evidence/search-timeout-822/falsification_reverted.txt`
(`2 failed, 2 passed` with the fix reverted).

## Checks (all green)

- `ruff check` — All checks passed.
- `ruff format --check` — 247 files already formatted.
- `ty check` — All checks passed.
- pytest, fail-closed (`CJENA_REQUIRE_DB=1 CJENA_REQUIRE_V2_DB=1`), on a scratch DB:
  - **With fix:** 72 passed (68 existing search tests + 4 new), 0 failed.
    Evidence: `evidence/search-timeout-822/tests_with_fix.txt`.
  - **Baseline (HEAD, fix reverted):** 68 passed, 0 failed — **no NEW failures** from
    the fix. Evidence: `evidence/search-timeout-822/tests_baseline.txt`.
- The live cjena DB was never touched by the tests; the scratch DB is provisioned and
  deprovisioned per run by `tests/_db_provision.py`.

## Residual finding — filed

The fix emits `degraded: true`, but no client consumes it yet: a timed-out search now
returns a **capped 200** that the web UI would present as complete. Filed as
**bureksirovic-web/cjena-hr#843** (S3, `web`/`finding`): the web search page should read
`degraded` and show a soft "results may be incomplete" note instead of rendering the
capped list as complete. `web/` is out of scope for this crawler lane.

The role-level `ALTER ROLE cjena_ro SET statement_timeout` defence-in-depth noted in
`service/db/ro.py` is already tracked (cjena-hr#64, closed) — not re-filed.

## Rollback

`git revert` the single commit touching `service/routers/v2.py`; the change is additive
and confined to one endpoint, so rollback is a clean single-file revert with no schema
or config migration.