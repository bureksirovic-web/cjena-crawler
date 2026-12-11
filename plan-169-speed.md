# Issue #169 — town-scoped `/v2/search/` price lookup

## Goal

Remove the `prices` lookup bottleneck from town-scoped product search without
changing the returned product IDs or ordering.

## Acceptance criteria

1. DONE (2026-12-10, fixture-scale). The repository contains before/after
   `EXPLAIN (ANALYZE, BUFFERS)` evidence for the representative town-price
   predicate in `evidence/search-price-scope-169/`: the pre-fix anti-join
   plan reads the full per-store price history (89.5 rows + 46.75 rows × 179
   loops in the `NOT EXISTS` probe), the shipped lateral probe reads exactly
   one row per scoped store via `Index Scan Backward` on the EXISTING unique
   `(chain_product_id, store_id, price_date)` index. No new index was
   created, so there is no "after it exists" state to show; criterion 4's
   no-redundant-index requirement is what holds. Raw captures, not edited.
2. REVISED 2026-12-10 — post-deploy verification step, NOT demonstrated in
   this PR. A production-sized p50 below 200 ms cannot be honestly measured
   read-only before the fix ships: the production API at 127.0.0.1:8126 runs
   the pre-fix code (prod-v0.1.4; measured baseline 2026-12-10: p50 0.698 s,
   max 7.737 s over the 20 staple queries, recorded in
   `evidence/search-price-scope-169/prod-baseline-prefix.txt`), no
   production-sized read-only acceptance DSN was supplied to this lane, and
   direct `psql` against the production DB is blocked. No numbers are
   fabricated. Verification after deploy of this PR, run read-only (GET
   only) against the production API:

   ```bash
   for town in djakovo zagreb; do
     for q in mlijeko kruh jaja ulje sol secer brasno riza tjestenina kava; do
       curl -s -o /dev/null -w "$town/$q %{time_total}\n" \
         "http://127.0.0.1:8126/v2/search/?q=$q&town=$town&limit=24"
     done
   done | tee /tmp/search-p50-$(date +%Y%m%d-%H%M).txt
   # then compute the p50 of the 20 timings:
   awk '{print $2}' /tmp/search-p50-<file>.txt | sort -n | \
     awk '{a[NR]=$1} END {if (NR%2) print "p50=" a[(NR+1)/2] "s"; \
          else print "p50=" (a[NR/2]+a[NR/2+1])/2 "s (n=" NR ")"}'
   ```

   Pass = overall p50 < 200 ms and no query above the pre-fix per-query
   worst case by a wide margin; compare against the recorded pre-fix
   baseline.
3. DONE. The test snapshots the result `(ean, order)` lists for all 20
   requests under both query shapes (legacy anti-join vs lateral probe) and
   asserts equality, and now pins the expected EAN per (town, staple)
   including the two exclusion cases (PR #238 review finding 2).
4. No redundant index is added: the existing unique
   `(chain_product_id, store_id, price_date)` access path is used by a
   newest-row probe. If profiling proves an additional index is necessary,
   it must be created with `CREATE INDEX CONCURRENTLY`, be idempotent, and
   document the exact concurrent-drop rollback.
5. Existing town availability semantics, including latest-row availability,
   remain unchanged; focused DB tests and the repository checks pass.

## Scope and ownership

- Replace the history-scanning price eligibility anti-join with a newest-row
  lateral probe over the existing unique index.
- Add an isolated DB-backed regression/performance test and checked-in
  explain evidence generated from its deterministic fixture.
- Do not change `service/basket_opt.py`, `cjena_etl/basket_opt.py`, runtime
  configuration, service units, credentials, or production data.

## Design to validate

The candidate query has a known `chain_product_id` and a small town-specific
`store_id` set. The existing unique index already supports a reverse date scan
for that exact pair. The costly part is the correlated anti-join, which must
inspect history before it proves that a row is the latest. Replace it with one
`ORDER BY price_date DESC LIMIT 1` lateral lookup per scoped store, then apply
the existing availability/effective-price predicates to that latest row. The
test must demonstrate the same product IDs/order and an index-backed plan on a
realistic fixture.

## Rollback

Revert the single query fragment in `service/routers/v2.py`; no schema or data
change is made. If a later profile adds an index, its migration must provide a
concurrent-drop rollback separately.

## Lane split and estimate

- Read-only profiling/design review: 20 minutes, 0 paid tokens.
- Implementation and focused verification: 45 minutes, 0 paid tokens.
- Full local checks: 20 minutes, 0 paid tokens.
- Expected total: 85 minutes wall-clock, 0 paid tokens, 0 local agent-hours
  beyond this session.

## Close-out

Initial lane actuals: approximately 35 minutes wall-clock, 0 paid tokens.
The focused structural regression passed; at that time the
PostgreSQL-backed 20-request matrix could not run because the lane workspace
had no reachable local PostgreSQL service.

PR #238 review lane (2026-12-10, fix-238-169): the rig's local PostgreSQL 18.6
IS reachable, so the 20-request matrix now runs and passes with the expected-
EAN contract pinned per (town, staple) plus the two exclusion cases (review
finding 2). Real `EXPLAIN (ANALYZE, BUFFERS)` captures for both query forms
were generated from the deterministic fixture and checked in under
`evidence/search-price-scope-169/` (criterion 1). The production-sized p50
criterion was revised to a post-deploy verification step with the exact probe
command, because the production API still runs pre-fix code and no
production-sized read-only acceptance DSN was available; the measured pre-fix
production baseline (p50 0.698 s over the 20 staple queries) is recorded in
the same evidence directory. No EXPLAIN output or latency number was
fabricated.
