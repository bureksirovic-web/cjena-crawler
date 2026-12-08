# townradius-api-863 — API-side fix for bureksirovic-web/cjena-hr#863

Lane: `lane/townradius-api-863` (worktree `townradius-api-863`).
Issue: https://github.com/bureksirovic-web/cjena-hr/issues/863 (S3, API side).
Data clearance: public AGPL code (class=code); aggregates/public code only.
Synthetic coordinates and synthetic store codes in tests — no live cjena DB,
no :8123/:3210, no demo-frozen processes touched.

## What was broken

`GET /v2/stores/?town=<slug>` fires its #130 geospatial fallback (`source:
"town_radius"`) only when the town has ZERO `cjena.store_town` mapping rows
(the #181 gate checks mapping existence independently of the chains=/radius
filters). A thin-coverage town WITH mapping rows but no grocery-type store
(the Buzin shape: 13 kiosk + 4 prodavaonica, none pricing the queried basket)
got `source: "store_town"`, so the client's honest adoption check
(`source === "town_radius"`, #315/#829) refused the rows and the shopper stayed
stuck with kiosks — capping the client-side GOAL F2 fix (#829/#864).

## The fix (service/routers/v2.py, `stores_by_town` ONLY — additive)

1. **New module constant** `NON_GROCERY_STORE_TYPES = ("kiosk",
   "benzinska_postaja")` — the grocery predicate. It mirrors the client-side
   #829 denylist (`web/lib/api.ts` `NON_GROCERY_STORE_TYPES`) verbatim, so
   server and client agree on what "grocery coverage" means. Conservative
   DENYLIST semantics: any `store_type` not listed — including unknown/NULL —
   counts as usable grocery coverage, so a widening is never fabricated from
   an unclassified row.
2. **One extra EXISTS flag on the town query**: `town_has_grocery_mapping` —
   true when at least one mapping row joins (through `public.chains` /
   `public.stores`, the same joins the mapping query uses) to an imported
   store whose `type` is NULL or not in the denylist (`lower(s2.type) <>
   ALL($1::text[])`, case-insensitive). Like `town_has_mapping`, it is
   computed WITHOUT the chains=/radius_km filters (#181 principle).
3. **Fallback condition extended**: the geospatial fallback now fires when the
   town has coordinates AND (`(not town_has_mapping AND no mapping rows) OR
   town_has_grocery_mapping is False`). The `not rows` guard is kept on the
   unmapped branch so in-memory test doubles that provide neither flag keep
   the exact pre-#863 behaviour; the grocery branch is the new #863 trigger.
   The fallback query itself is UNCHANGED (same earth_box /
   earth_distance GiST form), and the radius rows replace the town's own
   non-grocery rows exactly as the #130 path does.
4. **`source` / `radius_applied_km` semantics are ADDITIVE-ONLY**: a
   grocery-covered town keeps its unchanged `store_town` response; a
   thin-coverage town now answers `town_radius` with the radius-widened rows
   (and `radius_applied_km` = requested radius, or MAX_RADIUS_KM=50 when none
   was requested — same as the #130 path).

Backwards compatibility for in-memory test doubles: the unmapped branch keeps
the pre-#863 `not rows` guard and a missing `town_has_grocery_mapping` key is
treated as grocery-covered (`.get(...) is False` is False for a missing key),
so pre-#863 fakes keep the exact pre-#863 behaviour — no existing test needed
editing. (An earlier draft dropped the `not rows` guard entirely; that broke
`tests/test_api_basket_plan.py::test_stores_mapped_town_does_not_fall_back`,
whose town dict carries no flags at all, and the guard was restored.)

## Grocery predicate (flagged per the task brief)

The task allowed either (a) extend the fallback for towns whose rows contain
no grocery-type store, or (b) return nearby `public.stores` rows regardless
of mapping existence, flagged distinctly. I implemented (a) with the denylist
`{kiosk, benzinska_postaja}` — the same set the client-side #829 fix uses, as
instructed. This is the safe default: it widens ONLY towns whose mapped rows
are entirely non-grocery, and never widens a town with even one unclassified
(NULL/unknown `store_type`) row. **Owner-decision flag:** the literal
allowlist alternative (`prodavaonica`/`market_mesnica`/`supermarket`) was
rejected because (i) it would flip towns whose only row is an unclassified
type, and (ii) the client PR #864 already pinned the denylist in
`web/lib/api.ts`; server and client must use one predicate. If the owner
later refines the set (issue #829 tracks this), both sides change together.

## Tests (tests/test_stores_radius_863.py — 15 tests)

Offline (FakePool, no DB):
- thin-coverage town (rows exist, none grocery) → fallback fires, rows
  replaced, `source == "town_radius"`;
- thin-coverage town without radius → MAX_RADIUS_KM;
- thin-coverage + chains= → chain filter passed into the fallback;
- grocery-covered town → unchanged `store_town` response (no fallback query);
- grocery-covered town + emptying chains filter → filtered empty stays empty
  (#181 regression under #863);
- pool WITHOUT the new flag → pre-#863 behaviour preserved;
- unmapped town with coords → #130 fallback still fires;
- town-query SQL shape: `town_has_grocery_mapping` EXISTS present, NULL
  counts as grocery, denylist bound as `$1::text[]`, denylist pinned to
  `{kiosk, benzinsinska_postaja}`.

Seeded real-Postgres layer (scratch DB via `tests/_db_provision`, real
`psql.sql` schema with the earth_point GENERATED column — never the live DB):
- seed-thin (2 kiosks + 1 benzinska_postaja mapped) → fallback fires; the
  widened list includes an UNMAPPED supermarket 6 km away (GROCERY-2) and
  excludes the 20 km store (FAR-1);
- seed-thin without radius → MAX_RADIUS_KM admits the 20 km store;
- seed-grocery (prodavaonica row) → unchanged `store_town`;
- seed-nulltype (NULL type) → conservative: `store_town`;
- seed-case (UPPERCASE `KIOSK`) → non-grocery (case-insensitive), falls back;
- seed-unmapped → #130 fallback still fires;
- seed-grocery + chains filter → filtered empty stays `store_town`.

## Falsification (required by the task)

Reverted the v2.py fix (`git stash`), re-ran the new tests: **7 failed, 8
passed** — every failing test is a thin-coverage/#863 test (offline + seeded),
while the 8 behaviour-pinning tests (grocery-covered unchanged, #181 filter
gate, #130 unmapped fallback, NULL-type conservative, SQL-shape pin) still
pass. Restored the fix: **15 passed**. The thin-coverage tests are therefore
non-vacuous: they fail against the pre-fix handler.

## Checks

- `uv run --frozen ruff check` — green (full repo).
- `uv run --frozen ruff format --check` — green (changed files; the test file
  was reformatted once by `ruff format`).
- `uv run --frozen ty check` — green (changed files; pre-commit runs it over
  all Python).
- Full suite `CJENA_REQUIRE_DB=1 uv run --frozen pytest -q -o addopts=`:
  baseline (pre-fix, same commit) **1643 passed, 7 skipped, 0 failed**;
  post-fix run recorded in `evidence/townradius-api-863/`. One intermediate
  run failed `tests/test_robustness.py::test_ensure_schema_self_heals_a_stale_scratch_db`
  (unrelated to this diff — it tests `_ensure_schema` self-heal on a scratch
  DB; passes in isolation and inside its own file; the test's own docstring
  documents local attribute-slot accumulation as a known environmental
  failure mode, cjena-hr #333). Not a regression from this change.

## Evidence

- `evidence/townradius-api-863/v2_py_diff.patch` — the exact diff.
- `evidence/townradius-api-863/falsification_pre_fix.txt` — the 7-failure run
  against the reverted handler.
- `evidence/townradius-api-863/post_fix_suite_full.txt` — full post-fix
  suite output (final run).

## Findings needing a new issue

None blocking. One note for the record: the grocery predicate is a denylist
default flagged above; if the owner refines it (issue #829), the server
constant `NON_GROCERY_STORE_TYPES` and the client `NON_GROCERY_STORE_TYPES`
must change together — a drift test pins the server set, and the client set
is pinned by PR #864's tests.