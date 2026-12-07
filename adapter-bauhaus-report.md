# Adapter-Bauhaus report — cjena-hr#541 (NN 101/2026 retail coverage)

## Verdict

**READY.** `crawler/store/bauhaus.py` parses the real published files. All
project checks green: `ruff check`, full `pytest -q -o addopts=` (1153 passed,
6 skipped), `ruff format --check`, `ty check`. Tests pass on two real
fixtures fetched from the public GCS bucket, plus a scratch-DB import proof.

## What the source is

- Public GCS bucket `https://storage.googleapis.com/retail-prices_www_bauhaus_hr/`
  with an `index.html` directory listing (one `section.day` per day, ~20 days
  kept), linking per-store CSVs like `2026-12-07/951_Zagreb-Jankomir_2026-12-07.csv`
  plus an `Online_` webshop file. 8 physical stores + Online, measured.
- The bucket is ungated (plain curl, no browser headers needed; the bauhaus.hr
  site WAF does not apply to it). No 403 seen on any fetch.
- CSV: UTF-8 **with BOM**, **comma**-separated, CRLF, English headers, 13
  columns: Product name, Product ID, Brand, Unit of measure, Retail selling
  price, Currency, Base price, Base unit, Reference (anchor) price,
  Barcode (GTIN/EAN), Retail location (shop id), Retail location (shop name),
  Publication date. Prices use a decimal point.

## Field mapping (crawler/store/bauhaus.py)

| Field | Column | Notes |
|---|---|---|
| price | Retail selling price | required |
| unit_price | Base price | optional; some rows publish 0 |
| anchor_price | Reference (anchor) price | required |
| product | Product name | required |
| product_id | Product ID | required |
| brand | Brand | optional (14,636 blanks / 59,269) |
| unit | Unit of measure | required |
| barcode | Barcode (GTIN/EAN) | required column; fallback `bauhaus:<id>` when empty |
| available | — | **no column published** → None, not "unavailable" |
| special_price / special_sale_type | — | **no sale column** → None |
| anchor_price_date | — | no date stated → None (ANCHOR_PRICE_DATE unset) |
| category | — | "" (registry: electronics_home) |

The shop id/name columns build the Store (951… "store" type; "Online" →
webshop store). Rows without a Product name ("Set-…" bundle placeholders,
6 per file measured) are skipped via `keep_row`.

## What the file lacks (not invented)

- **Availability**: no column. NN 101/2026 wants it; the chain does not
  publish it, so `available=None` (absence ≠ unavailable).
- **Sale/promotion**: no column; `special_price`/`special_sale_type` stay None.
- **Anchor date**: not stated anywhere; left empty, not guessed.
- Base unit blank on 649 rows; anchor price blank on 81 rows (of 59,269).

## Fixtures and evidence

- `tests/fixtures/bauhaus/bauhaus_951_20261207_leading.csv` — header + 300
  rows of the real 2026-12-07 store file (7,831,715 bytes, 59,269 rows total).
- `tests/fixtures/bauhaus/bauhaus_online_20261207_leading.csv` — header + 300
  rows of the real 2026-12-07 Online file (7,472,171 bytes, 59,188 rows).
- `evidence/adapter-bauhaus/` — the real bucket index.html (2026-12-08), the
  CSV header line, and notes with the full-file measurements.
- Fetched 2026-12-08 with plain curl; both HTTP 200 on the first try (no
  retry needed; the bucket is ungated).

## Scratch-DB import proof (tests/crawler/store/test_bauhaus.py)

Private scratch DB + role via `tests/_db_provision.py` (the #193 pattern),
superuser grants + minimal `cjena.fold_runs` mirror (same prep as the
sibling-lane proofs), the real `service.db.import` importer, archive written
through `ChainWriter`/`create_archive`. NEVER the live cjena DB.

Counts asserted on the scratch DB (2 stores = 951 + webshop, 300 products
per file, identical product IDs so chain_products dedupes to 300):

- prices: 600
- stores: 2
- chain_products (bauhaus): 300
- cjena.fold_runs rows: 1

## Checks run

- `uv run --frozen ruff check` — All checks passed
- `uv run --frozen pytest -q -o addopts=` — 1153 passed, 6 skipped
- `uv run --frozen pytest -q -o addopts= tests/crawler/store/test_bauhaus.py` — 11 passed
- `uv run --frozen ruff format --check` — clean
- `uv run --frozen ty check` — All checks passed

## Blockers

None. Bucket reachable, format stable across the two files of the day.
