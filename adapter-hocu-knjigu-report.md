# Adapter-Hocu-knjigu report — cjena-hr#535 (NN 101/2026 retail coverage, books)

## Verdict

**READY.** `crawler/store/hocu_knjigu.py` parses the real published files.
All project checks green: `ruff check`, full `pytest -q -o addopts=`
(1267 passed, 7 skipped), `ruff format --check`, `ty check`. Tests pass on
two real fixtures fetched from the published index page, plus a scratch-DB
import proof.

## What the source is

- Published index page: **https://hocuknjigu.hr/cjenici** ("Preuzmite
  cjenike poslovnica i webshopa objavljene u posljednjih 30 dana"). It has
  one `<section aria-labelledby="day-YYYYMMDD">` per day (~22 days kept,
  measured 2026-12-08), each holding one block per store: an `<h3>` heading
  like `PRODAVAONICA: AVENIJAVHOLJEVCA62, ZAGREBSLOBOŠTINA (P07)` and a
  single "Preuzmi CSV" link. 12 stores per day, measured.
- The site is ungated: plain httpx with the default user agent gets HTTP 200
  on the index and on the CSVs (measured 2026-12-08; no browser UA, no
  challenge). Links are of two shapes — `/HocuKnjigu/media/Cjenici/cjenici/
  <date>/<file>.CSV` and `/getmedia/<uuid>/<file>.CSV`; both resolve.
- Per-store CSV: UTF-8 **without** BOM, **semicolon**-separated, CRLF, 11
  columns (measured on the full 2026-12-01 and 2026-12-07 files, ~80,000
  rows each):

  `Naziv proizvoda; Šifra artikla; Marka proizvoda; Jedinica mjere; Cijena
  za jedinicu mjere; Maloprodajna cijena; Posebni oblik prodaje; Naziv
  posebnog oblika prodaje; Dodatna / sidrena cijena; Barkod; Dostupnost`

## Field mapping (crawler/store/hocu_knjigu.py)

| Field | Column | Notes |
|---|---|---|
| price | Maloprodajna cijena | required column; never empty (measured) |
| unit_price | Cijena za jedinicu mjere | optional; empty on every measured row → falls back to price |
| anchor_price | Dodatna / sidrena cijena | optional column; blank on 9/79,763 (2026-12-01) and 5/79,984 (2026-12-07) rows |
| product | Naziv proizvoda | required |
| product_id | Šifra artikla | required |
| brand | Marka proizvoda | optional |
| unit | Jedinica mjere | "KOM" on every measured row |
| barcode | Barkod | required column; 4 rows lack it (gift vouchers etc.) → fallback `hocu_knjigu:<id>` |
| available | Dostupnost | dostupno/nedostupno on every row |
| on_special → special_price | Posebni oblik prodaje | DA/NE flag; no separate special price, so on DA rows special_price = price (same handling as Pevex/Emmezeta) |
| special_sale_type | Naziv posebnog oblika prodaje | sale name, e.g. "Akcija-Prosinac 2026." |
| anchor_price_date | — | header states no date → None, not guessed |
| category | — | "" (registry: books, already in service/chain_categories.py) |

The CSV carries no store column; the store is identified by the `<h3>`
heading of its block on the index page (code in parentheses, e.g. P07),
which also matches the code in the file name. `build_store` maps it to a
`store`-type Store with id = the code.

The first row of each file is a placeholder with a whitespace-only name
(Šifra 100000) and is skipped via `keep_row`.

## What the file lacks (not invented)

- **Anchor date**: stated nowhere; left empty, not guessed.
- **Unit price**: column exists but is empty on every measured row; kept as
  published (base class falls back to price).
- **Quantity**: no column.
- **Category**: no column.

## Fixtures and evidence

- `tests/fixtures/hocu_knjigu/hocu_knjigu_p04_20261201_leading.csv` —
  header + 300 rows of the real 2026-12-01 P04 Jankomir33 file (7,910,687
  bytes, 79,763 rows total).
- `tests/fixtures/hocu_knjigu/hocu_knjigu_p11_20261207_leading.csv` —
  header + 300 rows of the real 2026-12-07 P11 Putbrodarice6 Split file
  (7,924,826 bytes, 79,984 rows total).
- `evidence/adapter-hocu-knjigu/cjenici_index_20261208.html` — the real
  index page as fetched 2026-12-08; `get_index` is tested against it
  offline (12 entries for 2026-12-07).
- Fetched 2026-12-08 with plain curl; HTTP 200 on the first try.

## Scratch-DB import proof (tests/crawler/store/test_hocu_knjigu.py)

Private scratch DB + role via `tests/_db_provision.py` (the #193 pattern),
superuser grants + minimal `cjena.fold_runs` mirror (same prep as the
sibling-lane proofs), the real `service.db.import` importer, archive written
through `ChainWriter`/`create_archive`. NEVER the live cjena DB.

Counts asserted on the scratch DB (2 stores, 299 products per excerpt; the
two excerpts carry the identical national catalogue, so chain_products
dedupes to 299):

- prices: 598
- stores: 2
- chain_products (hocu_knjigu): 299
- cjena.fold_runs rows: 1

## Checks run

- `uv run --frozen ruff check` — All checks passed
- `uv run --frozen pytest -q -o addopts=` — 1267 passed, 7 skipped
- `uv run --frozen pytest -q -o addopts= tests/crawler/store/test_hocu_knjigu.py` — 14 passed
- `uv run --frozen ruff format --check` — clean
- `uv run --frozen ty check` — All checks passed

## Blockers

None. Index page reachable, format identical across the two stores/days
measured. Registration in `crawler/crawl.py` is pending (registry lane owns
it); `service/chain_categories.py` already maps `hocu_knjigu` → books.