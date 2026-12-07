# Adapter-Školska-knjiga report — cjena-hr#536 (NN 101/2026 retail coverage)

## Verdict

**READY.** `crawler/store/skolska_knjiga.py` parses the real published files.
All project checks green: `ruff check`, `ruff format --check`, `ty check`, and
`pytest -q -o addopts= tests/crawler/store/test_skolska_knjiga.py` (8 passed).
Tests pass on two real fixtures fetched from the published cjenici directory,
plus a scratch-DB import proof.

## What the source is

- The shop page `https://shop.skolskaknjiga.hr/cjenici/` states the chain
  publishes its price lists in machine-readable CSV form under NN 101/2026,
  every working day by 8:00 for the current day, kept 30 days. The page loads
  its list through JavaScript; the files are served from
  `https://webshopskripta.skolskaknjiga.hr/cjenici/` with a `manifest.json`
  alongside it listing every published file with its date, sales location,
  kind and size (measured 2026-12-08).
- The file host is plain nginx, no WAF (measured 2026-12-08: default httpx UA
  gets HTTP 200). No 403 seen on any fetch.
- File names look like
  `38967655335#PRODAVAONICA#Masarykova_28_10000_Zagreb#P222#ROBA#26330#20261126_0301.csv`:
  OIB, kind of sales location (PRODAVAONICA = bookstore,
  PRODAJA_PUTEM_INTERNETA = webshop), address, location code, kind of list
  (ROBA = goods, USLUGA = services), storage number, publication date and
  time. The USLUGA file is the services list (delivery costs), identical for
  every sales location and not products, so it is skipped.
- CSV: UTF-8 **with BOM**, **semicolon**-separated, Croatian headers, 11
  columns. Prices use a decimal comma.

## Field mapping (crawler/store/skolska_knjiga.py)

| Field | Column | Notes |
|---|---|---|
| price | MP cijena | required |
| unit_price | Cijena za jedinicu mj. | optional; empty in every measured row, falls back to price |
| anchor_price | Bazna cijena | required |
| product | Naziv artikla | required |
| product_id | Šifra artikla | required |
| brand | Marka | optional; empty in every measured row |
| quantity | Neto količina | optional; empty in every measured row |
| unit | Jedinica mjere | required; always "komad" |
| barcode | Barkod / EAN barkod | optional column; both carry the same value; fallback `skolska_knjiga:<id>` when empty |
| available | — | **no column published** → None, not "unavailable" |
| special_price | — | set from price on rows where Akcija is "Da" |
| special_sale_type | — | **no sale-name column** → None |
| anchor_price_date | — | no date stated → None (ANCHOR_PRICE_DATE unset) |
| category | — | "" (registry: books) |

## Measurements on the full files

- 2026-12-07 webshop file: 2,237,876 B, 23,058 rows. Marka, Neto količina and
  Cijena za jedinicu mj. columns empty in every row. Barkod == EAN barkod
  wherever present (1,703 rows lack both). Akcija Da on 11 rows. All product
  codes unique. Unit always "komad".
- 2026-11-26 bookstore file: 2,751,355 B, 28,915 rows. Same column structure.
  Marka, Neto količina and Cijena za jedinicu mj. empty in every row. Barkod
  == EAN barkod wherever present (1,823 rows lack both). Akcija Da on 146
  rows. All product codes unique.
- The published files contain literal "?" where diacritics were lost upstream
  (e.g. "DURI?IN ?UVAR", 194 rows on 2026-11-26); kept as published.

## Fixtures (tests/fixtures/skolska_knjiga/)

- `skolska_knjiga_online_20261207_leading.csv` — real leading excerpt (header
  + 300 rows) of the 2026-12-07 internet-sales (webshop) file.
- `skolska_knjiga_store_20261126_leading.csv` — real leading excerpt (header
  + 300 rows) of a 2026-11-26 bookstore file, from a different publication
  day so the tests also cover format stability across versions.

## Evidence (evidence/adapter-skolska-knjiga/)

- `manifest_20261208.json` — the real manifest.json fetched 2026-12-08.
- `csv_header.txt` — the ROBA header, identical on 2026-11-26, 2026-12-01 and
  2026-12-07 (range requests).
- `notes.txt` — fetch notes and measurements.

## Scratch-DB import proof

The import proof at the bottom of the test module uses the scratch-DB pattern
(`tests/_db_provision.py`): a private database + role, the upstream schema,
the real importer, and row counts read back. NEVER the live cjena DB.

Counts asserted (2 stores = webshop + bookstore, 300 products per file, 595
distinct product IDs across the two fixtures):

- prices: 600
- stores: 2
- chain_products (skolska_knjiga): 595
- cjena.fold_runs: 1

## Rollback

Delete `crawler/store/skolska_knjiga.py`, `tests/crawler/store/test_skolska_knjiga.py`,
`tests/fixtures/skolska_knjiga/`, and `evidence/adapter-skolska-knjiga/`.
No changes to `crawler/crawl.py`, `service/chain_names.py`, or
`service/chain_categories.py`.