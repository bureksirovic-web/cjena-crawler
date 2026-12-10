# EXPLAIN evidence — issue #169 town-search price scope (PR #238)

Generated 2026-12-10 on the rig's local PostgreSQL 18.6 from the
deterministic fixture in `tests/test_search_price_scope_169.py` (schema
`service/db/psql.sql` + `service/db/cjena_schema.sql` + the test's `_SEED`,
90 daily price rows per listing/store). The endpoint SQL was captured live
from `GET /v2/search/?q=mlijeko&town=djakovo&date=2026-12-10&limit=24`
against that fixture and re-run with `EXPLAIN (ANALYZE, BUFFERS)` after
`SET jit = off` (the same setting the endpoint applies for town-scoped
searches). No numbers were edited or fabricated; these are raw captures.

## Files

- `explain-legacy-antijoin.txt` — pre-#169 correlated anti-join form
  (`NOT EXISTS` over the price history). The plan shows the anti-join
  reading the FULL per-store history to prove newest-row status:
  `Index Scan ... rows=89.50 loops=2` on the history side plus
  `Index Only Scan ... rows=46.75 loops=179` for the `NOT EXISTS` probe.
  Execution Time: 3.677 ms on the 2-store fixture.
- `explain-optimized-lateral-probe.txt` — shipped form (`CROSS JOIN
  LATERAL ... ORDER BY price_date DESC LIMIT 1`). The plan shows
  `Index Scan Backward using
  prices_chain_product_id_store_id_price_date_key` reading exactly
  `rows=1.00 loops=2` — one reverse-date probe per scoped store, no
  history scan. Execution Time: 1.815 ms on the same fixture.

## What this demonstrates (and what it does not)

- Demonstrates: the optimized form uses the EXISTING unique
  `(chain_product_id, store_id, price_date)` index (no new index was
  created — plan criterion 4), stops at the newest row per store, and
  removes the history-scanning anti-join.
- Does NOT demonstrate: production-scale latency. The fixture is
  deliberately small (12 listings × 2 stores × 90 days); its absolute
  milliseconds are not production numbers. The production-sized p50
  criterion is tracked separately as a post-deploy verification step in
  `plan-169-speed.md` (acceptance criterion 2), because the production
  API at 127.0.0.1:8126 still runs the pre-fix code (prod-v0.1.4) and no
  production-sized read-only acceptance DSN was available to this lane.

## Pre-fix production baseline (read-only GET probes, 2026-12-10)

`prod-baseline-prefix.txt` records wall-clock times for the ten fixed
staple queries in `djakovo` and `zagreb` against the LIVE production API
(127.0.0.1:8126, GET only, pre-fix code). Result: overall p50 0.698 s,
djakovo p50 0.153 s, zagreb p50 1.818 s, max 7.737 s — consistent with
issue #169's ~0.8 s per-query report and confirming the deployed code is
the pre-fix anti-join form. This baseline is the comparison point for the
post-deploy probe.
