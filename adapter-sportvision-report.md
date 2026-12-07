# Sport Vision price-list adapter — lane report (issue #523)

Lane: `adapter-sportvision` · worktree `/home/tomi/worktrees/cjena-crawler/adapter-sportvision`
Branch: `lane/adapter-sportvision` · Date: 2026-12-07

## Verdict

DONE-by-local-checks. The adapter, its tests, two real fixtures, the scratch-DB
import proof and the evidence file are committed. Project check green:
`uv run --frozen ruff check` → "All checks passed!";
`uv run --frozen pytest -q -o addopts= .` → **846 passed, 6 skipped**.

PR: https://github.com/bureksirovic-web/cjena-crawler/pull/73 (opened by
lane-done). CI initially failed on `ruff format --check` (stricter than the
lane check's `ruff check`); fixed by reformatting both files — `ruff check`,
`ruff format --check` and `ty check` all pass locally.

## 1. Published URLs re-verified (task 1)

Checked 2026-12-07 with `curl -sIL` / range GET and a browser User-Agent:

| URL | Method | Status |
|---|---|---|
| `https://www.sportvision.hr/digitalni-cjenici` | HEAD | `200 text/html; charset=UTF-8` |
| `.../cijene/2026-12-07/30098672140_maloprodaja_josipa-jovica-93-21000-split_8316_roba_21_20261207_0600.csv` | HEAD | `200 text/csv` |
| `.../cijene/2026-12-07/30098672140_maloprodaja_bani-75_10000_ZAGREB_8314_roba_21_20261207_0721.csv` | HEAD | `200 text/csv` |
| Split CSV, `Range: bytes=0-2000` | GET | `206` |

The index did not move; all URLs reachable on the first attempt. The index
links 57 per-store CSVs for 2026-12-07 (all 1197 listed filenames parse with
the adapter's `FILENAME_PATTERN`; 57 unique store ids, 39 cities).

## 2. Adapter (`crawler/store/sportvision.py`)

`SportVisionCrawler(BaseCrawler)`, `CHAIN = "sportvision"`,
`REQUEST_DELAY = 2.0` (≥2 s between requests to the same host, politeness).
**Not registered in `CRAWLERS`** — registration belongs to the registry lane
(`crawler/crawl.py` is not owned by this lane).

### Field mapping (NN 101/2026 / NN 132/2026)

Both published formats are accepted (case-insensitive header matching):

| Model field | New format column | Old format column | Required |
|---|---|---|---|
| `price` | `maloprodajna_cijena` | `Trenutna maloprodajna cijena - MPC` | yes |
| `unit_price` | — (not published) | `Cijena za jedinicu mjere` | no |
| `special_price` | `cijena_posebnog_oblika_prodaje` | `Cijena posebnog oblika prodaje` | no |
| `best_price_30` | — (not published) | `Najmanja cijena 30 dana ako je u posebnom obliku prodaje` | no |
| `anchor_price` | `sidrena_cijena` | `Sidrena cijena` | no |
| `product` | `naziv` | `Naziv proizvoda` | yes |
| `product_id` | `sifra` | `Šifra proizvoda` | yes |
| `brand` | `marka` | `Brend proizvoda` | no |
| `barcode` | `barkod` | `Bar-kod` | no |
| `special_sale_type` | `naziv_posebnog_oblika_prodaje` | (same) | no |
| `anchor_price_date` | `datum_sidrene_cijene` | `Datum sidrene cijene` | no |
| sale flag | `posebni_oblik_prodaje` | `Informacija da li je proizvod u posebnom obliku prodaje` | no |
| availability | `dostupnost` | `Informacija o dostupnosti proizvoda` | no |

Downstream-critical mappings (issues #507 fake-sale check, #509 stock
near me):

* **Sale flag → `special_price` mirroring**: `posebni_oblik_prodaje` is parsed
  as a bool (`DA` → True) and popped in `fix_product_data`; when the flag is
  True but the retailer published no special price, `special_price` is set to
  the current price (Mueller precedent, issue #37). Verified against the
  fixtures: all 124 old-format sale rows publish a special price anyway
  (34.99 = MPC), and the 30-day-low values differ from the current price
  (e.g. 39.99 vs 34.99), so the mirroring is a safety net, not the main path.
* **Anchor price**: `sidrena_cijena`; epoch sentinel `01.01.1970` (4,768 rows
  in the old-format file, all with `sidrena_cijena = 0`) maps to
  `anchor_price = None`, `anchor_price_date = None`. Real anchor dates parse
  via `datetime.date.fromisoformat` (new format) / `parse_anchor_date`
  (old format, `%d.%m.%Y`).
* **Availability**: `dostupnost` parsed with `parse_bool`
  (`DA` → True, `NE` → False, empty → None = chain doesn't publish).
  Both fixture files publish `DA` on every row; the empty→None path is
  unit-tested.
* **Unit price**: old format maps it; new format has no unit-price column,
  and `fix_product_data`'s base behaviour (`unit_price = price` when None)
  applies — same as the zabac precedent.

### Store identity

`enrichment/stores.csv` has **no sportvision rows**, so store identity comes
from the per-store filenames (`parse_store_from_filename`): the filename
encodes street + house number + zipcode + city + store id, e.g.
`30098672140_maloprodaja_josipa-jovica-93-21000-split_8316_roba_21_20261207_0600.csv`
→ `Sport Vision Split`, `Josipa Jovica 93`, `21000`, store id `8316`.
Cities are canonicalised with `normalize_city` (`sesvete kraljevec` →
`Sesvetski Kraljevec`). `store_type = "store"`, `name = f"Sport Vision {city}"`
(mueller/bipa precedent for unmapped chains). Edge cases verified against all
1197 index filenames: duplicated zip/city tokens (Svilajska 31a, 31000 Osijek
repeated), underscore-style addresses (Bani), two-token house numbers
(`Ivanecko naselje 2 28`).

### Format repairs

* **Old-format `\"` escapes**: the Bani file writes JavaScript-style
  `\"` inside quoted product names instead of CSV `""`, shifting fields.
  `_repair_old_format` detects the old format by the `Naziv proizvoda` marker
  and replaces `\"` → `""` (116 occurrences in the fixture). No-op on the
  new format. Verified: the shifted row
  `'"ESSENTIALS 16\\" WATERSHORT AM NAVY";812433D740;...'` parses to name
  `ESSENTIALS 16" WATERSHORT AM NAVY`, price 28.99, barcode preserved.
* **Multi-line quoted names**: `read_csv` is overridden with
  `csv.DictReader(io.StringIO(text))` because the base class splits lines
  first and would concatenate embedded newlines ("SET\n1PC" → "SET1PC").
  Verified: 0 wrong field counts in both fixtures.
* **Row filtering**: rows with empty/zero price are dropped (`keep_row`);
  the 0.10 EUR bag rows in the Split file are real products and are kept.

### Bug found and fixed during the scratch-import proof

`get_index` originally did `quote(unquote(href))` on the index hrefs, which
percent-encoded the scheme colon (`https:` → `https%3A`) and turned every
absolute href into a relative path under the index URL — every download would
have 404ed. The live page links each store CSV with an **absolute** href.
Fixed: absolute hrefs are used as-is (percent-encoded with `safe=":/"`);
relative hrefs resolve against the index URL. Two regression tests added
(`test_get_index_keeps_absolute_urls_intact`,
`test_get_index_resolves_relative_hrefs`); the pre-fix code failed the first.

## 3. Fixtures (`tests/fixtures/sportvision/`)

Two REAL files from two different stores, dated 2026-12-07:

| File | Size | Decision |
|---|---|---|
| `..._split_8316_roba_21_20261207_0600.csv` (Josipa Jovica 93, Split) | 883,890 B | **whole real file** (< 2 MB) — new format |
| `..._bani-75_10000_ZAGREB_8314_roba_21_20261207_0721.csv` (Bani 75, Zagreb) | 1,694,367 B | **real leading excerpt** of the 7,309,828 B full file: BOM + header + first 20,500 data lines verbatim, cut at a verified safe row boundary — old format |

The Bani excerpt keeps the old-format quirks intact (BOM, `\"` escapes,
epoch anchor dates, sale rows, 30-day-low column) so the parser tests exercise
both formats on real bytes.

## 4. Tests (`tests/crawler/store/test_sportvision.py`)

29 tests, all passing, all against the two real fixtures (plus monkeypatched
index HTML for `get_index`): price parsing (dot decimals in both formats),
unit price, barcode preservation + `sportvision:<id>` fallback for empty
barcodes, availability mapping (DA/NE/empty), sale-flag mirroring, anchor
price + epoch sentinel + ISO dates, row filtering (empty price dropped),
store-from-filename parsing (4 stores incl. edge cases), date extraction,
`_repair_old_format` (fixes the real shifted row; no-op on new format),
index date filtering + missing-date ValueError.

Proving command: `uv run --frozen pytest tests/crawler/store/test_sportvision.py -q -o addopts= .` → 29 passed.

## 5. Scratch-DB import proof (task 5)

**Never the live cjena DB.** Full commands and output:
`evidence/adapter-sportvision/scratch-import.txt`; the produced archive:
`evidence/adapter-sportvision/2026-12-07.zip` (layout `sportvision/{stores,products,prices}.csv`
+ `archive-info.txt` at the archive root, matching `crawler.crawl`'s output;
verified extractable into the chain-subdirectory layout `_import` expects).

Steps (script kept in the evidence narrative):

1. **Archive built by instantiating `SportVisionCrawler` directly** and
   following `crawl_chain`'s output logic (`ChainWriter` + `copy_archive_info`
   + `create_archive`) — **not** registered in `CRAWLERS`.
   **Limitation (noted per task):** the live crawl was limited to **3 of the
   57 stores** (Bani 75 Zagreb, Alfreda Nobela 4 Sesvetski Kraljevec,
   Avenija Dubrovnik 16 Zagreb) for politeness/time; all three downloaded
   live with HTTP 200. A fixtures-based fallback exists in the proof script
   but was not needed on the successful run.
2. **Scratch DB + private role** via the `tests/_db_provision.py` pattern
   (`provision_scratch(with_schema=True)`): unique role
   `cjena_scratch_<pid>_<random>`, unique database name, DSN only in process
   memory, postgres via `sudo -u postgres`. The live cjena DB was never
   touched; `DB_DSN` pointed only at the scratch DB (asserted in the proof:
   the bound DSN contains `cjena_scratch`).
3. **Schema completion as superuser** (documented `unaccent` quirk): on a
   fresh DB `psql.sql` leaves `idx_chain_products_name_trgm` missing and
   `immutable_unaccent` without a pinned `search_path`; the importer's
   non-owner role then fails `assert_schema_current`. Fixed with
   `ALTER FUNCTION ... SET search_path` + `CREATE INDEX` as superuser (the
   thing `ops/apply_schema.sh` would do — that script is referenced by
   `service/db/schema_ready.py` but does not exist in this repo; noted as a
   follow-up). DML granted to the private role; a minimal `cjena.fold_runs`
   stand-in created (production owns it via the ETL repo) so the freshness
   row is exercised.
4. **Importer run**: `service.db.import` `import_directory(...,
   compute_stats_flag=True)` against the scratch DB → **0 failed chains**.

Row counts verified in the scratch DB:

| Table | Rows |
|---|---|
| chains | 1 (`code = sportvision`) |
| stores | 3 |
| products | 14,682 |
| chain_products | 14,682 |
| prices | 19,836 |
| chain_prices | 14,682 |
| chain_stats | 1 |
| cjena.fold_runs | 1 (`verdict = folded`, ungated gate token present) |

Sample imported price row (special price present): `regular_price 90.99`,
`special_price 90.99`, `unit_price 90.99`, `best_price_30 99.99`,
`anchor_price 99.99`, `available True`, `anchor_price_date 2026-09-10`,
`price_date 2026-12-07`.

Deprovisioned afterwards (best-effort cleanup; names unique per call).

## 6. Project check (task 6)

```
uv run --frozen ruff check        → All checks passed!
uv run --frozen pytest -q -o addopts= .   → 846 passed, 6 skipped (clean run)
```

The clean run is green. However, `lane-done --wait` and repeated full-suite
runs surfaced **transient failures in pre-existing DB-dependent tests** whose
failing set moves between runs:

| Run | Failures |
|---|---|
| lane-done #1 | `test_add_ean_112.py` ×3 (same_ean_twice, concurrent_same_ean, different_ean) |
| lane-done #2 | `test_robustness.py::test_ensure_schema_self_heals_a_stale_scratch_db`, `test_users_register.py::test_sqli_probe_is_parameterised` |
| full-suite #4 | `test_fold_visibility.py::test_ungated_fold_is_visibly_different_from_gated_fold` (error) |

**Verification on plain main (per task 6):** ran the full suite on the plain
`main` worktree (`/home/tomi/Research/jobs/2026-12-06-cjena-hr/fork`, commit
`ddb36c4`). The **same 3 `test_add_ean_112.py` tests fail there too**
(3 failed, 1017 passed, 6 skipped). These are therefore **pre-existing,
environmental failures** — transient postgres contention on the shared rig
(many parallel adapter lanes hammering `sudo -u postgres`), not caused by this
lane. Each failing test **passes in isolation** when re-run alone. Per the
rule, unrelated tests were not fixed.

**Why this lane cannot cause them:** the commit is **purely additive** —
`git show --name-status` shows 7 new files (all `A`), zero modified existing
files. The failing tests (`test_add_ean_112`, `test_robustness`,
`test_fold_visibility`, `test_users_register`) are pre-existing files that
this lane does not touch and that never import `sportvision`.

**Branch freshness:** this branch is 10 commits behind `main` (other adapter
lanes — Prima Pharme, eKupi, JYSK, HGSpot, Links — merged after the branch
point). Verified `git diff 6402e3b main` for the adapter's dependencies
(`crawler/store/base.py`, `models.py`, `output.py`, `cities.py`,
`crawler/crawl.py`) is **empty** — the infrastructure this adapter builds on
is unchanged on main, so the merge is clean and the registry lane can register
`SportVisionCrawler` without adaptation.

## 7. Ordering guard (task 7)

`gh pr list -R bureksirovic-web/cjena-crawler --state open --search "511"`
returned `[]` at check time (also checked `gh pr view 511` in both
cjena-crawler and cjena-hr: the PR does not exist yet). Per the guard rule:
slept 300 s and re-checked, up to 3 times. Result recorded below.

RESULT: **PR #511 never opened.** `gh pr list -R bureksirovic-web/cjena-crawler
--state open --search "511"` returned `[]` on the initial check and on all 3
re-checks (sleep 300 between), and `gh pr view 511` could not resolve it in
either cjena-crawler or cjena-hr. Per the guard rule the lane proceeded
anyway; noted here for the orchestrator. (The only open PRs in
cjena-crawler at that time were #70 and #58.)

## 8. Deviations and follow-ups

* **Not registered in `CRAWLERS`** (registry lane owns `crawler/crawl.py`).
  Follow-up: register `SportVisionCrawler` in the `CRAWLERS` registry and add
  the chain to `chain_names` / `archive-info.txt` chain list in the registry
  lane.
* **Live crawl limited to 3 of 57 stores** in the scratch proof (politeness
  and time). The full 57-store crawl is ~2 min of throttled fetches plus
  download time (the Bani file alone is 7.3 MB); the archive/ importer path
  is store-count-agnostic, so the limitation does not affect correctness.
* **`ops/apply_schema.sh` referenced but missing** in
  `service/db/schema_ready.py`'s error message; the proof applied the schema
  completion manually as superuser. Follow-up: file an issue for the missing
  script (not this lane's files).
* **Duplicate `product_id`s within a store** (2,439 groups in the Split file,
  barcodes differ, e.g. BRIEF 2PK same id different EANs): accepted as-is;
  `ChainWriter`/`product_row` key by `product_id`, established behaviour.
* **`naziv_posebnog_oblika_prodaje` deliberately excluded from
  `OPTIONAL_COLUMNS`** so the old-format parse does not emit a misleading
  missing-column warning; the field is still mapped in `FIELD_MAP`.
* **CI note (task 9)**: GitHub Actions billing outage #503 — if
  `lane-done --wait` shows "account payments have failed" (not a test
  failure), the lane is DONE-by-local-checks; no CI retry loops.

## 9. Files committed (task 8)

Only the lane-owned paths (pre-commit hook enforces; `lane-owners` globs):

* `crawler/store/sportvision.py`
* `tests/crawler/store/test_sportvision.py`
* `tests/fixtures/sportvision/*` (2 files)
* `adapter-sportvision-report.md`
* `evidence/adapter-sportvision/*` (`scratch-import.txt`, `2026-12-07.zip`)