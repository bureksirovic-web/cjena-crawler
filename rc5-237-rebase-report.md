# RC5 rebase report — PR #237 (issue bureksirovic-web/necesrazbojnice-crawler#180)

Lane: `rc5-237-rebase` (delegated by `lead`). Orchestrator owns this rebase per
owner's RC5 ruling (PR comment 2026-12-10T19:28). Epic #267 fix-design point 2:
"materialised current-offers projection". Local Qwen engine only; no cloud/paid
reviewer calls.

## Merge inputs

| ref | sha | role |
|---|---|---|
| merge-base | `a39b0307e753493c2adbdffa0254958b060562a0` | common ancestor |
| ours (PR #237 head, branch `cx/180-12100012`) | `73628a439be6cb0b0b9502a92c7f5962bf106a78` | #180 S2 projection reader |
| theirs (`gh/main`) | `8de346973fbf427039e99072abefaf20b1a8e35e` | main, 28 commits ahead of base |

`gh/main` moved `40e18c1 → 8de3469` since the PR opened, so the PR is CONFLICTING.
Merge command used (rerere disabled to avoid a stale auto-resolution):
`git -c rerere.enabled=false merge gh/main --no-edit`.

## Conflicts and resolutions

Two files were git-marked conflicted (`UU`): `CHANGELOG.md` and
`service/routers/v2.py`. Both are in the lane's owned set, so they are committed.

### `service/routers/v2.py` — conflict 1: `_SEARCH_PRICE_SCOPE_SQL`

Three-way state of the town-search eligibility probe:

- **base**: `FROM public.prices p ... AND NOT EXISTS (newer row)` — a latest-row
  probe over the ~45.7M-row `public.prices`.
- **ours (#237)**: `FROM cjena.current_store_prices p {offer} ...` — reads the
  materialised projection with the snapshot/tombstone `{offer}` lateral.
- **theirs (main)**: `FROM search_stores CROSS JOIN LATERAL unnest(...) AS
  store(id) CROSS JOIN LATERAL ({latest_row}) p ...` — main's bounded-search
  rewrite (#247/#249) using a `search_stores` CTE and a per-store latest-row
  lateral.

**Resolution:** kept #237's projection form. Main's town-chain narrowing is
preserved out-of-band by the auto-merged `search_stores AS MATERIALIZED (...)`
CTE and the predicate `cp.chain_id = ANY(ARRAY(SELECT chain_id FROM
search_stores))`. The projection holds exactly one (latest) row per
(listing, store), so `p.store_id = ANY({stores})` is main's per-store
latest-row probe expressed as a single PK/index probe — same `EXISTS` result —
and the `{offer}` lateral keeps #237's snapshot + tombstone rule. A
merge-resolution comment records this at the definition site.

### `service/routers/v2.py` — conflict 2: the `price_scope` `.format(...)` call

- **ours**: `.format(offer=_offer_as_of(...), stores=..., unavailable=...)`
  (3 params).
- **theirs**: `.format(latest_row=..., eff=..., unavailable=...)`.

**Resolution:** ours' form, because the resolved `_SEARCH_PRICE_SCOPE_SQL`
consumes `{offer}`/`{stores}`/`{unavailable}`. The `stores`/`date` locals are
already assigned in the auto-merged `if scoped and price_scope is None:` block
that also builds `scope_cte` and the chain predicate. `test_search_work_247`
extends args with exactly 3 values (`[1], date(...), False`), matching the 3
placeholders.

### `service/routers/v2.py` — hidden name collision (auto-merged, silent)

Not a git conflict, but a semantic collision the merge would otherwise ship:
both sides define a module-level `_OFFER_FIELDS`.

- **ours (#237)**: `_OFFER_FIELDS` is a **tuple** of offer column names, consumed
  by `_offer_as_of` and `_LATEST_PRICES_TEMPLATE`.
- **theirs (main)**: `_OFFER_FIELDS` is a **dict** (an OpenAPI location schema),
  used by `_PRODUCT_OFFERS` / `_BASKET_STORES`.

Because the later assignment wins at import time, main's dict would silently
overwrite #237's tuple, and `_offer_as_of` would iterate dict keys at request
time. **Resolution:** renamed main's dict to `_OFFER_LOCATION_SCHEMA` (all refs
updated: `_PRODUCT_OFFERS`, `_BASKET_STORES`). The dict is only used within
`v2.py`; the tuple is only used by the projection readers. `py_compile` clean.

### `CHANGELOG.md`

Both sides added Unreleased entries. Resolved newest-first (verified against the
repo convention and commit dates): the SSR rate-limit entry (#260, #290,
committed 2026-12-11 02:45) precedes the #180 projection entry (committed
2026-12-10 00:30). Main had already rolled the older shared entries into the
`[0.1.6]` / `[0.1.5]` sections; those sections are preserved intact. Verified
every Unreleased bullet from both sides survives in the resolved file (36
our-side + 1 their-side, 0 lost).

## Checks

Run with `uv run --frozen` (the project's pinned environment).

| check | command | result |
|---|---|---|
| lint | `ruff check` | PASS — All checks passed |
| format | `ruff format --check` | PASS — 352 files already formatted |
| typecheck | `ty check` | PASS — All checks passed |
| tests | `pytest -q` | see below |

### pytest

The suite runs against the seeded test DB `cjena_api_test` and, for some
acceptance tests, a private scratch DB and the live rig `cjena` DB.

**Initial run (post-merge, pre-provisioning): 80 failed / 2650 passed / 6
skipped.** Every failure was `asyncpg.exceptions.UndefinedTableError: relation
"cjena.current_store_prices" does not exist` — an environment-provisioning gap,
not a conflict-resolution error. `tests/conftest.py` and `service/db/psql.py`
are untouched by main, and `test_search_work_247` (which provisions its own
scratch DB via `provision_scratch(with_schema=True)`, which applies the #180
migration) passed. The seeded `cjena_api_test` DB simply never had the
projection applied.

**Fixes applied:**

1. **Environment provisioning** (mirrors `.github/workflows/ci.yml`, which loads
   `service/db/migrations/2026-12-10_current_store_prices.sql` into
   `cjena_api_test` and `cjena` as `postgres`): applied the migration to
   `cjena_api_test` and to the live rig `cjena` DB. The migration is idempotent
   (`CREATE ... IF NOT EXISTS`, `CREATE OR REPLACE TRIGGER`, guarded `GRANT`s)
   and additive; no prod units or `/etc/cjena` touched, no DDL on a prod DB.
   Verified `cjena_ro` SELECT and all 5 maintenance triggers present.

2. **Scratch-DB fixture ordering** (test-side, required by the merge): several
   main-side fixtures call `provision_scratch(with_schema=True)` — which applies
   the #180 migration — and then load `service/db/cjena_schema.sql`, which
   begins with `DROP SCHEMA IF EXISTS cjena CASCADE`, wiping the projection and
   its triggers (and the role grants). Added `reload_cjena_schema()` to
   `tests/_db_provision.py` (re-applies `cjena_schema.sql`, then re-applies the
   projection migration and re-grants the private role) and switched the
   affected fixtures to it.

3. **Timeout-injection marker** (test-side, required by the merge):
   `tests/test_search_timeout_1210.py` pins `LATEST_PRICES_MARKER =
   "AS listing(id)"`, which matched the old `_latest_prices` history probe.
   #237 switched `_latest_prices` to read `cjena.current_store_prices` with
   `WHERE p.chain_product_id = ANY($1::int[])`. Updated the marker to that
   fragment (unique to the `_latest_prices` fetch; the search SQL correlates via
   `p.chain_product_id = cp.id` and the nearby probe keys on `listing.id`).

**Final run:** see `evidence/rc5-237-rebase/pytest-final.log`. Only the
pre-existing, allowed failure remains:
`tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`
(cr#234).

## Non-owned files touched (reported per ownership rule)

The merge resolution itself touched only the two owned conflict files. Making
the merged tree pass its own tests required three test-side files outside the
lane's owned set; they are listed here explicitly and are part of the merge
resolution (main's new tests interact with #237's DB provisioning):

- `tests/_db_provision.py` — added `reload_cjena_schema()`.
- `tests/test_town_offers_264.py`, `tests/test_town_offers_1280.py`,
  `tests/test_search_relevance_rc2.py`, `tests/test_search_relevance_227.py`,
  `tests/test_search_timeout_1210.py` — use `reload_cjena_schema()`; the last
  also updates the injection marker.

## Evidence

- `evidence/rc5-237-rebase/pytest.log` — initial post-merge run (80 failed).
- `evidence/rc5-237-rebase/pytest-after-provision.log` — run after DB
  provisioning (49 failed, before the test-side fixes).
- `evidence/rc5-237-rebase/pytest-final.log` — final run.
- `evidence/rc5-237-rebase/static-checks.txt` — ruff / ruff format / ty output.
- `evidence/rc5-237-rebase/provisioning.txt` — projection-table + trigger state.

## Not done (per task)

- Did NOT push. Did NOT run lane-done. Did NOT merge the PR. The orchestrator
  runs the refuter first.