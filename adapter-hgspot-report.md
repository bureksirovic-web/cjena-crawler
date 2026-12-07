# HGSpot price-list adapter — report (issue bureksirovic-web/cjena-hr#519)

Lane: `lane/adapter-hgspot` · Worktree: `/home/tomi/worktrees/cjena-crawler/adapter-hgspot` · Date: 2026-12-07.

## Verdict

**DONE (local checks green).** New `crawler/store/hgspot.py` adapter on the existing
`BaseCrawler` pattern, `CHAIN = "hgspot"`, mapping every NN 132/2026 field. 21 unit tests
pass against **two real downloaded price-list files** (one webshop, one physical store),
and a full scratch-DB import proof ran against a private scratch database (never the live
cjena DB): 13 stores, 16,302 chain products, 211,219 prices, price date 2026-12-07.

Project check `uv run --frozen ruff check && uv run --frozen pytest -q -o addopts= .` is
green (ruff: All checks passed; pytest: 909 passed, 6 skipped).

## 1. Published URLs re-verified (statuses recorded)

Re-verified 2026-12-07 with a browser User-Agent (`Mozilla/5.0 (X11; Linux x86_64) ...
Chrome/131.0 Safari/537.36`), ≥2 s between requests:

| URL | Status | Notes |
| --- | --- | --- |
| `https://www.hgspot.hr/cjenik` | 200 | index page, lists recent price-list files |
| `https://www.hgspot.hr/cjenik?view=poslovnice` | 200 | one CSV per store + a service centre |
| `https://www.hgspot.hr/cjenik?view=webshop` | 200 | the online-store CSV |
| direct CSV download (store file) | 200 | content-length 2,009,850 B |
| direct CSV download (webshop file) | 200 | content-length 1,918,616 B |

The index keeps roughly the last 30 days and accepts `?date=YYYY-MM-DD`; a date outside the
archive **silently falls back to the newest file**, so the adapter takes the date from the
file names and checks it against the requested date (raises `ValueError` if no file matches).

## 2. File format

Two formats are accepted (the chain changed format on 2026-11-25, NN 132/2026):

**New format (since 2026-11-25 / NN 132/2026):**
- Delimiter `;`, UTF-8 **with BOM**, CRLF, all fields quoted.
- Columns: `NAZIV PROIZVODA; ŠIFRA; MARKA; MPC; AKCIJA; BARKOD; BAZNA CIJENA`.
- `MPC` = price (dot decimals), `AKCIJA` = `DA`/`NE` sale flag, `BAZNA CIJENA` = anchor price
  (NN 132/2026 renamed the anchor column; the old header was `SIDRENA CIJENA`).
- File names encode OIB, point-of-sale type, street/number, ZIP, city, PJ, date and time, e.g.
  `65553879500_PRODAVAONICA_Avenija_Dubrava_35_10040_Zagreb_-_Dubrava_PJ_Zagreb_-_Dubrava_ROBA_1_20261207_1045.csv`.

**Old format (until 2026-11-24 / NN 101/2026):**
- Columns: `ŠIFRA; BARKOD; NAZIV PROIZVODA; MARKA; CIJENA; AKCIJA; SIDRENA CIJENA`.
- File names carried only the city, e.g. `HGSPOT - Osijek - 20-11-2026 10-45.csv`.

The chain publishes **no unit, no unit price, no quantity, no category, no availability**, so
those fields stay empty and `available` stays `None` (issues #507 fake-sale and #509 stock
depend on what the chain actually publishes; see §7 follow-ups).

## 3. Field mapping (every NN field)

`PRICE_MAP` / `FIELD_MAP` / `BOOL_MAP` in `crawler/store/hgspot.py`:

