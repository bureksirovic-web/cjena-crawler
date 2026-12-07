# eKupi price-list adapter — report (issue bureksirovic-web/cjena-hr#522)

Verdict: **DONE** (adapter implemented, tests green, scratch-DB import proven).

Date: 2026-12-07. Worktree: `/home/tomi/worktrees/cjena-crawler/adapter-ekupi`,
branch `lane/adapter-ekupi`.

## 1. Published URL verification (issue step 1)

- Index: `https://www.ekupi.hr/hr/price-list-report`
  - `curl -sIL` → **HTTP 200**, `text/html;charset=UTF-8`. Server-rendered HTML
    with direct links to the daily XML files (no JS challenge).
  - The page lists roughly the last 30 days of files, as NN 101/2026 (now
    NN 132/2026) requires.
- Sample file (the newest at verification time), HEAD request:
  `https://www.ekupi.hr/medias/sys_master/price-list-reports/price-list-reports/h0f/h77/17059255648286/67567085531-ekupi-d.o.o-internetska-trgovina-Buzinski-prilaz-10-10010-Buzin-WEB01-CJENIK-ROBE-069-20261207-0700.xml?attachment=true`
  → **HTTP 200**, `Content-Type: text/xml`, `Content-Length: 28,491,354`
  (~28.5 MB).
- Previous day's file (20261206) also verified: **HTTP 200**, `text/xml`,
  28,493,199 bytes.
- File-name layout:
  `OIB-company-scope-street-number-zipcity-store-CJENIK-ROBE-sequence-date-time.xml`,
  e.g. `67567085531-ekupi-d.o.o-internetska-trgovina-Buzinski-prilaz-10-10010-Buzin-WEB01-CJENIK-ROBE-069-20261207-0700.xml`.
  The XML itself carries no store information; the store details come from the
  file name (parsed in `parse_store`).

## 2. File format (derived from the real files, not guessed)

- XML, UTF-8 (declaration `<?xml version='1.0' encoding='UTF-8'?>`), root
  `<priceList>`, one `<product>` element per row with lowercase snake_case tags.
- Measured facts (full 2026-12-07 file, 67,450 rows; 2026-12-06 file, 67,455):
  - `mpc` (price): decimal point, never empty, never 0.
  - `sidrena_cijena` (anchor price): empty in 3,330 rows of the 2026-12-07 file.
  - `sidreni_datum` (anchor date): `DD.MM.YYYY`; majority `10.09.2026`, plus
    `02.05.2025` and recent dates → per-row anchor date.
  - `poseban_oblik_prodaje`: `DA` (9,438) / `NE` (58,012) in the 2026-12-07 file.
  - `naziv_posebnog_oblika_prodaje`: only `"akcijska prodaja"`, only on DA rows.
  - `dostupnost`: `DOSTUPNO` / `NEDOSTUPNO` (base TRUE/FALSE value sets cover
    both after the existing normalization; the adapter maps it through
    `BOOL_MAP` like the other XML adapters).
  - `barkod`: empty for ~29% of rows; non-empty values are alphanumeric and
    include part numbers (`5727BKTU81`), comma-joined multiples
    (`695929017545,0695929017545`) and `.001` suffixes — not pure EANs.
  - `cijena_za_jedinicu_mjere` (unit price): present in 78 rows of the
    2026-12-07 excerpt; `jedinica_mjere` is often empty (kg/kom/l when present).
  - No duplicate `sifra` values; no test rows.
  - Of the DA rows: 2,598 have `mpc == sidrena_cijena`, 4,858 have
    `mpc < sidrena_cijena`, 1,982 other — confirming the published price on DA
    rows **is** the sale price.
