# geo-migration-177 report (lane 3: schema migration + incremental backfill)

Issue: bureksirovic-web/cjena-crawler#177 — store map locations.
Contract: /home/tomi/Research/jobs/2026-12-06-cjena-hr/geo-177-contract.md.
Branch: lane/geo-migration-177. Hard rules honoured: staging/scratch only,
never prod; read-only inspection via cjena_ro; no invented Croatian prose.

## What this lane built

1. **Migration** `service/db/geo_migration_177.sql` — idempotent
   `ALTER TABLE public.stores ADD COLUMN IF NOT EXISTS` for `geo_source`,
   `geo_quality` and `county` (all TEXT, nullable, no default — existing
   rows stay NULL). Allowed values enforced by CHECK constraints added
   inside a `DO` block guarded by a `pg_constraint` lookup (ADD CONSTRAINT
   has no `IF NOT EXISTS`):
   - `geo_source IN ('chain','geocoder','town')`
   - `geo_quality IN ('exact','street','town')`
   - `county IN` the 21 official Croatian county-level units (20 županija +
     Grad Zagreb) — verified to match `cjena.towns.county` exactly
     (measured 2026-12-08). NULL passes (CHECK with NULL is satisfied).
   The OPERATOR applies it to prod; this lane did not touch prod. Rollback
   statements are documented in the file header.

2. **`service/db/schema_ready.py`** — `REQUIRED_COLUMNS` now lists
   `("stores","geo_source")`, `("stores","geo_quality")`, `("stores","county")`
   with a comment marking them as the documented fork-side exception to the
   "derived from psql.sql at the pin" rule. Existing structure/docstring kept;
   the MAINTENANCE paragraph gained one sentence naming the exception.
   Effect: an importer bootstrap against a DB without the migration now
   fails loudly (`SchemaNotCurrent`) instead of silently accepting a stale
   schema — proven by `tests/test_schema_geo_177.py`.

