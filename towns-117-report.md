# towns-117 diagnostic report — cjena-hr#117 (towns.csv duplicate town names)

Lane `lane/towns-117`, diagnostic + fix. Date: 2026-12-07. Issue: [bureksirovic-web/cjena-hr#117](https://github.com/bureksirovic-web/cjena-hr/issues/117) (S1, labels data/finding).

## 1. Root cause

`data/towns.csv` (cjena-hr repo, 6,789 rows) is a settlement register: one row per
**settlement**, and Croatian settlement names repeat across municipalities. Measured
2026-12-07 with diacritic-folded name keys (equivalent to `cjena.towns.name_norm` =
`f_unaccent(lower(name))`; Python fold verified identical to PostgreSQL `public.unaccent`
on the live DB, including đ→d):

| quantity | value |
|---|---|
| rows | 6,789 |
| distinct folded names | 6,371 |
| names with >1 row | **328** (matches the issue) |
| …of which rows disagree on municipality | **283** (matches the issue) |
| …of which the FIRST row's municipality ≠ name | **305** (matches the issue) |
| duplicate groups having ≥1 row with municipality == name | 58 |
| duplicate groups with NO self-municipality row | 270 |
| rows inside duplicate groups | 746 |

The register is ordered by HPT identity sort `(naselje, zupanija, nazivPu)`
(`data/build_towns.py` lines 104–106), not by "town-as-own-municipality first". So for
a name like `senj`, the Buzet settlement (a village named Senj) sorts before the real
Senj, and any name-only first-match lookup returns the village.

## 2. Concrete wrong-resolution cases (measured)

Haversine distances between the first-match row and the real town:

| query | first row (wrong) | real town | distance |
|---|---|---|---|
| `senj` | slug `senj`, muni **Buzet** (45.35083, 13.91222) | `senj-2`, muni Senj (44.98944, 14.90583) | **87.6 km** (issue estimated ~95 km) |
| `porec` | slug `porec`, muni **Kutjevo** (45.36778, 17.92806) | `porec-2`, muni Poreč (45.22567, 13.59511) | **339.2 km** |
| `sibenik` | slug `sibenik`, muni **Veliki Grđevac** (45.81833, 17.18139) | `sibenik-2`, muni Šibenik (43.73429, 15.8942) | **253.0 km** |
| `vodice` | slug `vodice`, muni **Lanišće** (45.48306, 14.05333) | `vodice-3`, muni Vodice (43.76083, 15.78278) | **235.4 km** |

Downstream impact measured on live cjena (`cjena.store_town` counts): the correct rows
already carry the stores — `porec-2` 24, `senj-2` 6, `sibenik-2` 70, `vodice-3` 18 —
so a name-only lookup that lands on the wrong same-name row sends the requester to a
town whose mapped-store set is empty or unrelated. Issue comments add the UI
manifestation: audit-town-23 (Šibenik picker pre-selects the village) and audit-town-7
(Zadar twin `zadar`/`zadar-2`, identical rows, 92 vs 0 stores).

## 3. Crawler repo survey (what was searched)

Searched the whole crawler worktree for `towns.csv` references, town loaders and
geocoders:

- **No towns.csv loader or geocoder exists in cjena-crawler.** The loader
  (`schema/load_towns.py`) and the register builder (`data/build_towns.py`) live in the
  cjena-hr repo. The crawler reads `cjena.towns` (Postgres) only.
- **Slug-based lookups are safe**: `service/routers/v2.py::_resolve_town`
  (`WHERE slug = $1`, slug is UNIQUE) and `service/price_history.py:411` (same).
  `cjena.store_town` references `town_slug`, so the mapping is unaffected by duplicate
  names.
- **Name-based lookup with the same pathology**: `GET /v2/towns/` (`search_towns`,
  v2.py) ordered by exact > prefix > `name`. For `q=sibenik` both `sibenik` and
  `sibenik-2` are exact `name_norm` matches, so the tie fell to `name` and the **village
  ranked above the city** (baseline reproduced in SQL on cjena_api_test before the fix;
  `senj` likewise returned the Buzet row first). This endpoint is a genuine
  name-only-first-match consumer inside the crawler repo.
- cjena-hr-side consumers (context, not fixable from this worktree): `cjena_etl/towns.py`
  already disambiguates via a zipcode→city→coords→manual-pending cascade (it flags
  `city_name_ambiguous` instead of guessing); `evidence/bipa-load/geocode_bipa.py` has a
  local workaround since commit 240b623; `web/lib/towns.ts::searchTowns` (town picker)
  has its own matcher with the same ordering weakness (audit-town-23).

## 4. Fixes delivered

### 4a. Crawler code fix (delivered as a patch — v2.py is outside this lane's globs)

The lane pre-commit hook (`fork/.git/hooks/pre-commit`, workflow v2) enforces owned
globs: `data/*town*`, `tests/*town*`, `towns-117-report.md`, `evidence/towns-117/*`.
`service/routers/v2.py` is **not** owned by this lane, so the code change below is
committed as `evidence/towns-117/v2-search-towns-municipality.patch` (verified with
`git apply --check`: applies cleanly) for an orchestrator-owned lane to apply. It is a
single additive hunk — one ORDER BY tier plus docstring — in `search_towns`:

```sql
ORDER BY (name_norm = $1) DESC,
         (name_norm LIKE $2 || '%' ESCAPE '\') DESC,
         (cjena.f_unaccent(lower(municipality)) = name_norm) DESC NULLS LAST,
         name
```

`DESC NULLS LAST` is explicit because `municipality` is nullable (manual residual rows)
and Postgres DESC floats NULLs above false otherwise. Existing ordering keys are
unchanged, so exact/prefix semantics and `q=varazdin` behaviour are preserved
(regression test included).

Tests: `tests/test_towns_117_fix.py` (owned glob `tests/*town*`; 7 tests) —
- API-level: `q=senj|porec|sibenik|vodice` must return the municipality-matching slug
  first (`senj-2`, `porec-2`, `sibenik-2`, `vodice-3`); exact-match ordering must not
  regress (`q=varazdin`). DB-backed against seeded `cjena_api_test`, skips without it.
  The self-municipality test is **gated on the v2.py fix being present** (sentinel
  `DESC NULLS LAST`): it runs and passes when the patch is applied, and skips with a
  measured reason while v2.py is unfixed, so this branch's CI stays green.
- Data-level: the corrected register (4b) passes the same invariant independently, is a
  pure row permutation of the original, and the patch script is idempotent.

Falsification (both directions, measured): with the patch applied, the API test PASSES
against `cjena_api_test`; with v2.py reverted it FAILS (village `sibenik` ranked above
city `sibenik-2`). With the patch reverted and the gate in place the test SKIPS, not
fails.

### 4b. Data patch (cjena-hr repo — cannot commit from this lane)

Under `evidence/towns-117/` (owned glob):

- `towns-117-fix.py` — reorder patch: within every duplicate-name group, stably
  partitions rows so a municipality-matching row comes first; all other rows keep their
  position. Verifies permutation, minimality, slug stability and first-match correctness
  before writing; exits non-zero on any violation. Verified fold == PostgreSQL unaccent.
- `towns-117-fix.csv` — the corrected register (6,789 rows, pure reorder; 84 diff lines
  vs the original). Fixes **58 of 328** duplicate groups — including all four issue
  cases (§2). Safe to load: slugs/names unchanged, `cjena.store_town` and
  `load_towns.py` (upsert by slug) unaffected; a fresh `cjena.towns` load stages in file
  order, so physical order — and every un-ORDERed name-only query — gets the corrected
  rows.
- `towns-117-review-list.csv` — the **270 groups that no ordering can fix** (612 rows):
  names that are village names inside other municipalities, with no self-municipality
  row. Name-only lookup cannot be correct for these without municipality context,
  postal code or coordinates. This is the "validation pass flagging rows for manual
  review" the issue proposes.

## 5. What remains (proposed, not done here)

1. **270 unfixed groups** need municipality context at the source (store records must
   carry municipality/county, or lookups must cascade zipcode/coords as
   `cjena_etl/towns.py` already does). Review list attached.
2. **`zadar`/`zadar-2` identical-duplicate** (audit-town-7 comment): byte-identical
   rows, `zadar` has 92 `store_town` rows, `zadar-2` has 0 and no alias/remap
   references. Dedup (drop `zadar-2`) at the next register rebuild is safe and removes
   the phantom storeless twin from the picker. A reorder cannot fix this case (both
   rows are self-municipality and identical).
3. **`build_towns.py` would undo the reorder**: it regenerates towns.csv in identity
   sort. Durable fix: apply the same stable partition within name groups to the builder
   output (after slug assignment, before write). One-line-ish change in cjena-hr.
4. **Live cjena DB physical order**: `load_towns.py` upserts existing rows in place, so
   reloading the corrected CSV does not reorder existing tuples. Either rewrite the
   table once (`CREATE TABLE ... AS SELECT ... ORDER BY` keyed on the fix) or rely on
   the new `search_towns` ORDER BY (4a), which is order-independent.
5. **`web/lib/towns.ts::searchTowns`** (cjena-hr, town picker) has the same ordering
   weakness; the same municipality-preference tiebreak should be applied there.
6. **Inconsistent de-accenting** noted by audit-town-23 (village stored "Sibenik", city
   "Šibenik"): a `build_towns.py` display-name issue; folding makes lookups safe, but
   the picker shows both spellings.

## 6. Verification summary

- `towns-117-fix.py --dry-run`: verification PASS; first-match for senj/porec/sibenik/
  vodice = senj-2/porec-2/sibenik-2/vodice-3.
- `towns-117-fix.csv`: independent re-verification — permutation OK, header OK, 0 groups
  with a self-muni row in wrong position.
- `tests/test_towns_117_fix.py`: 6 passed + 1 skipped with `CJENA_REQUIRE_V2_DB=1` on
  this branch (the skipped test is the API self-muni ordering test, gated on the v2.py
  patch). With the patch applied it runs and passes (7 passed).
- Falsification: with the patch applied the API ordering test PASSES; with v2.py reverted
  it FAILS; with the gate and v2.py reverted it SKIPS (never fails on this branch).
- `ruff check`, `ruff format --check`, `ty check`: clean on all touched files.
- Full suite on this branch (v2.py unfixed, gate active): 1068 passed, 6 skipped, 0 failed.

## 7. Lane notes

- **Ownership enforced by the lane hook.** Owned globs are `data/*town*`, `tests/*town*`,
  `towns-117-report.md`, `evidence/towns-117/*`. Committed files: `towns-117-report.md`,
  `tests/test_towns_117_fix.py`, and `evidence/towns-117/{towns-117-fix.py,
  towns-117-fix.csv, towns-117-review-list.csv, v2-search-towns-municipality.patch}`.
  The crawler code fix targets `service/routers/v2.py`, which is outside these globs, so
  it ships as the patch file above rather than a direct commit — the orchestrator must
  start a lane that owns `service/routers/v2.py` to apply it (the hook's own instruction).
  No in-flight lane currently touches `search_towns` (checked lane/ci-41-42c,
  lane/nullprice-609, lane/coords-93, lane/alias-602: 0 hunks), so applying the patch is
  conflict-free.
- No ports touched (:3210/:3211/:8123/:8125 untouched); DB access read-only
  (`cjena`, `cjena_api_test`); no scratch DB imported.
- gh writes: read-only (`issue view 117`). The corrected register must be applied in the
  cjena-hr repo by its owner lane (copy `evidence/towns-117/towns-117-fix.csv` over
  `data/towns.csv`, or run `towns-117-fix.py` there) — noted here because this lane cannot
  commit to cjena-hr.