- One price column plus a DA/NE flag and the sale name: on flagged rows the
  published price is the sale price and the regular pre-promo price is not
  published → `fix_product_data` mirrors `price` into `special_price` when
  `on_special` and no `special_price` was mapped (Konzum/Pet Centar pattern),
  so the fake-sale check (#507) sees the sale signal.

## 3. Implementation

- `crawler/store/ekupi.py` — `EkupiCrawler(BaseCrawler)`, `CHAIN = "ekupi"`,
  `INDEX_URL = https://www.ekupi.hr/hr/price-list-report`, `TIMEOUT = 120.0`
  (~28 MB file), `REQUEST_DELAY = 2.0` (issue rule: ≥2 s between retailer
  requests).
- Price mapping: `price ← mpc`, `unit_price ← cijena_za_jedinicu_mjere`,
  `anchor_price ← sidrena_cijena`.
- Field mapping: `product ← naziv` (required), `product_id ← sifra` (required),
  `brand ← marka`, `unit ← jedinica_mjere`, `barcode ← barkod`,
  `special_sale_type ← naziv_posebnog_oblika_prodaje`,
  `anchor_price_date ← sidreni_datum`. `quantity` and `category` are not
  published → mapped empty (row-optional), consistent with other adapters.
- Bool mapping: `available ← dostupnost`, `on_special ← poseban_oblik_prodaje`.
- `REQUIRED_COLUMNS`: naziv, sifra, marka, jedinica_mjere, mpc, sidrena_cijena,
  barkod, dostupnost, poseban_oblik_prodaje — a file missing one is a breaking
  change (raises via `check_xml_columns`).
- `OPTIONAL_COLUMNS`: cijena_za_jedinicu_mjere (required only "ako je
  primjenjivo" per NN 132/2026), naziv_posebnog_oblika_prodaje, sidreni_datum.
- `ANCHOR_PRICE_DATE = None`: `<sidrena_cijena>` carries no date; each row has
  its own in `<sidreni_datum>`.
- Rows with all three price tags empty are skipped (`keep_row`), counted in
  `_skipped_no_price`.
- `get_file_urls(date)` parses the index page links, strips the
  `?attachment=true` query before matching, filters for `CJENIK-ROBE` and the
  requested date, sorts by sequence number descending, and raises `ValueError`
  if no file matches.
- `parse_store(url)` extracts store id (`WEB01`), name (`eKupi webshop WEB01`),
  type (`webshop`) and address (zip/city/street) from the file name.
- `crawler/crawl.py` NOT edited (registry lane owns it) — registration is a
  follow-up (see §9).

## 4. Fixtures and trimming (issue step 3)

Both real files are ~28.5 MB, far over the 2 MB fixture cap, so fixtures are
**real leading excerpts**: the XML declaration + the first 1,200 complete
`<product>` elements + the closing `</priceList>`, encoding and structure
preserved.

- `tests/fixtures/ekupi/20261207-excerpt.xml` — 495,026 bytes, 1,200 products.
  Coverage: 207 DA rows, 834 real barcodes, 78 unit-price rows, 32 empty anchors.
- `tests/fixtures/ekupi/20261206-excerpt.xml` — 505,075 bytes, 1,200 products.
  Coverage: 287 DA rows, 853 real barcodes, 83 unit-price rows, 3 empty anchors.

N=1,200 was chosen so that DOSTUPNO rows appear (the files lead with
NEDOSTUPNO rows; the first DOSTUPNO rows occur at indices 1,139 and 709) and
every field variant is exercised, while staying under the cap.

## 5. Tests (issue step 4)

`tests/crawler/store/test_ekupi.py` — 15 tests, all passing against BOTH
fixtures: fixture presence, store details from the file name, whole-file parse,
price decimals, `parse_price` decimal-comma handling, unit price + fallback,
real kg unit-price row, real-vs-synthetic barcode classification, availability
values + per-row source check, sale-flag mapping (DA → sale type set and
`special_price == price`; NE → both empty), anchor price + ISO date, row
filtering for priceless rows, missing required tag raises, and the date pattern
matching real file names.

Proving command:

```
uv run --frozen pytest -q -o addopts= tests/crawler/store/test_ekupi.py
→ 15 passed in 0.45s
```

## 6. Scratch-DB import proof (issue step 5)

- The archive was built in the required format
  (`YYYY-MM-DD/<chain>/stores.csv|products.csv|prices.csv`) by instantiating
  `EkupiCrawler` **directly** (not registered in `CRAWLERS`), parsing the
  2026-12-07 fixture with `parse_xml`, and writing the CSVs with
  `crawler.store.output.ChainWriter`.
- Scratch DB provisioned via `tests/_db_provision.provision_scratch(with_schema=True)`
  (private DB + role); the schema completed and grants applied as the postgres
  superuser (`sudo -u postgres`); `cjena.fold_runs` created (its DDL lives in
  the job repo's `cjena_etl/spans.sql`, not this repo). **Never the live cjena
  DB**; `DB_DSN` pointed only at the scratch DB.
- Fixture-archive result (`evidence/adapter-ekupi/scratch-import.txt`):
  - `service.db.import` exit 0; failed chains: none.
  - chains(ekupi): 1; stores: 1; chain_products: 1,200; prices: 1,200.
  - prices with sale type: 207; with anchor price: 1,168; with anchor date: 1,168.
  - `cjena.fold_runs`: verdict `folded`, prices_in 1,200, n_stores 1.
  - products with synthetic barcode: 371 (the ~29% empty `barkod` rows).
- The **full live file** (2026-12-07, 67,450 products) was also crawled and
  imported against a second scratch DB as an end-to-end proof at production
  scale (`evidence/adapter-ekupi/scratch-import-full.txt`):
  - `service.db.import` exit 0; 1 chain in 1,358 s.
  - chains(ekupi): 1; stores: 1; chain_products: 67,450; prices: 67,450.
  - prices available=true: 44,480; with sale type: 9,438; with anchor price: 64,120.
  - `cjena.fold_runs`: verdict `folded`, prices_in 67,450, n_stores 1.

## 7. Acceptance criteria and proving commands

| # | Criterion | Command / evidence | Result |
|---|-----------|--------------------|--------|
| 1 | Published URL reachable, file pattern confirmed | curl HEAD probes (§1) | index 200; file 200 text/xml ~28.5 MB |
| 2 | Adapter on BaseCrawler pattern, CHAIN="ekupi", anchor/sale/availability mapped (#507/#509) | `crawler/store/ekupi.py`; format analysis §2 | done |
| 3 | 2 real sample files in fixtures | `tests/fixtures/ekupi/*` (§4) | done, trimmed excerpts noted |
| 4 | Parser tests vs BOTH fixtures, pytest passes | `uv run --frozen pytest -q -o addopts= tests/crawler/store/test_ekupi.py` | 15 passed |
| 5 | Scratch-DB import proof, row counts verified | `evidence/adapter-ekupi/scratch-import.txt` (§6) | 1/1200/1200 rows, 0 failed chains; full file 67,450 proven |
| 6 | Lint + full suite green | `uv run --frozen ruff check && uv run --frozen pytest -q -o addopts=` | ruff clean; 903 passed, 6 skipped |
| 7 | Ordering guard (#511 before adapter PR) | `gh pr list ... --search "511"` + `gh pr list --state merged` (§8) | #511 merged as PR #60; proceeded, noted |

## 8. Ordering guard (#511)

`gh pr list -R bureksirovic-web/cjena-crawler --state open --search "511"`
returned `[]` on the initial check and on three re-checks at 300 s intervals
(attempts 1–3, all empty). Issue #511 ("chain `category` field") is CLOSED in
cjena-hr and its prerequisite work was **merged** rather than left open:

- `gh pr list --state merged --search "511"` → PR #60
  "Add chains.category for NN 101/2026 retail coverage (#511)", merged
  2026-12-07T20:44:46Z, present on `gh/main` (`00aae04`).

The ordering prerequisite is therefore satisfied (the #511 work is in the base);
this branch was fast-forwarded onto `gh/main` before committing. Proceeding and
noting per the issue instruction.

## 9. Deviations

- Fixtures are real leading excerpts (1,200 products), not whole files — both
  real files are ~28.5 MB, far over the 2 MB cap. Declaration, encoding and
  structure preserved; N chosen for DOSTUPNO coverage (§4).
- The unaccent schema quirk (`unaccent('unaccent', $1)` literal cannot be
  resolved during IMMUTABLE inlining on a fresh DB) leaves the trgm index and
  the function's search_path stamp missing; completed as the postgres superuser
  in the proof script, as in the other adapter lanes.
- `barkod` values are not pure EANs (part numbers, comma-joined multiples,
  `.001` suffixes); non-8+-digit values fall back to the synthetic
  `ekupi:<sifra>` barcode in `products.csv` (371 of 1,200 fixture rows).
- CI runs two checks beyond the lane check (`ruff format --check` and
  `ty check`); both flagged this adapter and were fixed before merge:
  `ruff format` applied to the adapter/tests/evidence scripts, and the XML
  row filter renamed `keep_row` → `keep_xml_row` (the base `keep_row`
  filters CSV rows, so overriding it with an lxml-element signature is an
  invalid Liskov override). Final CI: GREEN (run 47927718785).

## 10. Follow-ups

- **Registration pending registry lane**: `crawler/crawl.py` must import and
  register `EkupiCrawler` (owned by the registry lane; not touched here), and
  `chain_names` needs an `ekupi` entry.
- `enrichment/stores.csv` has no `ekupi` row yet; the single webshop store uses
  `store_id="WEB01"` from the file name and may need an explicit map entry.
- The full-file import is slow because `add_ean` is one round-trip per product
  (~20 ms measured; 67,450 products ≈ 22 min). A batched `add_ean` path would
  speed up all large chains; not in scope here.
- `jedinica_mjere`/`quantity` are not published as separate tags, so per-unit
  pricing depends on `cijena_za_jedinicu_mjere` being present (78 of 1,200
  fixture rows); the fallback `unit_price = price` keeps those rows usable.