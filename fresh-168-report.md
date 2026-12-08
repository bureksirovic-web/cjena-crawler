# fresh-168 report — /v2/freshness/ speed (Fixes bureksirovic-web/cjena-hr#168)

S2 (Speed). `/v2/freshness/` took ~4.9 s because it recomputed
`max(price_date)` per chain with a parallel sequential scan of
`public.prices` (45,677,879 rows, 7 GB) on EVERY call. Measured with
`EXPLAIN ANALYZE` on the live DB (read-only): **4887.585 ms** — Parallel Seq
Scan on prices + Parallel Hash Join on chain_products. This lane makes the
endpoint read a one-row-per-chain summary instead.

## Fix (additive, surgical, zero-downtime deploy order)

New table `cjena.chain_latest_price (chain_id PK REFERENCES public.chains,
latest_price date NOT NULL)` — one row per chain, the newest price date the
chain has published. The endpoint reads it (a PK lookup) instead of the
grouped scan; the legacy grouped scan is kept VERBATIM as `_FRESHNESS_LEGACY_SQL`
and runs as a fallback whenever the summary is missing or unseeded.

- **service/db/migrations/2026-12-08_chain_latest_price.sql** — additive
  `CREATE TABLE IF NOT EXISTS` + conditional `GRANT`s (cjena_ro SELECT,
  cjena_rw SELECT/INSERT/UPDATE). Idempotent; safe to re-run.
- **service/db/import.py** — `CHAIN_LATEST_PRICE_UPSERT_SQL` (monotone
  GREATEST upsert) + `update_chain_latest_price()`, called from
  `process_chain` right after `record_freshness`, only when the file
  published prices (`summary.declared > 0`). Best-effort: a failure is
  logged, never rolls back the committed prices.
- **service/routers/v2.py** — `_FRESHNESS_SUMMARY_SQL` (LEFT JOIN
  `cjena.chain_latest_price`, same fold_runs LATERAL + gate_verified logic,
  plus a raw `summary_price` detection column). `freshness()` tries the
  summary first, catches `UndefinedTableError`/`InsufficientPrivilegeError`,
  and falls back to the legacy query when the table is missing OR no row
  carries a non-NULL `summary_price` (empty/unseeded). The legacy path keeps
  the #860 10 s `statement_timeout` override.
- **scripts/backfill_freshness.py** — `seed_chain_latest_price()` seeds the
  summary from the authoritative per-chain max (`PLAN_SQL`) using the
  importer's upsert (single source of truth); graceful skip when the table
  is absent; dry-run default, `--apply`.
- **.github/workflows/ci.yml** — cjena_rw grant extended to
  `cjena.chain_latest_price` (cjena_ro already covered by
  `GRANT SELECT ON ALL TABLES IN SCHEMA cjena`).
- **service/db/cjena_schema.sql** — table + PK + FK added (CI/test fixture
  loader).

### Why GREATEST, and why a detection column

The summary holds ONLY the prices-side max (not fold_runs); `gate_verified`
still comes from the fold_runs LATERAL, and the served date is
`GREATEST(folded fold day, newest price day)` — the #763 semantics, unchanged.
The import upsert is monotone GREATEST (an import can only advance a chain's
newest date; prices are append-only per date), so a re-import of an older
file never regresses the summary.

The summary query is `FROM public.chains LEFT JOIN cjena.chain_latest_price`,
so it returns one row per chain EVEN when the table is empty — and then the
prices side is NULL for every chain, which would silently drop the #763
prices-only dates. The `summary_price` detection column lets the endpoint tell
"summary empty/unseeded" from "summary has data" and fall back in the former
case. (A first draft keyed the fallback off row count; that was wrong — the
LEFT JOIN always yields 36 rows.)

## Verification (evidence/fresh-168/)

Prod-size scratch DB `cjena_fix168_scratch` (prices restored from a prod
pg_dump: 45,677,879 rows, exact prod match; chains 36, chain_products 977,199,
fold_runs 36 — all match prod). Prod itself was only ever read (read-only).

- **Byte-identical (acceptance 2):** endpoint output on the summary path ==
  `old-ref-clean.txt` for all 36 chains (`code|date|t/f`; gate `t` only
  boso/konzum/ntl). The fallback path (summary table DROPPED) is ALSO
  byte-identical — rollback safety proven on prod-sized data.
- **p50 < 100 ms (acceptance 1):** **0.3–0.5 ms** over 5 calls on a pooled
  connection (query-only, comparable to the BEFORE measurement). ~10,000x
  faster than the legacy scan.
- **Migration additive + rollback (acceptance 3):** migration is
  `CREATE TABLE IF NOT EXISTS` + conditional GRANTs; rollback =
  `DROP TABLE IF EXISTS cjena.chain_latest_price;` + revert the endpoint to
  `_FRESHNESS_LEGACY_SQL` (kept verbatim). Nothing else references the table.
- **Tests (acceptance 4):** `tests/test_freshness_import.py` (import advances
  the summary; monotone; quiet day does not), `tests/test_freshness_summary.py`
  (summary path read; empty falls back; missing falls back; seeded == legacy
  triple-for-triple), `tests/test_freshness_backfill.py` (seed path). All green.
- Static: `uv run ty check` → All checks passed; `uv run ruff check .` → All
  checks passed; `uv run ruff format --check .` → 260 files already formatted.

## Rollback

`DROP TABLE IF EXISTS cjena.chain_latest_price;` and revert the endpoint to
`_FRESHNESS_LEGACY_SQL` (kept verbatim in service/routers/v2.py). Because the
endpoint falls back to the legacy query while the table is missing, the code
and the migration can land in EITHER order with no downtime; `git revert` of
this lane's commit is also a complete rollback (the migration is additive and
the legacy query is retained).

## Deploy order (free)

1. Merge/land the code (endpoint falls back to legacy while the table is
   missing/empty — served output unchanged).
2. Apply the migration as superuser:
   `sudo -u postgres psql -d cjena -f service/db/migrations/2026-12-08_chain_latest_price.sql`
3. Seed: `CJENA_BACKFILL_DSN=... uv run python scripts/backfill_freshness.py --apply`.
   The import hook keeps it current thereafter; the backfill can re-seed at any
   time (exact per-chain max, never stale).

## Not done (per brief)

- NOT merged, NOT pushed — local branch `lane/freshness-168` only; reported
  back to the orchestrator.
- Prod was never written (read-only); all DDL ran on `cjena_fix168_scratch`.