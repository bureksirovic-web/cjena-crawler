# Adapter-Deichmann report — cjena-hr#538 (NN 101/2026 retail coverage)

## Verdict

**READY.** `crawler/store/deichmann.py` parses the real published files.
The pricelist page is an Angular app, but its CSV links are
server-rendered into the HTML and the files sit on an ungated CDN — no
browser needed (measured 2026-12-08: plain curl, default user agent, HTTP
200 on both the page and the CSVs). Tests pass on two real fixtures plus a
scratch-DB import proof.

## What the source is

- Index page `https://www.deichmann.com/hr-hr/pricelist` (HTTP 200, default
  UA) server-renders **55 per-store CSV links** on `asset.deichmann.com`,
  all dated 2026-12-07 in the page fetched that day; the date is also in the
  URL path (`.../pricelist/dhr/YYYYMMDD/...`). The per-file `v<number>`
  version segment differs per file, so hrefs are read from the page, never
  constructed. The page keeps **no history** (one day only).
- File names carry the OIB (60959154399), a store code (`DHR<n>`, one 4-digit
  DHR1798), and a `ROBA` (goods) marker, e.g.
  `60959154399_ZAGREB_AVENUE_MALL_AVENIJA_DUBROVNIK_16_DHR1_ROBA_001_20261207_0700.csv`.
- CSV: UTF-8 **without BOM**, **comma**-separated, LF, 12 Croatian columns
  (measured on two full files: 13,879 and 12,217 rows). See
  `evidence/adapter-deichmann/notes.md` for the full fill-rate table.

## Field mapping (crawler/store/deichmann.py)

| Field | Column | Notes |
|---|---|---|
| price | Maloprodajna cijena | required; on sale rows it is the sale price |
| unit_price | Cijena za jedinicu mjere | column empty in every row measured → falls back to price |
| anchor_price | Bazna cijena | required |
| product | Naziv robe | required |
| product_id | Šifra robe | required |
| brand | Marka robe | optional (never blank in the measured files) |
| unit | Jedinica mjere | column exists, empty in every row measured |
| barcode | EAN Barkod | required column; ~95/13,879 rows blank → fallback `deichmann:<id>` |
| available | — | **no column published** → None, not "unavailable" |
| special_price | — | = price on rows whose Poseban oblik prodaje is set |
| special_sale_type | Poseban oblik prodaje | "Sale -<pct>.0%", p measured 20..93 |
| anchor_price_date | Datum bazne cijene | per-row date, d.m.Y, parsed to ISO |
| category | — | "" (registry: fashion, already in chain_categories) |

`barkod robe` (internal article code, filled on every row) has no Product
field and is left alone. Store identity comes from the file name:
`store_id="DHR<n>"`, name = the published store text reformatted
("Deichmann ZAGREB AVENUE MALL AVENIJA DUBROVNIK 16"); city/street/coords
stay empty — the chain publishes no address in the files and
enrichment/stores.csv has no deichmann rows yet (follow-up for the data
lane; never invented).

Sale semantics verified on real rows: 24.49 = 34.99 × 0.70 on a
"Sale -30.0%" row; the regular price is not published separately, the anchor
price is the reference. Article numbers repeat within a file (variant rows:
10 of 300 in the excerpts); rows are parsed as published, the importer
dedupes per store (last row per code wins).

## What the file lacks (not invented)

- **Availability**: no column → `available=None` (absence ≠ unavailable).
- **Unit/unit price**: columns exist but are empty in every row measured.
- **Per-product category**: not published → registry category (fashion).
- **Store address/coordinates**: not published in the files.

## Fixtures and evidence

- `tests/fixtures/deichmann/deichmann_dhr1_20261207_leading.csv` — header +
  300 rows of the real DHR1 file (13,879 rows total, fetched 2026-12-08).
- `tests/fixtures/deichmann/deichmann_dhr20_20261207_leading.csv` — header +
  300 rows of the real DHR20 file (12,217 rows total).
- `evidence/adapter-deichmann/pricelist_index_20261208.html` — the real
  index page (425,509 bytes), fed to `get_index` in tests without network.
- `evidence/adapter-deichmann/notes.md` — measurements on the full files.

## Scratch-DB import proof (tests/crawler/store/test_deichmann.py)

Private scratch DB + role via `tests/_db_provision.py` (the #193 pattern),
superuser grants + minimal `cjena.fold_runs` mirror (same prep as the
sibling-lane proofs), the real `service.db.import` importer, archive written
through `ChainWriter`/`create_archive`. NEVER the live cjena DB.

Counts asserted on the scratch DB (2 stores DHR1 + DHR20):

- prices: 580 (290 distinct article numbers per file; the 300-row excerpts
  contain variant duplicates, deduped within each file)
- stores: 2
- chain_products (deichmann): 571 (union of the two files' article numbers)
- cjena.fold_runs rows: 1

## Checks run

- `uv run --frozen ruff check` — All checks passed
- `uv run --frozen ruff format --check` — clean
- `uv run --frozen ty check` — All checks passed
- `uv run --frozen pytest -q -o addopts=` — see lane-check log; the
  deichmann file alone: 12 passed

## Blockers

None. CDN reachable, format consistent across the two full files of the
day. Registration in `crawler/crawl.py` (CRAWLERS dict) is owned by the
integration lane; `service/chain_categories.py` already carries
deichmann → fashion.