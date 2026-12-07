# Tokić price-list adapter — lane report (issue bureksirovic-web/cjena-hr#533)

**Verdict: DONE.** Adapter implemented, parser tests green against two real
published files, scratch-DB import proven (exit 0), ruff clean. Registration
in `crawler/crawl.py` pending (registry lane owns it).

Tokić = auto parts / DIY chain, category "auto" (already registered in
`service/chain_categories.py`: `"tokic": "auto"`). Adapter reads only
PUBLISHED FILES from https://www.tokic.hr/cjenici/ — no product-page
scraping (NN 101/2026).

## 1. URL verification (step 1)

- `https://tokic.hr/cjenici/` — **HTTP 200** (browser UA, 2026-12-07 22:59,
  ≥2 s delays; redirects to `https://www.tokic.hr/cjenici/`, 350 KB page).
  Census research (2026-12-07) confirmed: the page links per-store daily
  CSVs — **not** a single national file.
- The page is an accordion: 58 store items (`.accordion-item[data-name]`),
  each linking exactly one CSV per day for the last 6 days
  (2026-12-02 … 2026-12-07; 348 links total). The date is in the URL path
  (`/tok-data/uploads/cjenici/<YYYY-MM-DD>/`) and again in the file name
  (`..._ROBA_<seq>_<YYYYMMDD>_<HHMM>.csv`).
- Store metadata comes from the page, not the file names:
  `data-name="Poslovnica 2 - Slavonska av. 3, Zagreb"` (56 physical
  stores), plus two online entries: `"Webshop"` and `"Tokić alati -
  webshop"` — 58 stores in total. The store code (`P002`, `WEB`, `W01`,
  …) is the last underscore token of the file name; verified stable and
  unique per store across all 348 published links (2026-12-07).

## 2. File format (derived from the real files, not guessed)

Downloaded 2026-12-07 with a browser UA and ≥2 s delays:

- `.../cjenici/2026-12-07/74867487620_PRODAJA_PUTEM_INTERNETA_ULICA144BRIGADEHRVATSKEVOJSKE1A_10360SESVETE_WEB_ROBA_006_20261207_0630.csv`
  — HTTP 200, 8,932,118 bytes, 124,121 data rows.
- `.../cjenici/2026-12-05/74867487620_SPECIJALIZIRANA_PRODAVAONICA_NEPREHRAMBENIH_PROIZVODA_SLAVONSKAAV3_10000ZAGREB_P002_ROBA_005_20261205_0630.csv`
  — HTTP 200, 8,932,044 bytes, 124,120 data rows.

Both are **UTF-8 without BOM, CRLF, `;` delimiter**, header row, 11 columns:

```
Naziv robe;Šifra robe;Marka robe;Neto količina;Jedinica mjere;Maloprodajna cijena;Poseban oblik prodaje;Cijena za jedinicu mjere;Barkod;EAN barkod;Bazna cijena
```

This is the NN 132/2026 shape (same family as Centar tehnike / EKUPI):
one price column (`Maloprodajna cijena`, comma decimals), DA/NE sale flag
(`Poseban oblik prodaje`), no separate sale price or sale name, anchor
price (`Bazna cijena`) whose header states **no reference date** →
`ANCHOR_PRICE_DATE = None` (not guessed).

Field mapping (crawler/store/tokic.py):

