# searchscan-56 report — GAP 3 (cjena-hr#56)

**Verdict: measured-no-fix-needed.** No code change; evidence committed below.

## Scope

GAP 3 only: the non-fuzzy search path in `service/routers/v2.py`
`_search_matched_product_ids` builds
`LIKE '%' || lower(immutable_unaccent($1)) || '%'`. The issue claims a
parameterised pattern is not a plan-time constant, so the GIN trigram index
`idx_chain_products_name_trgm` cannot serve it and every substring search
seq-scans `chain_products`.

## Scratch DB reachability

Reachable. Local PostgreSQL **18.6** on `127.0.0.1:5432` (rig `hahai`).

- Created scratch DB `cjena_searchscan56_scratch`.
- Applied `ops/apply_schema.sh cjena_searchscan56_scratch` (upstream schema +
  unaccent workaround + trigram index). End state verified: index present,
  `immutable_unaccent` proconfig set, 8 public tables.
- Loaded `chains` (36), `products` (615,693) and `chain_products` (**977,199**
  rows) read-only from the live `cjena` DB via `pg_dump`/`psql` pipe. The live
  DB was never written to.

Note: the issue text says "~5.3M rows"; the live `chain_products` table
actually holds 977,199 rows (the 5.3M figure is a join/older measurement). The
scratch copy reproduces the live row count exactly.

## PR #83 overlap check

`gh pr diff 83 -R bureksirovic-web/cjena-crawler` touches `service/routers/v2.py`
only at hunks around lines **50, 103, 121 and 1023** (imports, `_v2db`,
`enforce_rate_limit`, `_cheapest_price_rows`). `_search_matched_product_ids`
starts at line **1296** — no overlap. A fix here would have been separable, but
the measurement below shows none is needed.

## Measurement (EXPLAIN, scratch DB, PG 18.6)

All queries use the exact predicate shape the router builds, including the
`ESCAPE '\'` clause and the `chain_clause`. "generic" = `plan_cache_mode =
force_generic_plan` (the worst case for a parameterised pattern).

| Path | Query | Plan | Execution |
|---|---|---|---|
| Parameterised, custom plan | `q='kava'`, fuzzy=false | **Bitmap Index Scan** on `idx_chain_products_name_trgm`, Index Cond `~~ '%kava%'` | 48.7 ms |
| Parameterised, **generic** plan | `q='kava'`, fuzzy=false | **Bitmap Index Scan** (Index Cond uses `like_escape(('%' || lower(immutable_unaccent($4)) || '%', '\')`) | 35.2 ms |
| Constant-folded literal | `q='kava'`, fuzzy=false | Bitmap Index Scan | 41.2 ms |
| Parameterised, generic | `q='mlijeko'` + chain filter | Bitmap Index Scan | 18.9 ms |
| Fuzzy OR path, generic | `q='kava'` | **BitmapOr** of two Bitmap Index Scans | 261 ms |
| 3-char queries, generic | `q='ava'` / `'anj'` / `'svi'` | Bitmap Index Scan | 78–133 ms |
| Single-char, generic (below app floor) | `q='e'` | Bitmap Index Scan returning 977,200 rows | 4.4 s |

**No `Seq Scan` on `chain_products` was observed on any query the app can
issue.** The parameterised pattern is planned with a runtime `like_escape`
expression, but PostgreSQL 18.6 still serves it from the GIN trigram index via
a Bitmap Index Scan — the gap-3 premise does not reproduce on the current
stack.

The single-char degenerate case (4.4 s) is already mitigated in code:
`_MIN_SEARCH_CHARS = 3` (`service/routers/v2.py:1521`) rejects queries with
fewer than 3 non-whitespace characters with an instant **422** before any DB
work. The comment above that constant records the same measurement on
`cjena_api_test`.

## Live read-only probes (`:8123`, uvicorn, allowed)

- `GET /v2/search/?q=e&fuzzy=false` → **422** (min-3-chars guard fires).
- `GET /v2/search/?q=kava&fuzzy=false&limit=3` → **200** in 0.06 s.
- `GET /v2/search/?q=mlijeko&fuzzy=false&limit=3` → **200** in 0.04 s.
- `GET /v2/search/?q=kava&limit=3` (fuzzy default) → **200** in 0.58 s.

## Conclusion

- The non-fuzzy parameterised `LIKE` path **does** use
  `idx_chain_products_name_trgm` on PostgreSQL 18.6; no seq-scan, no fix
  needed.
- The degenerate short-query case is already guarded by `_MIN_SEARCH_CHARS = 3`.
- No follow-up issue filed (measurement shows no defect). Verdict posted on
  cjena-hr#56 as a comment.

## Evidence

- `evidence/searchscan-56/explain-parameterised.txt` — custom + generic plan, `q='kava'`.
- `evidence/searchscan-56/explain-constant-folded.txt` — literal pattern, single-char generic, fuzzy OR.
- `evidence/searchscan-56/explain-extra.txt` — `q='mlijeko'` + chain filter.
- `evidence/searchscan-56/explain-3char.txt` — `ava`/`anj`/`svi`.
- `evidence/searchscan-56/explain-fuzzy-worst.txt` — fuzzy `q='e'` (BitmapOr).

A PostgreSQL 16 cross-check container was started but its 40G loop volume
filled before `COPY` completed; the live stack is PG 18.6, so the primary
measurement stands. The container was removed.