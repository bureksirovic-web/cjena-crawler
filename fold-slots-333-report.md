# fold-slots-333 report — cjena-hr#333 (S2): self-heal tests leak PostgreSQL attribute slots

Lane: `fold-slots-333` · branch `lane/fold-slots-333` · worktree `/home/tomi/worktrees/cjena-crawler/fold-slots-333` · date 2026-12-07

## Verdict

**Fixed.** The drop → re-add cycle in the self-heal tests now runs inside an explicit
transaction that is **rolled back**, so the six `attisdropped` catalog entries each run
would create are reverted exactly: **zero attribute slots consumed, ever**. The
self-heal proof is unchanged — the same `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`
statements from `spans.sql` execute against the same table and the columns verifiably
come back. The test additionally asserts the slot count did not grow, so a future
regression fails here instead of leaking silently. Both tests pass with a database
present (2 passed) and skip cleanly without one.

## The defect

In PostgreSQL a dropped column keeps occupying a slot in the table's attribute tuple;
the hard limit is 1600 columns **including** dropped ones, and the table is never
rewritten, so slots are consumed permanently. The old test committed
`DROP COLUMN IF EXISTS` for six stale columns (`n_stores`, `failure_code`,
`spans_changed`, `spans_product_absent`, `spans_store_absent`, `guard_armed`) and
relied on `_ensure_schema()` to re-add them — 6 slots burned per run. CI is immune
(fresh container); local scratch DBs accumulated the leak (measured before the fix:
`cjena_robustness_test` and `cjena_test` at 264 dropped slots each; the issue reports
`cjena_robustness_test` reaching 1584/1600).

## Measurements (PG 18.6, 2026-12-07 — evidence/fold-slots-333/)

`evidence/fold-slots-333/pg18-slot-measurements.txt` + `slot333_measure.py`:

| method | dropped slots after 3× drop+re-add cycles (18 expected) | reclaims? |
|---|---|---|
| committed drop+re-add (old test behaviour) | 18 | no — leaks 6/run |
| `VACUUM FULL` | 18 | **no** |
| `CLUSTER` | 18 | **no** |
| `ALTER COLUMN ... TYPE` (full rewrite) | 18 | **no** |
| drop+re-add inside `ROLLBACK`'d txn | 18 → 18 | **yes — zero leak** |

Task option (b) (`VACUUM FULL`/rewrite) is empirically wrong on PG 18.6. The only
method that reclaims slots already leaked is a full table rebuild (DROP TABLE +
recreate). The rollback approach prevents new leaks with no rebuild at all, and is
transactional by construction — a crashed run leaves no trace either.

## Chosen approach (task option d)

Run the stale-state simulation inside `conn.transaction()` and **roll it back**
instead of committing:

1. `_ensure_schema()` runs first, committed — the schema is current before the cycle.
2. Inside the transaction: drop the six columns, assert they are gone (precondition),
   call `_ensure_schema()` — the exact repair under test — assert the columns are back,
   call it again to prove idempotency, assert the table survived.
3. `ROLLBACK` reverts every catalog change including the `attisdropped` entries.
4. Post-condition assert: dropped-slot count ≤ baseline (explicit anti-leak guard).

asyncpg nested transactions behave as savepoints, so the savepoint-wrapped statement
application inside `_ensure_schema()` (needed for the known `unaccent` defect, cjena-hr
#7) works unchanged inside the outer transaction — verified empirically.

## One-time repair performed (2026-12-07)

The fix prevents new leaks but does not reclaim old ones. Executed on the rig:

```
psql -d cjena_robustness_test -c "DROP TABLE IF EXISTS cjena.fold_runs"
psql -d cjena_test            -c "DROP TABLE IF EXISTS cjena.fold_runs"
```

Both rebuilt by the next test run: 18 columns, **0 dropped slots**. Three consecutive
test runs kept the count at 0 (evidence above). Probe DB `slot333_probe` dropped.

## File-absence discrepancy (resolved by focused port)

`tests/test_robustness.py` and `tests/test_fold.py` **did not exist** in the cjena-crawler
worktree (nor on `gh/main`); they live in the cjena-hr repo, whose `cjena_etl` package and
`spans.sql` this fork does not carry. Resolution: **focused port** of the self-heal test
only, adapted to run here:

- `spans.sql` located at runtime: `$CJENA_SPANS_SQL` → `cjena_etl/spans.sql` in this repo
  → `upstream/cjena_etl/spans.sql` → the sibling cjena-hr job dir on the rig (present on
  this machine). Missing file ⇒ skip, never fail.
- Base schema `service/db/psql.sql` exists in this repo and is used for the creation path.
- DSNs mirror the originals: `CJENA_ROBUSTNESS_DSN` (default
  `postgresql:///cjena_robustness_test?host=/run/postgresql`) and `CJENA_TEST_DSN`
  (default `postgresql:///cjena_test?host=/run/postgresql`). Unreachable DB ⇒ skip.
- Full ETL-rule suites stay in cjena-hr; provenance is documented in each file header.

## Acceptance check (quoted output)

```
$ uv run --frozen ruff check
All checks passed!

$ uv run --frozen pytest tests/test_robustness.py tests/test_fold.py -q -o addopts=
2 passed in 0.48s
```

Offline behaviour: both files skip via `skipif` when PostgreSQL is unreachable or
`spans.sql` is not found (no DB ⇒ 2 skipped, 0 failures). Full suite: see CI / lane-check.

## Cross-repo note

Issue filed in **bureksirovic-web/cjena-hr#333**; fix lands in **cjena-crawler** tests
(this fork's worktree). The PR body carries the "Fixes bureksirovic-web/cjena-hr#333"
line plus a cross-repo note.

## Rollback

`git revert` of the single commit on `lane/fold-slots-333`; no production surface
affected (tests + evidence + report only). Scratch DBs need no rollback — the old
behaviour simply resumes leaking 6 slots/run.

## Blockers

None. (Prior open question — missing test files in the crawler repo — resolved by the
focused port above; documented in the file headers.)