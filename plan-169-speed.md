# Issue #169 — town-scoped `/v2/search/` price lookup

## Goal

Remove the `prices` lookup bottleneck from town-scoped product search without
changing the returned product IDs or ordering.

## Acceptance criteria

1. The repository contains before/after `EXPLAIN (ANALYZE, BUFFERS)` evidence
   for the representative town-price predicate and demonstrates use of the new
   index after it exists.
2. The performance test records p50 below 200 ms for the ten fixed staple
   queries in both `djakovo` and `zagreb`, when run with the production-sized,
   read-only acceptance DSN supplied by the operator.
3. The same test snapshots `(id, order)` for all 20 requests before the index
   and asserts equality after it.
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

Actuals: approximately 35 minutes wall-clock, 0 paid tokens, and no local
agent-hours beyond this session. The focused structural regression passed;
the PostgreSQL-backed 20-request matrix could not run because this workspace
has no reachable local PostgreSQL service. Full-suite results and the remaining
production-only evidence are recorded in `.cx-summary.md`.