3. **Incremental job** `ops/geo_backfill.py`:
   - pending set = `(lat IS NULL OR lon IS NULL) AND geo_source IS NULL`
     → re-runs process NEW stores only (acceptance #5); rows with existing
     coords are never touched, rows already processed are never redone,
     rows where every source failed stay NULL and are retried next run.
   - source order per store: (a) lane-1 chain locator
     (`crawler.store.locator.fetch_chain_locator`, matched on store code
     then normalized address) → `geo_source='chain'`, `geo_quality='exact'`;
     (b) lane-2 geocoder (`crawler.store.geocoder_client.geocode` on
     `address`) → `geo_source='geocoder'`, quality = the result's hint when
     it is one of exact|street|town else the conservative default
     `'street'`; (c) town centroid from `cjena.towns` (city normalized)
     → `geo_source='town'`, `geo_quality='town'` — FLAGGED, never used for
     nearest-store ranking.
   - lanes 1/2 imports are DEFENSIVE (`try/except ImportError` +
     `getattr`): on this branch neither module exists yet, the job skips
     them gracefully and still runs with the town fallback; tests inject
     fakes, so the job is testable before those branches merge. Both sync
     and async fetcher shapes are tolerated. Update 2026-12-09: lane 1
     (crawler/store/locator.py) merged via PR #197 (main 1feea22); this
     branch rebased onto it — `ty check` resolves the import, all 21
     tests still green. Lane 2 (geocoder) still pending.
   - bbox validation: every candidate coordinate must be inside the
     Croatia bbox lat 42.4–46.6, lon 13.4–19.5 before it is written;
     out-of-bbox coords are rejected and the next source tried.
     `--validate` re-checks all stored coords (read-only, exit 1 on
     violations).
   - county fill: every store with `county IS NULL` and a city gets
     `cjena.towns.county` (matched on normalized name, preferring towns
     with coords).
   - guards: DSN required (`--dsn`/`CJENA_GEO_BACKFILL_DSN`, no default —
     a silent fallback could point at live cjena); dry run is the DEFAULT
     (one transaction, rolled back; counts printed); `--apply` commits;
     `--apply` refuses role `cjena_ro`; refuses to run when the migration
     columns are absent and names the migration file.
   - spot-check mode (`--spot-check N --spot-out FILE`, read-only): writes
     a CSV sample of N random stores with coords for the operator/lane to
     verify against a second source (acceptance #3 setup).

## COUNTY GAP — decision (acceptance #4)

**Added `county` in the migration and populate it from `cjena.towns.county`
— no static city→county list, no follow-up issue needed.**

Reasons (measured, evidence/geo-migration-177/db-measurements.txt):
- `cjena.towns` already carries `county` for **all 6,791 towns**
  (21 distinct values = 20 županija + Grad Zagreb, exactly the official
  set), and 6,397 towns have coords.
- A hand-curated city→county list would cover at most the ~1,113 distinct
  store cities and risks invented data (hard rule: no fabrication). The
  towns table is the existing source of truth in the same DB.
- Of the 3,010 coordinate-less stores: **2,928** have a city that matches
  a town row with a county; **45** have a city with no county-matching
  town row (stay NULL, retried when towns data grows); **37** have no
  city at all.
- The column is added in the migration (pure DDL, like everything else in
  service/db/) and populated by the job (data), keeping the split clean.
- The CHECK constraint on `county` documents the allowed value set and
  guards against typos at write time.

## Acceptance coverage

| # | acceptance | status |
|---|-----------|--------|
| 1 | new columns + migration PR; operator applies to prod | DONE (this PR; operator step documented) |
| 2 | ≥95% exact/street coords; per-chain table in PR | PARTIAL — needs lanes 1+2 data. See expected coverage below. |
| 3 | spot check 30 stores vs second source, median <300 m, none >2 km | SCRIPT READY (`--spot-check`); the operator/lane runs it after lanes 1/2 merge and backfill is applied. |
| 4 | bbox + county validation | bbox: enforced on write + `--validate` report; existing stored coords measured inside bbox (lat 42.52–46.53, lon 13.52–19.38 ⊂ 42.4–46.6 / 13.4–19.5). county: column added + populated from towns (2,928/3,010 matchable). |
| 5 | re-run after every crawl, new stores only | DONE — proven by `test_incremental_rerun_processes_only_new_stores`. |

### Expected coverage for acceptance #2 (needs lanes 1+2 merged)

Per-chain missing counts (measured 2026-12-08): studenac 1035, konzum 396,
ina 391, ntl 343, petrol 202, gavranovic 177, plodine 154, spar 141,
kaufland 54, eurospin 45, trgovina-krk 18, ribola 15 (+ long tail).
- Lane 1 (Konzum + NTL first) covers 739 of the 3,010 with chain-exact
  coords when their locators resolve.
- Lane 2 (geocoder) is the mass path for the rest.
- Town fallback alone would flag up to 2,880 stores `geo_quality='town'`
  (stores whose city matches a town with coords) — that is NOT ≥95%
  exact/street, so lanes 1+2 are required to reach the 95% bar. With both
  lanes working on addresses (every store has one), ≥95% exact/street is
  plausible; the exact share is measured only after they merge and the
  backfill runs against staging. This lane's job is the wiring; the
  coverage number is lanes 1+2's data.

## Tests

- `tests/test_schema_geo_177.py` (7): migration applies on psql.sql schema;
  idempotent (second application adds no duplicate constraints); CHECK
  constraints enforce allowed values and permit NULL; REQUIRED_COLUMNS
  lists the new columns; schema reported not-current WITHOUT the migration;
  current AFTER it.
- `tests/test_geo_backfill_177.py` (14): source order chain→geocoder→town;
  town rows flagged `town`/`town`; incremental re-run processes only the
  NEW store; dry run writes nothing; out-of-bbox geocoder coord rejected
  and town fallback used; county populated from towns; `--validate`
  detects an injected out-of-bbox row (exit 1) and passes a clean DB
  (exit 0); refusal without the migration; refusal of cjena_ro with
  --apply; missing DSN → exit 1; defensive lane imports on this branch.
- All DB-backed tests use per-run scratch DBs (`tests/_db_provision.py`,
  `cjena_scratchdb_*` with private roles) — the live cjena DB is never
  written by tests. Offline tests always run; DB tests skip visibly
  without postgres (CJENA_REQUIRE_DB=1 fails closed).
- Result: 21 passed, 0 failed (CJENA_REQUIRE_DB=1, PostgreSQL 18.6).
  Full-suite gate: the lane-done run's own check log
  (`.git/worktrees/geo-migration-177/lane-check.log` in the shared git dir)
  records `uv run --frozen ruff check && uv run --frozen pytest -q` over the
  committed bytes; that run is the push gate. Note: the rig ran 40+
  concurrent pytest sessions during this lane; one unrelated
  `test_register_contacts.py::test_response_contract_keys` failure observed
  under that load re-passed in isolation (load flake, not this diff — this
  diff touches no register/contacts code).

## Proving commands

```
uv sync --frozen
CJENA_REQUIRE_DB=1 uv run --frozen pytest -q -o addopts= \
    tests/test_schema_geo_177.py tests/test_geo_backfill_177.py   # 21 passed
uv run --frozen ruff check && uv run --frozen ruff format --check \
    ops/geo_backfill.py tests/test_geo_backfill_177.py \
    tests/test_schema_geo_177.py service/db/schema_ready.py
```

Operator steps (documented, not executed by this lane):
1. `sudo -u postgres psql -d cjena -f service/db/geo_migration_177.sql`
2. after lanes 1/2 merge: run the backfill dry first, then `--apply`
   against staging; re-run after every crawl (incremental).
3. `--validate` for the bbox report; `--spot-check 30 --spot-out ...`
   for the acceptance-#3 sample.

## Blockers / follow-ups

- None blocking this lane. Acceptance #2's ≥95% number and #3's spot-check
  run depend on lanes 1/2 merging (expected, by design — the contract
  says lanes compose at merge).
- 45 coordinate-less stores have a city with no county-matching town row;
  they stay NULL until towns data grows (documented, not fabricated).