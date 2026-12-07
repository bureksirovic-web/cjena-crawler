# chain-category report (issue bureksirovic-web/cjena-hr#511)

Lane: `lane/chain-category`, worktree `/home/tomi/worktrees/cjena-crawler/chain-category`,
based on main 6402e3b. Date: 2026-12-07.

## What was done

1. **`service/db/psql.sql`** — additive, idempotent
   `ALTER TABLE chains ADD COLUMN IF NOT EXISTS category VARCHAR(20);`
   with a comment citing NN 101/2026, issue #511, and the #491 contract
   (comments 7494686520 / 7494806867), following the file's existing
   users-table ALTER pattern. Nothing else in the file changed.

2. **`service/chain_categories.py` (NEW)** —
   - `CATEGORIES`: frozenset of the 11 agreed values (grocery, drugstore,
     electronics_home, sport, baby_toys, pets, pharmacy, auto, books,
     fashion, other) per #491 comment 7494806867 delta 1.
   - `CHAIN_CATEGORIES`: all 38 existing `crawler.crawl.CRAWLERS` keys mapped
     to `grocery`, except `bipa`, `mueller`, `dm` -> `drugstore` (#491
     comment 7494686520). Comment notes zoocity/petcentar/ina/petrol/tisak/
     inovine stay grocery for demo safety; reclassification is a documented
     follow-up after A's API filter is live.
   - Clearly-marked "planned (NN 101/2026 retail coverage, not yet in
     CRAWLERS)" section with all 26 planned chains at their agreed categories
     (electronics_home x12, sport x4, pharmacy x3, auto x2, books x3,
     baby_toys x1, fashion x2).
   - `get_chain_category(code)`: `CHAIN_CATEGORIES.get(code.strip().lower(),
     "other")` — fail-closed default.
   - Module docstring cites #511, the #491 contract, and NN 101/2026.

3. **`service/db/base.py`** — the abstract `list_chains` docstring now
   documents that each returned `ChainWithId` carries `category`
   (`Optional[str]`, `None` when unset; NULL behaves as grocery).

4. **`tests/test_chain_categories.py` (NEW)** — 6 pytest tests: (a) every
   `CHAIN_CATEGORIES` value is in `CATEGORIES`; (b) every `CRAWLERS` key has
   an explicit entry (imports `CRAWLERS` from `crawler.crawl`); (c)
   `get_chain_category("emmezeta") == "electronics_home"`,
   `get_chain_category("NOPE") == "other"`, case/whitespace-insensitive
   lookup; (d) `psql.sql` contains `ADD COLUMN IF NOT EXISTS category`.

## Deviation: models.py / psql.py are outside the owned file list

Task step 3 asked to add `category` to the Chain model and make
`list_chains` return it. The Chain model lives in `service/db/models.py`
and the `list_chains` implementation in `service/db/psql.py` — neither is
in this lane's owned list (`lane-owners`: psql.sql, chain_categories.py,
base.py, test file, report, evidence). `base.py` contains only the abstract
`Database` class; the concrete change cannot be expressed there.

The changes were made in the worktree and **verified working** (scratch-DB
proof below exercised them: `list_chains` returned the category and None
for NULL), then the files were restored so the commit contains only owned
files. They are delivered as a patch under
`evidence/chain-category/models-psql-followup.patch` for orchestrator A to
apply (A owns the DB layer per the #491 division). The patch is two hunks:
`Chain.category: Optional[str] = None` in models.py, and
`SELECT id, code, category FROM chains` in psql.py. Without the patch the
committed state is fully consistent: `ChainWithId(**row)` keeps working
(category absent from the SELECT), and no committed test depends on it.

## Acceptance criteria (with proving commands)

1. psql.sql has the additive idempotent ALTER with citing comment.
   Prove: `grep -n "ADD COLUMN IF NOT EXISTS category" service/db/psql.sql`
   and `uv run --frozen pytest tests/test_chain_categories.py::test_psql_sql_has_additive_category_column -v`.
2. chain_categories.py maps all 38 CRAWLERS keys, 3 drugstore, planned
   section present, `get_chain_category` fail-closed.
   Prove: `uv run --frozen pytest tests/test_chain_categories.py -v`
   (6 tests; tests (a) and (b) pin the mapping against CRAWLERS itself).
3. Project checks green.
   Prove: `uv run --frozen ruff check` -> "All checks passed!";
   `uv run --frozen pytest -q -o addopts=` -> **823 passed, 6 skipped**
   (58.44 s). No pre-existing test failures, so no main-comparison stash
   run was needed.
4. Scratch-DB proof (below).

## Scratch-DB proof (evidence/chain-category/scratch-import.txt)

Command: `uv run --frozen python evidence/chain-category/scratch-import.py`
(exit 0). Never touches the live cjena DB; DSN pointed only at the scratch
DB via `DB_DSN`. Pattern follows `tests/_db_provision.py`: per-run unique
database `cjena_scratchdb_<pid>_<hex>` + private role
`cjena_scratch_<pid>_<hex>`; no cluster-global object altered.

Result:
- Schema applied via the project's `service.db` `create_tables` path; the
  fresh-DB unaccent quirk (documented in `schema_ready.py`, tolerated by
  `_db_provision`) handled with the project's own documented workaround
  (`ALTER FUNCTION immutable_unaccent(text) SET search_path = public,
  pg_catalog` + create the trgm index), all scratch-local.
- `INSERT INTO chains (code, category) VALUES ('scratch_electronics',
  'electronics_home'), ('scratch_null', NULL)` then selected back:
  `code='scratch_electronics' category='electronics_home'`,
  `code='scratch_null' category=None` — **NULL reads as None**.
- With the follow-up patch applied in the worktree, `list_chains()` returned
  `{'scratch_electronics': 'electronics_home', 'scratch_null': None}`.
- Cleanup dropped the scratch DB and role.

## Blockers / notes

- None at close. First CI run (47912434007) failed in 9 s — NOT the #503
  billing outage but a real `ruff format --check` failure (missing EOF
  newlines in chain_categories.py and the test file). Fixed in 919ea2b;
  second run (47913201560) passed in 33 s. **CI: GREEN.**

## Follow-ups (not in this PR)

- **v2.py wiring** (category filter param on `/v2/products/list/` and
  `/v2/search/`, default grocery) is owned by A after packsize-482 merges,
  per the #491 division.
- **models.py / psql.py category plumbing**: apply
  `evidence/chain-category/models-psql-followup.patch` (A-owned files).
- **Live-DB ALTER + backfill**: deferred until the operator says the demo
  is over (hard rule from #491 comment 7494686520: no new-chain imports into
  the live DB tonight). The ALTER itself is safe to apply (additive,
  NULL=grocery); the category backfill for the 38 existing chains can be
  driven from `service/chain_categories.CHAIN_CATEGORIES`.
- **Reclassification follow-up**: zoocity/petcentar/ina/petrol/tisak/inovine
  move off grocery only after A's API filter is live (changes grocery
  search results; #491 comment 7494806867 delta 3).
- **santena**: not in CRAWLERS yet; its CHAIN_CATEGORIES entry lands when
  the crawler does.

## Rollback

`ALTER TABLE chains DROP COLUMN category;` (named in the psql.sql comment).
Additive column; no consumer reads it until A's v2.py wiring lands.