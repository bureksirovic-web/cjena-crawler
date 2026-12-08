# recency-833 report — town-scoped search recency factor (cjena-hr #833, S3)

Lane: recency-833 · worktree ~/worktrees/cjena-crawler/recency-833 · branch lane/recency-833
Issue: bureksirovic-web/cjena-hr#833 · Repo: bureksirovic-web/cjena-crawler (fork)

## What the issue asked

Town-scoped search ranked a 2026-10-31 price above a 2026-12-06 price of the
same product (Pag, q=mlijeko: #1 SNIŽENO MLIJEKO 0,13 € and #2 0,66 € both
2026-10-31, above #3 MEGA 0,71 € 2026-12-06), because within a name-match
tier the ordering is price ascending, recency-blind — while the banner claimed
"Podaci od 06.12.2026.". Proposed fix (issue): add a recency factor to the
town-scoped ranking — within a name-match tier, prefer rows whose price_date
is within N days of the town's latest price_date (or demote stale rows below
fresher same-tier rows). Test required: for a town with mixed-date prices, a
fresh row outranks a stale row of the same tier.

## Root cause

`service/routers/v2.py::_apply_town_relevance_tiering` (the #128/#218 tier
key) sorts priced-in-town rows by `(priced, demoted, min_price)` — no date
signal anywhere in the key. `_payload_freshest_price_date` did not exist; the
chain rows already carry `price_date` (max per chain, from
`_aggregate_chains`), so the data was present but unused for ranking.

## Fix (additive, minimal, town-scoped only)

One new key element inserted into the existing stable post-sort key, between
accessory demotion and the price tiebreak:

```
(0/1 priced, 0/1 demoted, 0/1 STALE, cheapest town price None-last)
```

- `_RECENCY_FRESH_WINDOW_DAYS = 14` (the issue's suggested "14 days").
- `_payload_freshest_price_date(payload)`: newest `price_date` among the
  payload's PRICED chain rows (ISO parse, defensive against bad values).
- `_payload_recency_stale(payload, latest_date)`: True only when the row's
  freshest dated price is MORE than 14 days older than `latest_date`.
- `latest_date` = the newest priced price_date observed in the result set
  itself (computed in the sort function, **no DB round-trip** — the #128
  criterion-4 property holds: same SQL, same LIMIT membership, same
  statement_timeout profile).
- Precedence preserved: tier (#128) > accessory demotion (#128/#218) >
  recency (#833) > price (#218). Inside each freshness group the #218 price
  order is unchanged.
- Guard rails: undated priced rows (impossible in the production schema —
  `prices.price_date` is NOT NULL — but possible in synthetic payloads) are
  NOT demoted (unprovable age ≠ stale); a town whose prices are uniformly
  old keeps its pre-#833 ordering (every row is fresh relative to the newest
  observed date — no false demotion wave); town-absent searches untouched
  (tiering only runs when `town` is given); global/national ranking
  untouched (the tier function is only called in the town branch).

Why the town's "latest price_date" is taken from the result set rather than
a per-town DB aggregate: it needs no new SQL (round-trip-free, per #128),
and it is exactly the comparison the issue describes ("within a name-match
tier … prefer rows within N days of the latest"). Rows outside the page are
not part of the ranking, so they cannot legitimately influence it.

## Scope compliance

- Only `service/routers/v2.py` (town-scoped ranking) + the new test file +
  report + evidence. No UI badges, no freshness-endpoint changes (#144
  untouched), no global-search changes.
- CHANGELOG.md not touched (not in lane globs; recent lanes follow the same
  convention — last CHANGELOG change predates #133).

## Tests (tests/test_search_recency_833.py, 10 tests)

Unit (7, no DB): fresh outranks stale same tier (the issue's exact shape,
cheaper stale row demoted); price order preserved within freshness groups;
window boundary (14 days fresh / 15 stale); undated rows not demoted;
uniform dates keep pre-#833 order; tier+demotion still win over recency;
pure permutation + determinism.

E2E (3, private scratch DB via `tests/_db_provision.provision_scratch`,
per-run role, `CJENA_REQUIRE_DB=1` fail-closed; live cjena DB never touched):
seeded a synthetic town ("pag") with mixed-date prices through the REAL
router (ReadOnlyDatabase on the scratch DSN, same wiring as
test_compare618_basket.py):

1. `test_fresh_outranks_stale_in_town_search` — the issue's acceptance
   shape: expected order fresh-cheap, fresh-pricey, stale-cheap,
   stale-pricey, unpriced; asserts the 2026-12-06 row outranks the
   2026-10-31 row and that both stay in the priced tier (pure recency
   demotion).
2. `test_town_membership_equals_national_membership` — LIMIT membership
   unchanged (same EANs town vs national).
3. `test_national_search_not_recency_tiered` — national order verified
   against an independent SQL replica of the match query at the pool's
   trigram GUC (scope guard: global ranking unchanged).

## Results

- New file: **10 passed** (evidence/recency-833/test_output.txt).
- Falsification: with the recency key element removed, exactly the 5
  recency-dependent tests fail, the 5 regression guards still pass
  (evidence/recency-833/falsification.txt).
- Adjacent existing search tests (test_search_relevance_128.py,
  test_v2_public.py, test_v2_search_251.py, test_v2_search_39.py,
  test_search_trgm.py, test_search_recall_226.py, test_search_min_chars.py,
  test_search500619.py): **9 failed / 79 passed — the failure set is
  byte-identical to the unmodified baseline** (verified by `git stash` +
  same command): all 9 are pre-existing seed-DB data dependence
  (history/freshness/pagination/tost-demo keys) on main, zero new failures.
  All 24 test_search_relevance_128.py tiering tests pass with the fix.
- Lint/type: `ruff check`, `ruff format --check`, `ty check` all pass.

Commands:

```
CJENA_REQUIRE_DB=1 uv run --frozen pytest tests/test_search_recency_833.py -v
CJENA_REQUIRE_V2_DB=1 CJENA_REQUIRE_DB=1 uv run --frozen pytest \
  tests/test_search_relevance_128.py tests/test_v2_public.py \
  tests/test_v2_search_251.py tests/test_v2_search_39.py \
  tests/test_search_trgm.py tests/test_search_recall_226.py \
  tests/test_search_min_chars.py tests/test_search500619.py
```

## Rollback

`git revert` the single commit on lane/recency-833 (or main after merge):
the change is one key element + three additive helpers; removing the key
element restores the exact pre-#833 ordering (proven by the falsification
run above). No schema, no SQL, no state changes.

## Blockers

None.