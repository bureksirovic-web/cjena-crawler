# cjena-hr#675 (S2) — provenance backfill for pre-#110 rows

Lane: `lane/backfill-675` (bureksirovic-web/cjena-crawler). Fixes
bureksirovic-web/cjena-hr#675.

## Feasibility verdict: PARTIAL

Probed 2026-12-08 against `/mnt/e/cjena/archive` (evidence:
`evidence/backfill-675/feasibility-probe.txt`).

The normalized `prices.csv` files inside the crawl archives do **not**
carry the four provenance columns added by crawler #110 (commit b12bccb,
cjena-hr#660 part 1). Both archives' headers stop at `anchor_price_date`:

```
store_id,product_id,price,unit_price,best_price_30,anchor_price,special_price,available,special_sale_type,anchor_price_date
```

`MANIFEST.sha256` maps archives to sha256 hashes only — no per-row
mapping — but the row index is directly computable from the CSV itself.

**Recoverable per row (2 of 4 fields):**

| field | value written |
|---|---|
| `source_file` | `"<zip-name>:<chain>/prices.csv"` (e.g. `2026-12-06.zip:lidl/prices.csv`) |
| `source_row` | 1-based data-row index within that `prices.csv` (header excluded) |

**Not recoverable (stay NULL — inventing values would be fabrication):**

| field | why |
|---|---|
| `published_date` | archives carry no retailer publication date |
| `source_url` | archives carry no source URL |

## What the script does

`ops/backfill_provenance.py` re-imports archived normalized CSVs and
writes provenance only:

- `INSERT ... ON CONFLICT (chain_product_id, store_id, price_date) DO
  UPDATE SET` touches **only** the four provenance columns, each
  `COALESCE`-guarded (a value already present is never replaced). Price
  columns and `price_date` are never in the SET list.
- The `DO UPDATE ... WHERE prices.source_file IS NULL AND
  prices.source_row IS NULL` guard restricts updates to rows whose
  provenance is entirely missing (the pre-#110 case) — this is also what
  makes re-runs idempotent.
- A key absent from `prices` is INSERTed (true re-import branch).
- Chain/store/product resolution mirrors `service/db/import.py` and is
  read-only against the target DB. Rows whose chain, store or product is
  absent are skipped and counted.
- Duplicate `(chain_product_id, store_id)` keys within one archive are
  deduplicated server-side (`DISTINCT ON ... row_order DESC`,
  last-occurrence-wins) so the upsert can never hit PostgreSQL's
  "cannot affect row a second time" error.

## Safe-default scope

The two demo-load archives only:

- `/mnt/e/cjena/archive/2026-12-06.zip`
- `/mnt/e/cjena/archive/2026-12-07.zip`

Positional CLI arguments **replace** the default pair for future runs
(`ops/backfill_provenance.py <more.zip> --apply`).

Note: `2026-12-07.zip` is present on disk but not yet recorded in
`MANIFEST.sha256` (last recorded 2026-12-06T23:08). The script reads the
zip directly and does not require the manifest.

## Guards

- DSN is **required** (`--dsn` or `CJENA_BACKFILL_DSN`). No fallback to
  `DB_DSN` / `service.config`, so the script can never silently target
  the live `cjena` DB.
- Dry run is the **default**: the whole archive is processed inside one
  transaction that is rolled back; exact counts are printed, nothing is
  written. `--apply` commits.
- HARD RULE (cjena-hr#675): test lanes must never point this script at
  the live `cjena` DB — verify against a scratch DB first.

## Scratch DB target (tests)

The regression tests provision **per-run scratch databases** via
`tests/_db_provision.py` `provision_scratch(with_schema=True)`:
database names `cjena_scratchdb_<pid>_<random>`, private role
`cjena_scratch_<pid>_<random>`, schema applied from
`service/db/psql.sql`. The live `cjena` DB is never touched. Tests SKIP
without a local postgres unless `CJENA_REQUIRE_DB=1` (fail-closed rig
mode). On this rig the DB-backed tests ran for real (postgres reachable
via `sudo -u postgres`).

## Files changed

- `ops/backfill_provenance.py` (new) — the one-off backfill script.
- `tests/test_backfill_provenance.py` (new) — regression tests.
- `evidence/backfill-675/feasibility-probe.txt` (new) — probe output.
- `backfill-675-report.md` (new) — this report.

No changes to `service/db/import.py` or `crawler/store/output.py`
(read-only for this lane). No other files needed; no `lane-owners`
append required.

## Test results

```
uv run --frozen pytest tests/test_backfill_provenance* -x -q
14 passed in 3.89s
```

Coverage (the four required cases plus guards):

- (a) backfill sets `source_file`/`source_row` on a pre-#110 row —
  `test_backfill_sets_source_file_and_row_on_pre110_row`.
- (b) does NOT overwrite existing non-null provenance or price values —
  `test_backfill_does_not_overwrite_existing_provenance_or_prices`.
- (c) idempotent (re-run = no-op) — `test_backfill_is_idempotent`.
- (d) price values unchanged — `test_backfill_price_values_unchanged`.
- Dry run writes nothing — `test_dry_run_writes_nothing`.
- Missing chain/store/product skipped and counted —
  `test_missing_chain_store_product_are_skipped`.
- Price row absent from DB is inserted —
  `test_price_row_absent_from_db_is_inserted`.
- Offline guards: DSN required, `DO UPDATE` SET list is exactly the four
  provenance columns, `price_date` in the conflict key never updated,
  archive-date parsing, `source_file` label format, cleaning mirrors.

## Rollback

The backfill is a reversible data op: provenance columns are additive
and `COALESCE`-guarded, so a bad run can be reverted by clearing the four
provenance columns for the affected `price_date` range (they were NULL
before). No price value or `price_date` is ever modified, so the price
data itself needs no rollback.