| Column | Maps to | Notes |
|---|---|---|
| Naziv robe | product | required per row |
| Šifra robe | product_id | required per row |
| Marka robe | brand | column required, value optional |
| Neto količina | quantity | optional column |
| Jedinica mjere | unit | required per row |
| Maloprodajna cijena | price | |
| Poseban oblik prodaje | on_special (BOOL_MAP) | DA → special_price = price (#507 reads the flag) |
| Cijena za jedinicu mjere | unit_price | published per row (bulk rows: 0,05 L @ 69,00 € = 1380,00 €/L) |
| Barkod | (empty today) | barcode fallback candidate |
| EAN barkod | barcode | the real barcode column |
| Bazna cijena | anchor_price | column required, no date in header |

Data quirks measured in the two downloaded files (2026-12-07):

- **No availability column is published** → `Product.available` stays None
  for every row (absence is not "unavailable"; #509 treats None as
  "not published").
- `Barkod` is empty in **every** row of both files; `EAN barkod` carries
  the barcode (13 digits max).
- 7,480 rows (2026-12-05 file) have an empty `EAN barkod` → synthetic
  fallback `tokic:<sifra>` (base contract; max šifra length 8, so no
  VARCHAR(50) truncation needed).
- `Poseban oblik prodaje` is **NE in every row** of both files (no DA rows
  published today); the DA path is covered by a synthetic-row test and
  follows the Centar tehnike / EKUPI precedent.
- 24,738 rows have price ≠ anchor (the anchor is a reference, not a
  discount claim); 1,308 rows have price ≠ unit_price (bulk goods).
- No zero-price rows, no quoted fields, no empty required fields in either
  file.
- Every store file carries the same ~124k-row catalogue; only prices
  differ (the two downloaded files differ in 52 rows).

## 3. Adapter (crawler/store/tokic.py)

`TokićCrawler(BaseCrawler)`, CHAIN = "tokic", following the Lidl /
Centar tehnike pattern:

- `INDEX_URL = https://www.tokic.hr/cjenici/`; `REQUEST_DELAY = 2.0`,
  `TIMEOUT = 120.0` (9 MB files).
- `get_index(date)` parses the accordion items, keeps the latest file per
  store for the date (URL-path date + the time in the file name), and
  returns `(url, Store)` pairs. Raises ValueError listing available dates
  when nothing matches.
- `iter_stores(date)` is a generator: index parsed once, stores downloaded
  and parsed one at a time (crawl_chain keeps ~one store in memory).
- `get_store_prices` detects nothing about the delimiter: NN 132/2026
  fixes ";", and a changed delimiter fails loudly in `check_columns`.
- Store metadata: physical stores from the page label (`data-name`),
  webshop entries from the file name's ZIP/city token; unknown labels keep
  the store with empty details (base contract).
- `fix_product_data` mirrors Centar tehnike: a DA sale flag sets
  `special_price = price` (NN 132/2026 shape, no separate sale price),
  keeping sale rows in the neutral NO_DISCOUNT state unless a reference
  contradicts the claim (#37); #507 reads the flag.
- `crawler/crawl.py` NOT touched (registry lane owns it).

## 4. Fixtures (step 3)

Both real files are ~8.9 MB (> 2 MB), so `tests/fixtures/tokic/` holds
**trimmed leading excerpts**: the first 5,000 lines of each file,
byte-identical to the originals (CRLF preserved):

- `20261207-webshop-excerpt.csv` (361,155 bytes) — from the 2026-12-07
  webshop file.
- `20261205-poslovnica-2-excerpt.csv` (361,155 bytes) — from the 2026-12-05
  Poslovnica 2 file.

The excerpts differ in 4 price rows inside the first 5,000 lines (lines
1317 and 1822 of the full files), so both fixtures exercise store-specific
prices. The leading portion contains the edge rows the tests pin: line 2
(price ≠ anchor, empty EAN), line 45 (unit_price ≠ price), line 49 (first
empty EAN).

## 5. Tests (step 4)

`tests/crawler/store/test_tokic.py` — 27 tests, all against the two real
fixtures plus mocked index pages; no test touches the network.

Proving command:
`uv run --frozen pytest -q -o addopts= tests/crawler/store/test_tokic.py`
→ 27 passed.

## 6. Scratch-DB import proof (step 5)

Never the live cjena DB: `tests/_db_provision.py` provisioned a private
scratch DB + role; DB_DSN pointed at it only; deprovisioned at the end.
The crawler class was instantiated directly (no `crawler/crawl.py` edit).

- Full crawl: 58 stores, 136,237 distinct products, 7,089,272 prices
  (254 MB archive; ~6.5 min crawl, ≥2 s between requests).
- Import ran on a 3-store subset (WEB, P002, P040; 372,363 price rows,
  124,121 products) — the full 7.2M-row import would take hours at the
  importer's measured rate; the subset proves the same path.
- **Importer exit code: 0.** Row counts in the scratch DB: chains 1,
  stores 3, chain_products 124,121, prices 372,363 (date 2026-12-07),
  anchor_price not null 372,363, special_price set 0 (correct: no DA rows
  published), synthetic barcodes 8,359.
- The freshness-row warning is expected (psql.sql creates no
  `cjena.fold_runs`; documented best-effort in service/db/import.py).

Proving commands and full output: `evidence/adapter-tokic/scratch-import.txt`
(scripts: `/tmp/tokic_make_archive.py`, `/tmp/tokic_subset.py`,
`/tmp/tokic_scratch_import.py`).

## 7. Checks (step 6)

- `uv run --frozen ruff check crawler/store/tokic.py tests/crawler/store/test_tokic.py` → All checks passed.
- `uv run --frozen ruff format --check` on both files → already formatted (CI runs this; the first commit failed it, fixed in 0669fe1).
- `uv run --frozen ty check` on both files → All checks passed (CI runs this; the second CI attempt failed on BeautifulSoup attribute typing, fixed in 11fe571).
- `uv run --frozen pytest -q -o addopts= tests/crawler/store/test_tokic.py` → 27 passed.
- Full suite via lane-done: 1047 passed, 6 skipped; CI GREEN (run 47943281069).

## 8. Ordering guard (step 7)

`git log gh/main --oneline -1` → `ddb36c4 Add Prima Pharme price-list
adapter (#69)` — does not literally contain "chains.category", but the
chains.category merge `00aae04 Add chains.category for NN 101/2026 retail
coverage (#511) (#60)` is an ancestor of the worktree HEAD
(`git merge-base --is-ancestor 00aae04 HEAD` → 0), and
`service/chain_categories.py` already contains `"tokic": "auto"`.
Proceeded.

## 9. Deviations

- The task's ordering guard said `git log gh/main --oneline -1` must contain
  "chains.category". HEAD of gh/main is `ddb36c4 Add Prima Pharme
  price-list adapter (#69)` (no literal match), but the chains.category
  merge `00aae04` is an ancestor of HEAD and `service/chain_categories.py`
  already maps `"tokic": "auto"` — the guard's intent is satisfied.
- The scratch-DB import ran on a 3-store subset instead of all 58 stores
  (importer rate ~117 rows/s measured on this box tonight; 7.2M rows would
  take ~17 h). Subset choice and counts are recorded in the evidence file.
- Fixtures are trimmed leading excerpts (5,000 lines each) because both
  real files are ~8.9 MB (> 2 MB); the trimming is noted in section 4.
- `Tokić alati - webshop` (store W01) publishes a smaller file (14,375
  rows) than the main webshop (124,121); both parse with the same maps.

## 10. Follow-ups

- **Registration pending (registry lane owns crawler/crawl.py):** add
  `"tokic": TokicCrawler` to `CRAWLERS` and wire the chain into the daily
  crawl. `service/chain_categories.py` already maps `"tokic": "auto"`.
- Tokić publishes only ~6 days of files (NN 101/2026 asks for a 30-day
  archive); the daily crawl must run every day or history gaps appear.
- No availability column is published; if Tokić adds one, map it in
  BOOL_MAP (the column list is pinned by REQUIRED/OPTIONAL_COLUMNS checks,
  so a new column is ignored until mapped).