| Source column | Target field | Handling |
| --- | --- | --- |
| `MPC` (new) / `CIJENA` (old) | `price` | required; dot decimals; `parse_price` |
| — | `unit_price` | not published; falls back to `price` |
| — | `best_price_30` | not published |
| `BAZNA CIJENA` (new) / `SIDRENA CIJENA` (old) | `anchor_price` | required; the anchor price |
| `AKCIJA` (`DA`/`NE`) | `on_special` → `special_price` | sale flag; `fix_product_data` mirrors `price` into `special_price` when `on_special` is true (konzum/tisak pattern, issue #37) |
| `NAZIV PROIZVODA` | `product` | required |
| `ŠIFRA` | `product_id` | required; unique per file (0 dupes) |
| `MARKA` | `brand` | optional |
| `BARKOD` | `barcode` | optional; empty → fallback `<chain>:<product_id>` = `hgspot:<product_id>` |
| — | `quantity` / `unit` / `category` | not published; empty |
| — | `available` | not published; stays `None` |

`ANCHOR_PRICE_DATE = datetime.date(2026, 9, 10)` — the NN 132/2026 reference date for
"ostala roba" (applies to HGSpot electronics; same as `gavranovic.py`).

## 4. Acceptance criteria and proving commands

Each criterion with the command that proves it (run from the worktree root):

1. **Adapter exists on the BaseCrawler pattern with CHAIN="hgspot".**
   `grep -n 'CHAIN = "hgspot"' crawler/store/hgspot.py` → line 45.
2. **Every NN field is mapped.** See §3; proven by the whole-file parse tests in
   `tests/crawler/store/test_hgspot.py` (asserts price, anchor_price, sale flag, barcode,
   brand, product, and that unit/quantity/category/available are empty/None).
   `uv run --frozen pytest -q -o addopts= tests/crawler/store/test_hgspot.py` → 21 passed.
3. **Sale flag → special_price.** Test asserts 768 `DA` rows in the webshop fixture get
   `special_price == price` and `special_price` stays empty on `NE` rows.
4. **Anchor price captured with the NN 132/2026 date.** Test asserts `anchor_price` is set
   and `anchor_price_date == 2026-09-10`.
5. **Barcode fallback.** Test asserts an empty `BARKOD` (webshop row `068768`-style, 150 empty
   in webshop, 1 in store) yields `hgspot:<product_id>`.
6. **Both real fixtures parse end-to-end.** `tests/crawler/store/test_hgspot.py` runs the whole
   file through the parser for both fixtures (webshop 15,715 rows; Split store 16,292 rows).
7. **Scratch-DB import proof (never live DB).** See §5 and
   `evidence/adapter-hgspot/scratch-import.txt`.
8. **Project check green.** `uv run --frozen ruff check && uv run --frozen pytest -q -o addopts= .`
   → ruff "All checks passed!"; pytest "909 passed, 6 skipped".

## 5. Scratch-DB import proof

Full commands and output are in `evidence/adapter-hgspot/scratch-import.txt`. Summary:

- A private scratch database + role were provisioned via `tests/_db_provision.py`
  (`provision_scratch(with_schema=True)`), then deprovisioned at the end. **The live cjena DB
  was never touched**; `DB_DSN` pointed only at the scratch database.
- The two `ops/apply_schema.sh` steps were applied as the superuser (pin
  `immutable_unaccent` search_path; create `idx_chain_products_name_trgm`), and the private
  role was granted DML, so `service.db.import` could run.
- The hgspot chain was **not** registered in `CRAWLERS` (that registry is owned by another
  lane); the archive was produced by instantiating `HgspotCrawler` directly and following
  `crawler.crawl.crawl_chain`'s output logic (`ChainWriter`).

Result (scratch DB row counts):

| Object | Count |
| --- | --- |
| chains | 1 (`hgspot`) |
| stores | 13 |
| chain_products | 16,302 |
| prices | 211,219 |
| price date | 2026-12-07 |

Importer exit code 0. The 13 stores = 11 PRODAVAONICA + 1 SERVIS + 1 WEB_PRODAJA. The
freshness-row warning (`cjena.fold_runs` does not exist) is expected and documented in
`service/db/import.py` ("The row is best-effort"); the chain import still succeeds.

## 6. Fixtures

Two **real** files downloaded from the retailer (different store types), stored whole (each
< 2 MiB, no trimming) in `tests/fixtures/hgspot/`:

| Fixture | Source | Size (B) | md5 |
| --- | --- | --- | --- |
| `webshop_20261207.csv` | webshop view | 1,918,616 | `13c514f34b6d6c8018657ac499620147` |
| `store_split_20261207.csv` | Split (Sucidar) store view | 2,009,850 | `6fdf6c6c003a7572c28cfb98c91f9807` |

Data facts observed (used to write the tests): `ŠIFRA` unique per file (0 dupes); min price
0.2; empty `BARKOD` — webshop 150, store 1; no scientific-notation barcodes; no comma
decimals; 42 fields contain `;` inside quotes (so header parsing in tests uses `csv.reader`,
not `line.split(";")`); `DA` rows — 111 with `MPC < BAZNA`, 613 equal, 44 `MPC > BAZNA`
(median discount 11.56 %).

## 7. Deviations and follow-ups

- **Not registered in `CRAWLERS` / `chain_names`.** `crawler/crawl.py` and the chain-name
  registry are owned by the registry lane, so this lane did not touch them. `hgspot` is
  already pre-registered in `service/chain_categories.py` as `electronics_home` (merged in
  cjena-crawler PR #60), so the category is ready; the `CRAWLERS`/`chain_names` entry is a
  follow-up for the registry lane.
- **`chains.category` not yet wired into the importer.** `service/db/psql.py` inserts chains
  with `code` only; the category column exists (PR #60) but the importer does not populate it
  yet. Out of scope for this lane; noted for the registry/import lane.
- **Availability (#509) and fake-sale (#507).** HGSpot publishes no stock/availability, so
  `available` stays `None`; the `AKCIJA DA` flag is mirrored into `special_price` per the
  established sale-flag pattern. Downstream #507/#509 will need whatever the chain adds later.
- **Two bugs fixed during development** (in this lane's file, no external impact):
  1. `get_index` passed the full URL to `date_from_filename`, whose patterns are `^`-anchored,
     so no link ever matched and the available set was empty. Fixed by stripping the path
     (`rsplit("/", 1)[-1]`) before matching.
  2. `quote()` encoded the `:` in absolute URLs, so `urljoin` treated them as relative. Fixed
     with `quote(..., safe=":/")`.
- **Store identity keyed on the PJ field** (new format) / place (old format), verified to
  produce identical slugs across the format change for all 12 locations (e.g. Split →
  `split_sucidar`), so identity is stable when the retailer changes format.
- **Pre-existing flaky test (filed, not fixed here — not this lane's file).**
  `tests/test_users_register.py::test_key_not_in_git_tracked_files` intermittently fails CI
  (~1/64 of runs) because a `secrets.token_urlsafe(32)` key can start with `-`, which git grep
  then parses as an option (exit 129, not 1). It failed on this PR's first CI run and passed on
  rerun; it is byte-identical on `main` and outside this lane's owned files, so it was left
  as-is per the "don't fix unrelated" rule and **filed as cjena-hr#568** (one-line fix: add the
  `--` separator). See §9.

## 8. Ordering guard (PR #511)

`gh pr list -R bureksirovic-web/cjena-crawler --state open --search "511"` returned no open
PR, because the prerequisite was already **merged**: cjena-crawler PR #60 "Add chains.category
for NN 101/2026 retail coverage (#511)" merged 2026-12-07T20:44:46Z. This is stronger than
"open" — the category work is in `main` before this adapter PR. The lane branch was
fast-forwarded to `gh/main` so the adapter sits directly on top of that merge (0 ahead /
0 behind before this lane's commit). No sleep/recheck loop was needed.

## 9. CI outcome

The first CI run (Build, run 47922974902) failed on
`tests/test_users_register.py::test_key_not_in_git_tracked_files` — **not** the #503 billing
outage (lint and `ty` passed; pytest failed after 43 s, not ~2 s). This is a **pre-existing
flaky test**, byte-identical on `main` and untouched by this lane: it runs
`git grep -c --fixed-strings <key>` where `key = secrets.token_urlsafe(32)`; when the random
key's first character happens to be `-` (~1/64 of runs), git grep parses it as an option and
exits 129 instead of 1. Reproduced locally (exit 129 without `--`, exit 1 with `--`). One
rerun of the same run went **green**.

Filed as **cjena-hr#568** (S3, labels finding/S3/test/bug) with the one-line fix (add the `--`
end-of-options separator). It is a CI-red finding, matching the repo convention of filing
CI-red issues on their own (e.g. #552); no existing triage issue or duplicate was found.

The #503 billing-outage note (jobs fail ~2 s with "account payments have failed") did not
apply to this PR's CI; had it appeared, the status would be "CI blocked by #503; local check
green" with no retry loop. Local check is green (§4, item 8) and CI is green after one rerun.

## Files changed (only allowed files)

- `crawler/store/hgspot.py` (new)
- `tests/crawler/store/test_hgspot.py` (new)
- `tests/fixtures/hgspot/webshop_20261207.csv`, `tests/fixtures/hgspot/store_split_20261207.csv` (new)
- `adapter-hgspot-report.md` (this file)
- `evidence/adapter-hgspot/scratch-import.txt` (new)