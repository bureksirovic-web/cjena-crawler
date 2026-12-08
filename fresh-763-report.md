# fresh-763 report — GET /v2/freshness/ latest_price_date=null (Fixes cjena-hr#763)

## Where the work landed (path correction vs. brief)

The brief named `/home/tomi/worktrees/cjena-hr/fresh-763` and paths
`fork/service/routers/v2.py`. That tree's `fork/` is only a sparse snapshot
(users.py, reg.py, psql.sql) — no v2.py. The lane-owners file for this lane
(`~/Research/jobs/2026-12-06-cjena-hr/fork/.git/worktrees/fresh-763/lane-owners`)
owns `service/routers/v2.py`, `tests/test_freshness_36of36.py`,
`fresh-763-report.md`, `evidence/fresh-763/*` — which match the **crawler**
repo. Work was done in the existing worktree
`/home/tomi/worktrees/cjena-crawler/fresh-763` (branch `lane/fresh-763`,
remote `gh` = bureksirovic-web/cjena-crawler). The pre-commit hook was
respected throughout; only owned files staged.

## Root cause (confirmed)

`freshness()` (service/routers/v2.py) derived `latest_price_date` solely from
`cjena.fold_runs WHERE verdict='folded'` (LATERAL subquery). Chains whose
folds landed `verdict='blocked'` (gate rule 7 — lidl, studenac, tommy) have
real rows in `public.prices` but no folded fold_runs row, so they returned
`latest_price_date: null` while `/v2/search/` served their prices fine.

## Fix (minimal, surgical)

The endpoint's SQL now serves `GREATEST(newest folded fold_runs day, newest
public.prices day)` per chain:

```sql
SELECT c.code,
       GREATEST(lr.price_date, px.latest_price) AS latest_date,
       CASE
           WHEN lr.price_date IS NULL AND px.latest_price IS NULL THEN NULL
           WHEN lr.price_date IS NOT NULL
                AND (px.latest_price IS NULL OR lr.price_date >= px.latest_price)
               THEN lr.gate_reason IS NULL
                    OR lr.gate_reason NOT LIKE '%A1 NOT enforced%'
           ELSE false
       END AS gate_verified
FROM public.chains c
LEFT JOIN LATERAL ( ... folded fold_runs per chain ... ) lr ON true
LEFT JOIN (
    SELECT cp.chain_id, max(p.price_date) AS latest_price
    FROM public.prices p
    JOIN public.chain_products cp ON cp.id = p.chain_product_id
    GROUP BY cp.chain_id
) px ON px.chain_id = c.id
```

Design notes (all measured, see Verification):

- **GREATEST, not prices-first.** A chain's served date must stay the newest
  folded day when that is newer than any price row (the seeded test DB:
  folded max 2026-12-07 > prices max 2026-12-06 for every chain — a
  prices-first `or` fallback regressed `test_freshness_from_fold_runs`).
  GREATEST ignores NULLs, so a chain with only one source still gets its
  date; a chain with neither keeps the pre-#763 null.
- **One grouped pass over prices**, not a per-chain LATERAL: the per-chain
  form rescans `public.prices` once per chain and hit the statement timeout
  on the 13.8M-row test DB (measured: QueryCanceledError); the grouped
  subquery runs in 4.4 s on the 45.7M-row demo DB.
- **gate_verified stays an explicit bool whenever a date is served** (#61
  invariant `(gate_verified is None) == (latest_price_date is None)`):
  true = served date is a gate-passed folded day; false = ungated fold
  ("A1 NOT enforced") OR a prices-only date with no folded row behind it
  (never gate-verified); null only when the chain has no date at all.
  Response shape unchanged (same keys).

## Test

NEW `tests/test_freshness_36of36.py` (owned glob). Mechanism tests use the
project's scratch-DB provisioner (`tests/_db_provision.py`, per-run unique DB
+ private role, issue #193 pattern; never the live cjena DB; SKIP without
local postgres unless `CJENA_REQUIRE_DB=1`). They seed 5 chains covering:
prices + verdict='blocked' fold (the exact #763 shape), prices + no fold row,
ungated fold ("A1 NOT enforced"), gated fold, and a chain with neither —
asserting dated chains get their newest date, undated chains stay null,
`gate_verified` semantics (blocked/no-fold chains with prices are `false`,
never null), and the global max. Plus the acceptance cross-check
`test_every_chain_in_chains_endpoint_has_a_date` against the shared seeded
test DB: every chain in GET /v2/chains/ has a non-null `latest_price_date`
in GET /v2/freshness/.

`cjena.fold_runs` in the scratch DB is a minimal mirror of
`service/db/cjena_schema.sql` (columns the endpoint reads: chain_id,
price_date, verdict, gate_reason; PK + verdict CHECK included) — loading the
full cjena schema is heavier than this regression needs.

## Verification (evidence)

- Targeted suite (CJENA_REQUIRE_DB=1 CJENA_REQUIRE_V2_DB=1):
  `pytest tests/test_freshness_36of36.py tests/test_stores_radius_783.py
  tests/test_v2_public.py::test_freshness_from_fold_runs
  tests/test_fold_visibility.py tests/test_freshness_import.py
  tests/test_freshness_backfill.py` → **51 passed in 7.99s**.
- Robustness to shared-DB leakage: the fold-visibility fixture can leave
  synthetic chains behind on failure (documented in that fixture). With
  `foldvis-*` rows deliberately inserted into cjena_api_test, both
  shared-DB tests above still pass (the GREATEST fallback serves their
  folded dates).
- Demo DB (cjena, 36 chains, 45.7M price rows): the final SQL dates
  **36/36** chains (0 nulls) in **4.4 s**; the three #763 chains
  (lidl, studenac, tommy — verdict='blocked', no folded rows) all report
  2026-12-06 from public.prices.
- `uv run ruff check` → All checks passed; `ruff format --check` → clean.
- OpenAPI: the only schema diff vs. base is the freshness endpoint's
  docstring description (expected); parameter schemas unchanged.
- Full suite NOT run (per brief). Pre-existing CI drift (#775/#735) not
  waited on.

## PR note

Branch `lane/fresh-763` lives in bureksirovic-web/cjena-crawler, so the PR is
opened there (not cjena-hr as the brief's literal `-R` said — the branch does
not exist in cjena-hr). Body uses the cross-repo form
`Fixes bureksirovic-web/cjena-hr#763` so issue #763 (which lives in cjena-hr)
auto-closes on merge.

The branch also carries the #783 scope-add as a SECOND commit:
`GET /v2/stores/?radius_km=` (empty/whitespace) is treated as omitted
(`BeforeValidator` → None) instead of 422; regression tests in
`tests/test_stores_radius_783.py`; PR body adds
`Fixes bureksirovic-web/cjena-hr#783`.

## Rollback

`git revert` the two commits on `lane/fresh-763`; both changes are additive
(SQL hunk + one Python validator), response shapes unchanged.