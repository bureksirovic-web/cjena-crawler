# provenance-db-660 report — DB prices provenance columns + importer populate (cjena-hr#660 part 1)

Lane: `lane/provenance-db-660` (worktree /home/tomi/worktrees/cjena-crawler/provenance-db-660), repo cjena-crawler.
Date: 2026-12-08. Scope: part 1 ONLY (DB columns + importer). Part 2 (v2 API exposure) is a separate follow-up.

## Verdict

DONE (part 1). 7/7 new tests pass; related suites (tests/service/db, freshness, codex fixes, db provision) pass; ruff check + format clean. Full suite run recorded below.

## What changed (owned files only)

### service/db/psql.sql
- `prices` CREATE TABLE: 4 new nullable columns — `source_file TEXT`, `source_row TEXT`, `published_date DATE`, `source_url TEXT`. `published_date` is DATE because the existing date columns in this schema are DATE (`price_date`, `anchor_price_date`) and crawler #110 emits `isoformat()` strings, which `clean_date()` parses with `date.fromisoformat`.
- Existing migration pattern followed: the same `ALTER TABLE prices ADD COLUMN IF NOT EXISTS ...` statement now also adds the four provenance columns, so databases predating #110 migrate in place.

### service/db/models.py
- `Price` dataclass: 4 new optional fields (`source_file`, `source_row`, `published_date`, `source_url`), all default `None`.

### service/db/import.py
- `process_prices` reads the four new columns from each normalized CSV row using the existing `.get(...) or ""` optional-column pattern; empty/missing cells become `None` (NULL in DB). Archives written before crawler #110 (no provenance columns in the header) import unchanged — `.get()` returns None, no crash.

### service/db/psql.py
- `add_many_prices`: temp table, `copy_records_to_table` tuple, and the `INSERT INTO prices(...)` column list all extended with the 4 provenance columns.

### service/db/schema_ready.py
- `REQUIRED_COLUMNS` extended with `("prices", "source_file")`, `("prices", "source_row")`, `("prices", "published_date")`, `("prices", "source_url")` so the privilege-refusal verification path (issue #58) checks the schema is actually current, per the file's own documented pattern.

### tests/test_provenance_db.py (new)
- (a) schema: psql.sql declares the 4 columns in both CREATE TABLE and the migration ALTER; `schema_ready` requires them.
- (b) importer populates provenance from a fixture CSV (offline fake DB): values land on the `Price` objects.
- (c) importer handles missing columns entirely (pre-#110 header) and empty cells: all fields None, no crash.
- Scratch-DB tests (tests/_db_provision.py pattern, SKIP without local postgres unless CJENA_REQUIRE_DB=1): a scratch DB built from psql.sql actually has the 4 columns (nullable, correct types: text/text/date/text); `add_many_prices` round-trips provenance values and stores NULL for a Price with none.

## Tests

- `tests/test_provenance_db.py`: 7 passed (offline tests always run; DB tests ran here because local postgres is reachable).
- Related: `tests/service/db tests/test_freshness_import.py tests/test_codex_fixes.py tests/test_db_provision_193.py` — 35 passed.
- ruff check: clean. ruff format: clean (uv.lock churn from `uv run` restored, not committed).
- Full suite (local, 2026-12-08): `uv run --frozen pytest -q` → 1433 passed, 7 skipped, exit 0.

## Do-not-touch compliance

- `service/routers/v2.py` untouched (part 2 — v2 API exposure — is a separate follow-up lane waiting for Codex PRs #83/#84 to land, per cjena-hr#660).
- `crawler/store/*.py` untouched (#110 columns already present after rebase onto gh/main containing c747023).
- Live cjena DB untouched: DB tests use per-run scratch provisioning only.
- Ports :3210/:3211/:8123/:8125 untouched.

## Blockers / notes

- The lane branch was behind gh/main (missing #110 and the CI postgres job #107); rebased onto gh/main before starting. No conflicts.
- Part 2 (expose provenance in v2.py so `getPriceProvenance()` returns real data) is blocked on Codex PRs #83/#84 ownership of service/routers/v2.py — file as a separate lane once those merge.