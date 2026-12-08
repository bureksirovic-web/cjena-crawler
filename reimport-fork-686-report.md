# reimport-fork-686 report — apply upstream #31 re-import no-op fix to prices

Issue: bureksirovic-web/cjena-hr#686 (S2). Lane branch `lane/reimport-fork-686`
in worktree `/home/tomi/worktrees/cjena-crawler/reimport-fork-686`. This PR
also addresses the docstring follow-up **cjena-hr#688** (the PR's Fixes line
stays #686; the orchestrator closes #688 separately once merged).

## What changed

`service/db/psql.py` — `PostgresDatabase.add_many_prices`:

- Replaced the bare `ON CONFLICT DO NOTHING` on the
  `INSERT INTO prices (...) SELECT * FROM temp_prices` with a guarded
  `ON CONFLICT (...) DO UPDATE SET ... WHERE <guard>`.
- Added a method docstring and an in-SQL comment block explaining the fix
  (repo style: issue references in comments, cf. `get_chain_products` for
  issue #43 and `add_many_chain_products`).

Behaviour after the fix:

- **Changed row on re-import**: the correction is applied (price-bearing
  columns overwritten from `EXCLUDED`) and the row **counts** in the returned
  rowcount.
- **Unchanged row on re-import**: the `WHERE ... IS DISTINCT FROM` guard
  filters it out — no UPDATE fires, so no new row version (xmin unchanged),
  no index churn, and it is **not** counted in the rowcount. The caller's
  `result.split(" ")` rowcount parsing is unchanged and stays meaningful
  (asyncpg returns `INSERT <oid> <rowcount>`; rows skipped by the WHERE
  guard are not in the count).
- **Within-batch duplicates deduped (FIRST row per conflict key wins)**:
  `ON CONFLICT DO UPDATE` raises `CardinalityViolationError` ("ON CONFLICT
  DO UPDATE command cannot affect row a second time") when two rows of the
  same statement propose the same conflict key — which the old bare
  `DO NOTHING` silently tolerated (issue #65 territory). Real archives hit
  this: the first full-suite run failed `tests/crawler/store/test_deichmann.py`
  and `test_europa92.py` (`test_import_into_scratch_db`) with exactly that
  error. `add_many_prices` now dedupes the batch in Python before the COPY.
  First-wins was chosen because it reproduces the old DO NOTHING semantics
  exactly for within-batch duplicates (the first row to hit a conflict key
  was the one kept): europa92's expected counts encode that order (its
  anchored row "wins the constraint", per the test comment), and a
  last-wins dedupe made `n_anchor == 32432 != 32433`. Load-bearing, not
  defensive; pinned by `test_within_batch_duplicates_do_not_raise`.

## The real conflict target — VERIFIED

The patch assumed `(chain_product_id, store_id, price_date)`. Verified
against the real schema in `service/db/psql.sql`:

```sql
CREATE TABLE IF NOT EXISTS prices (
    ...
    UNIQUE (chain_product_id, store_id, price_date)
);
```

(psql.sql:139-161). No other UNIQUE constraint, `ADD CONSTRAINT`, or unique
index on `prices` exists anywhere in the schema SQL (grep for
`UNIQUE|ADD CONSTRAINT|CREATE.*INDEX` over `service/db/*.sql`; the only
price-related hits are this constraint, `chain_prices`' own
`UNIQUE (chain_product_id, price_date)`, and non-unique indexes). So the
patch's conflict target is **correct as-is** — no adaptation of the target
was needed. The adaptation that WAS needed is the column set (below) and the
line offsets (the patch hunk targeted line ~687; the real site is line ~793
in current main because commit b12bccb added provenance columns and cr#123
landed after the patch was drafted — `git apply --check` fails, confirmed).

## Provenance-column decision

The current INSERT column list includes `source_file, source_row,
published_date, source_url` (added by crawler #110 / cjena-hr#660, per
psql.sql comments and tests/test_provenance_db.py). The patch's DO UPDATE
column set predates them.

**Decision (conservative, per lane guidance): DO UPDATE only the
price-bearing columns** — `regular_price, special_price, unit_price,
best_price_30, anchor_price, available, special_sale_type,
anchor_price_date`. The four provenance columns keep their **first-import**
values on conflict.

Rationale: the schema (psql.sql:153-159) documents the provenance columns as
"where the price came from" with no statement that they track the latest
import; the importer's own summary semantics (tests/test_provenance_db.py)
treat them as per-import metadata. Overwriting them on a price-only
correction would rewrite history ("which file said 5.55?") with no schema
intent behind it. The choice is pinned by a test
(`test_provenance_columns_kept_on_conflict`) and documented in the SQL
comment so a future lane can flip it deliberately if the schema ever
declares provenance-tracks-latest.

`service/db/import.py` — `PriceImportSummary` docstring (cjena-hr#688,
docstring-only edit, no logic change): the stale "add_many_prices is ON
CONFLICT DO NOTHING, so a re-import of unchanged data inserts nothing"
claim now names the guarded `DO UPDATE ... WHERE ... IS DISTINCT FROM`
mechanism and states rowcount = inserted + updated (unchanged rows are a
no-op and excluded from the count).

## Tests

New file `tests/test_reimport_31_686.py` (6 tests), following the existing
patterns (tests/_db_provision.py scratch provisioning with SKIP-when-no-
postgres + CJENA_REQUIRE_DB=1 fail-closed; single-`asyncio.run` DB work
because asyncpg pools are loop-bound, as in tests/test_provenance_db.py):

1. `test_add_many_prices_has_guarded_do_update` — offline, always runs:
   SQL-text assertions (conflict target, DO UPDATE over exactly the
   price-bearing columns, IS DISTINCT FROM guard, no bare DO NOTHING, no
   provenance overwrite).
2. `test_reimport_changed_price_applies_correction` — (a): re-import with a
   changed price → rowcount 1 and stored value is the correction.
3. `test_unchanged_reimport_is_noop` — (b): identical re-import → rowcount
   0, value intact, **xmin unchanged** (proves no row version / no UPDATE
   fired).
4. `test_provenance_columns_kept_on_conflict` — (c): corrected re-import
   updates the price but provenance stays at first-import values.
5. `test_mixed_batch_counts_only_changed_rows` — (d): batch of unchanged +
   changed + new row counts exactly 2.
6. `test_within_batch_duplicates_do_not_raise` — duplicate conflict keys in
   ONE batch must not raise CardinalityViolationError; the first row wins
   (old DO NOTHING semantics) and the batch counts 1.

### Test results

Green run (postgres 18.6 reachable via `sudo -u postgres`; fail-closed):

```
$ CJENA_REQUIRE_DB=1 uv run --frozen pytest -q -o addopts= tests/test_reimport_31_686.py
......                                                                    [100%]
6 passed in 25.85s
```

(full output: evidence/reimport-fork-686/green-run.log)

Falsification — with the fix stashed (pre-fix bare DO NOTHING),
evidence/reimport-fork-686/red-prefix-run.log:

```
FAILED tests/test_reimport_31_686.py::test_add_many_prices_has_guarded_do_update
FAILED tests/test_reimport_31_686.py::test_reimport_changed_price_applies_correction
FAILED tests/test_reimport_31_686.py::test_provenance_columns_kept_on_conflict
FAILED tests/test_reimport_31_686.py::test_mixed_batch_counts_only_changed_rows
4 failed, 2 passed in 10.98s
```

4 of 6 fail pre-fix. The two that pass under both are honest non-
discriminators: `test_unchanged_reimport_is_noop` (DO NOTHING also skips
unchanged rows) and `test_within_batch_duplicates_do_not_raise` (bare DO
NOTHING tolerated within-batch duplicates). The discriminating tests are
the changed/mixed ones, which fail pre-fix because the correction is
silently discarded (rowcount 0, stale value kept). The dedupe's
necessity is separately evidenced by the full-suite prefix run:
`tests/crawler/store/test_deichmann.py` and `test_europa92.py` failed
with `CardinalityViolationError: ON CONFLICT DO UPDATE command cannot
affect row a second time` (evidence/reimport-fork-686/full-suite-prefix-
run.log) and pass after the dedupe (re-run: `2 passed in 454.02s`).

## Checks

- `uv sync --frozen` — ok.
- `uv run --frozen ruff check` — "All checks passed!" (whole repo).
- New test file: `6 passed` (evidence/reimport-fork-686/green-run.log).
- Targeted import-related subset (deichmann, europa92, auto_hrvatska,
  babycenter, bauhaus, hocu_knjigu, skolska_knjiga, provenance_db,
  freshness_import, service/db/test_import): `98 passed in 427.04s`.
- Full suite (fail-closed, CJENA_REQUIRE_DB=1):

```
1476 passed, 7 skipped, 17 warnings in 1065.62s (0:17:45)
```

(full output: evidence/reimport-fork-686/full-suite-final.log; the earlier
prefix run with 2 failures is kept at
evidence/reimport-fork-686/full-suite-prefix-run.log — those two failures
are the CardinalityViolationError the dedupe fixes.)

## Files touched (all within lane ownership)

- `service/db/psql.py` (the fix)
- `service/db/import.py` (docstring only, cjena-hr#688)
- `tests/test_reimport_31_686.py` (new tests)
- `evidence/reimport-fork-686/{green-run.log,red-prefix-run.log,full-suite.log}`
- `reimport-fork-686-report.md` (this file)

Nothing else touched; no demo units, no ports :3210/:8125/:8123/:8126/:8130/
:8131/:8001.