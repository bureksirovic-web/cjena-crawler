# cjena-hr#860 (S2, demo-critical) — `GET /v2/freshness/` HTTP 500 from the 2 s statement_timeout

**Verdict: the freshness aggregate now runs under a per-endpoint 15 s statement_timeout override; the endpoint completes on the live 45.7M-row DB (measured). The global 2 s default is untouched.**
Fix on branch `lane/freshtime-860` (crawler repo `bureksirovic-web/cjena-crawler`), based on `main` HEAD `27040fe4`.

## Symptom

`GET /v2/freshness/` returned **HTTP 500** (~2.0–2.2 s, consistent) on the live deployment,
reproduced 3/3. The `public.prices` side of the freshness aggregate is a full-table
`GROUP BY` over **45,677,879 rows** (measured `pg_class.reltuples`, 2026-12-08) that needs
~4.5 s — more than the pool's 2 s `statement_timeout` — so the statement is canceled
(SQLSTATE 57014) before it completes and the unhandled `asyncpg.QueryCanceledError`
surfaces as a 500. This broke GOAL F10 "36 of 36" and the family-tester demo.

## Evidence (measured on the live cjena DB, read-only, 2026-12-08)

| Measurement | Result | File |
|---|---|---|
| Repro: aggregate at the 2 s default | `ERROR: canceling statement due to statement timeout` at **2177.1 ms** | `evidence/freshtime-860/live_repro_2s_timeout.txt` |
| Fix: same aggregate at 15 s | completed in **4567.9 ms**, **36 rows** | `evidence/freshtime-860/live_fix_15s_timeout.txt` |
| End-to-end: real `freshness()` coroutine through the real `ReadOnlyDatabase` pool on live data | **no exception, 36 chains**, `latest_price_date 2026-12-06`, wall-clock **5152.1 ms** (includes pool connect + app overhead) | `evidence/freshtime-860/live_endpoint_e2e.txt` |
| Row count | `public.prices` = 45,677,879 rows (matches the issue's ~45.7M) | measured via `psql` |

## Fix (minimal, owned files only)

Mirrors the existing per-endpoint override pattern the search endpoint uses
(#166/#619 threshold override via `set_config`; #822 `QueryCanceledError` degrade):

1. **`service/config.py`** (+13): new `v2_freshness_statement_timeout_ms` setting,
   env `V2_FRESHNESS_STATEMENT_TIMEOUT_MS`, **default 15000** (~3.3x the measured
   4.5 s — head room for data growth). The global `v2_statement_timeout_ms` (2 s)
   is unchanged, so every other endpoint keeps the historic budget.
2. **`service/routers/v2.py`** (+~80, focused):
   - `_freshness_set_config()` returns `(("statement_timeout", "15000"),)` — the
     transaction-local GUC override, applied by `ReadOnlyDatabase.fetch` inside its
     always-rolled-back transaction (`service/db/ro.py`), so it cannot leak to the
     next query on a pooled connection. `max()` with the global default guarantees
     the override only ever RAISES, never lowers.
   - The freshness query now runs through `_fetch_freshness_rows()` with that
     override. A `TypeError` fallback keeps duck-typed test doubles written against
     the pre-#166 `fetch` signature working (the override is a performance guard,
     not result semantics).
   - Following the #822 pattern, a still-cancelled aggregate (data growth, load)
     degrades to an empty envelope with an additive `degraded: true` flag instead of
     a hard 500. Only `QueryCanceledError` is caught; a genuine DB error still
     surfaces as a 5xx. Normal responses stay byte-identical to the pre-#860 shape.

The SQL itself is unchanged (#763 semantics preserved); no schema, no other endpoint,
no service restart, no demo port touched.

## Test (`tests/test_freshness_timeout_860.py`, 9 tests — ALL PASS, measured)

- Value + wiring (no DB): override value equals `("statement_timeout", "15000")`;
  global default stays 2000; `max` semantics; the endpoint actually passes the
  override to the DB for the aggregate SQL.
- Degrade guards (no DB): cancellation -> empty `degraded` envelope (never 500);
  a genuine `PostgresError` still raises; legacy fake DB without the `set_config`
  parameter still works.
- Mechanism proof (real scratch DB, deterministic): with a 100 ms pool budget a 1 s
  statement is canceled by default but COMPLETES with the override; and the override
  does NOT leak to the next query (ro.py rollback contract).
- End-to-end (seeded test DB via `client` fixture): `GET /v2/freshness/` answers 200
  with no `degraded` key.

Falsification verified: removing the `set_config=` wiring makes
`test_freshness_endpoint_passes_the_override` FAIL (`assert None == (('statement_timeout', '15000'),)`).

## Measured check results

| Check | Command | Result |
|---|---|---|
| New regression tests | `CJENA_REQUIRE_DB=1 CJENA_REQUIRE_V2_DB=1 uv run pytest tests/test_freshness_timeout_860.py -q` | **9 passed** in ~5 s |
| Freshness family + new | same env, `tests/test_freshness_timeout_860.py tests/test_freshness_36of36.py tests/test_freshness_import.py tests/test_fold_visibility.py` | **38 passed** in 17.3 s |
| ruff check | `uv run ruff check` (owned files) | clean |
| ruff format --check | `uv run ruff format --check` (owned files) | clean |
| ty check | `uv run ty check` (owned files) | All checks passed |
| Full suite | `CJENA_REQUIRE_DB=1 CJENA_REQUIRE_V2_DB=1 uv run pytest -q` | **1652 passed, 7 skipped, 0 failed** in 1210.69 s (20m10s) |
| ty check (whole repo) | `uv run ty check` | All checks passed |

## Rollback

`git revert` the single commit (or set `V2_FRESHNESS_STATEMENT_TIMEOUT_MS=2000` to
neutralize the override without a redeploy — freshness returns to the pre-#860
2 s behavior, i.e. the 500 reappears on the 45.7M-row live DB).

## Notes / out-of-lane items (reported, not edited)

- `CHANGELOG.md` has an Unreleased section but is NOT in this lane's owned globs;
  the orchestrator should add the entry: "GET /v2/freshness/ raises its statement
  timeout to 15 s (per-endpoint override, cjena-hr#860) so the 45.7M-row aggregate
  completes instead of returning HTTP 500."
- The deployed demo service (:3210/:8123/:8125, supervised) still runs the old code;
  picking up this fix needs a deploy/restart, which this lane did NOT perform
  (per the constraint).