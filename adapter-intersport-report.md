# adapter-intersport-report.md — Intersport price-list adapter (cjena-hr#543)

Lane: `lane/adapter-intersport` (orchestrator D, NN 101/2026 retail coverage #491).
Date: 2026-12-08. Verdict: **FOUND — adapter built and proven on real files.**

## Verdict

Intersport publishes the NN 101/2026 price list as ungated CSVs. The listing
page `https://www.intersport.hr/cjenici` is a Cloudflare Turnstile JS SPA
(7.5 KB shell, no file links), but both the files and the API behind them are
open:

- **File listing API:** `POST https://www.intersport.hr/api/intersport/shared/Api/fetchPriceLists`
  with an empty JSON body returns HTTP 200 and roughly the last **31 days**,
  each with **44 files** (43 stores `PRODAVAONICA_…` + 1 webshop
  `WEBTRGOVINA_…`), each entry carrying `fileName`, `url`, `label` (store
  name + address) and `isWebshop`. The API ignores date filters, so the
  adapter filters client-side. (GET → 400; POST `{}` → 200. Verified
  2026-12-08.)
- **Files:** `https://www.intersport.hr/media/pricelist/hr_hr/<YYYY-MM-DD>/<file>.csv`
  — plain curl HTTP 200, `content-type: text/csv; charset=UTF-8`, UTF-8 with
  BOM, semicolon-separated, ~4.3–4.5 MB each. No challenge on `/media/`.

## What the file carries (measured on the two full 2026-12-07 files)

10 columns, identical in the webshop and store files:

```
NAZIV PROIZVODA; ŠIFRA PROIZVODA; MARKA PROIZVODA; JEDINICA MJERE;
CIJENA ZA JEDINICU MJERE; MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE;
NAZIV POSEBNOG OBLIKA; SIDRENA CIJENA; BARKOD; DOSTUPNOST
```

Measured on webshop (44,844 rows) and store (46,028 rows):

- **Name / code / brand / barcode:** published on every row (0 empty).
  Barcodes are plain EAN digits (lengths 8, 12, 13), never scientific
  notation, never synthetic.
- **Unit:** `KOM` on every row of both files.
- **Price:** the single price column `MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE`
  holds the current selling price on every row. 10 webshop rows and 2 store
  rows leave it empty (no price published; those rows fail `parse_price` and
  are skipped per-row, the standard pattern).
- **Sale:** no boolean sale-flag column. A row is on sale exactly when
  `NAZIV POSEBNOG OBLIKA` (sale name, `Akcija` in every sale row measured) is
  non-empty — 21,445 webshop / 21,941 store rows. On **every** sale row the
  price is strictly lower than `SIDRENA CIJENA` (0 exceptions), so the
  adapter mirrors the published price into `special_price` (Pevex/Mueller
  pattern, issue #37). Non-sale rows: price equals the anchor on ~23.1k/23.9k
  rows; the remainder are price changes the chain does not flag as a sale.
- **Anchor:** `SIDRENA CIJENA` published on all but 10 (webshop) / 2 (store)
  rows. **No anchor-date column** → `anchor_price_date` stays None (never
  invented; `ANCHOR_PRICE_DATE` left unset).
- **Availability:** `DOSTUPNOST` ∈ {`dostupno`, `nedostupno`} on every row of
  both files (webshop: 44,844 dostupno; store: 17,330 dostupno / 28,698
  nedostupno). Mapped through `parse_bool` → `available` True/False.
- **Unit price:** `CIJENA ZA JEDINICU MJERE` is published but empty on
  44,827/44,844 (webshop) and 46,007/46,028 (store) rows; where published it
  can differ from the price (2 rows in the webshop excerpt: a pack price
  above the per-item price). Base-class fallback applies when empty.

## What the file lacks (never invented)

- **Category:** no column → `category` empty in the Product; the chain's
  category comes from `service/chain_categories` (`intersport` → `sport`,
  already present, file untouched).
- **Quantity:** no column → `quantity` empty.
- **Anchor date:** no column → `anchor_price_date` None.
- **Regular price:** no separate column; the price column doubles as it
  (documented in the module docstring).
- **Availability column optional:** `DOSTUPNOST` is in `OPTIONAL_COLUMNS`; a
  file without it parses with `available=None` (proved by
  `test_availability_absent_column_is_none`), per the #543 rule.

## Adapter (`crawler/store/intersport.py`)

- `CHAIN = "intersport"`, `BASE_URL` = the pricelist path, `API_URL` = the
  fetchPriceLists endpoint; browser UA + `Accept-Language: hr` (Cloudflare
  fronts the site); `REQUEST_DELAY = 1.0` (44 files/day).
- `PRICE_MAP` / `FIELD_MAP` / `BOOL_MAP` / `REQUIRED_COLUMNS` /
  `OPTIONAL_COLUMNS` follow the base-class pattern exactly (case-insensitive
  lookup handles the diacritics in `ŠIFRA PROIZVODA`).
- `get_index` POSTs the API and filters entries client-side by date;
  `build_store` takes name/street/zipcode/city from the published `label`
  (webshop files get `store_type="webshop"`, store id from the filename's
  numeric token); `iter_stores` yields one store at a time; `CrawlerBlocked`
  ends the chain per the base pattern.
- Not registered in `crawler/crawl.py` (do-not-touch): registration is the
  orchestrator's step, same as pevex/sportvision/bigbang.

## Fixtures and tests

- `tests/fixtures/intersport/intersport_web_20261207_leading.csv` and
  `…store_20261207_leading.csv`: real leading excerpts (header + 300 rows) of
  the two real 2026-12-07 files downloaded with curl (HTTP 200; 4,349,654 and
  4,525,088 bytes full). BOM and semicolons preserved byte-exact.
- `tests/crawler/store/test_intersport.py` — **14 tests, all pass**:
  - parse of both fixtures (300 rows each): name, code, brand, unit=KOM,
    price>0, barcode digits, anchor>0, no invented category/quantity/anchor-date;
  - unit_price: fallback to price where the column is empty, published value
    where present;
  - sale rows: `special_sale_type == "Akcija"`, `special_price == price`,
    `price < anchor_price` (both fixtures); non-sale rows have no
    special_price;
  - availability: both True and False in the store fixture, never None;
    dropped `DOSTUPNOST` column → `available=None` for all rows;
  - dropped required column (`BARKOD`) → file abandoned with ValueError;
  - `get_index` client-side date filtering (live API; skips visibly on
    network failure);
  - `build_store` for webshop and physical-store labels.
- **Scratch-DB import proof** (`test_scratch_db_import_proof`, #193 pattern,
  `tests/_db_provision.provision_scratch(with_schema=True)` — never the live
  cjena DB): inserted chain `intersport` with `category='sport'` from
  `service.chain_categories`, 50 parsed products via `add_ean` +
  `add_many_chain_products`; verified 50 `chain_products` rows and 50
  distinct `products.ean` in the scratch DB.

## Checks (all green, 2026-12-08)

- `uv run --frozen ruff check` — All checks passed (repo-wide).
- `uv run --frozen pytest -q -o addopts= tests/crawler/store/test_intersport.py`
  — 14 passed.
- `uv run --frozen ruff format --check` — 184 files already formatted.
- `uv run --frozen ty check crawler/store/intersport.py tests/crawler/store/test_intersport.py`
  — All checks passed (ty 0.0.83).

## Blockers

None. Both sample files fetched on the first attempt (HTTP 200); the API
listing works with an empty POST body. No Turnstile interaction needed.

## Owned files (committed)

- `crawler/store/intersport.py` (new)
- `tests/crawler/store/test_intersport.py` (new)
- `tests/fixtures/intersport/intersport_web_20261207_leading.csv` (new)
- `tests/fixtures/intersport/intersport_store_20261207_leading.csv` (new)
- `adapter-intersport-report.md` (this file)

Do-not-touch files verified untouched: `crawler/crawl.py`,
`service/chain_names.py`, `service/chain_categories.py`.