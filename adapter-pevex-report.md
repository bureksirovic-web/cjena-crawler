# Pevex price-list adapter — report (issue bureksirovic-web/cjena-hr#515)

Verdict: **DONE** (adapter implemented, tests green, scratch-DB import proven).

Date: 2026-12-07. Worktree: `/home/tomi/worktrees/cjena-crawler/adapter-pevex`,
branch `lane/adapter-pevex`.

## 1. Published URL verification (issue step 1)

- Index: `https://www.pevex.hr/objava-cjenika`
  - Attempt 1 (browser UA, curl): **HTTP 403** — Cloudflare "Just a moment..." challenge page (5,102 bytes).
  - Attempt 2 (same UA + `Accept-Language: hr,en;q=0.9`): **HTTP 200**, 607,106 bytes.
  - Attempt 3: **HTTP 403** again.
  - Control probes: default `python-httpx/0.28` UA → **403**; browser UA + Accept-Language → **200**.
  - Conclusion: the 403s are a transient Cloudflare rate-limit/challenge, not a ban. The index is reachable; a browser user agent plus `Accept-Language` is required, and the 403 must be retried (not treated as `BLOCKED_STATUS`).
- Sample file pattern confirmed from the index HTML. Published files live under
  `/Documents/cjenici/store-3/` — one national webshop list per day (~30 days kept),
  plus an undated `aktualni.csv`. Two filename formats observed:
  - since 2026-12-02: `73660371074_webshop_www-pevex-hr_store-3_ROBA_0001_20261207_1000.csv`
  - before: `webshop_www-pevex-hr_store-3_0001_20261130T073002.csv`
- Downloaded both real files with ≥3 s delays between requests:
  - `..._20261207_1000.csv`: **HTTP 200**, 6,774,007 bytes, 48,521 data rows.
  - `..._20261130T073002.csv`: **HTTP 200**, 6,042,974 bytes, 48,386 data rows.

## 2. File format (derived from the real files, not guessed)

- Encoding: UTF-8 **with BOM**; delimiter: **semicolon** (both formats).
- No NUL bytes, no tabs, no commas as delimiters.
- New format (2026-12-02+) columns:
  `naziv; sifra; marka; neto_kolicina; jedinica_mjere; maloprodajna_cijena; posebni_oblik_prodaje; cijena_po_jedinici_mjere; barkod; ean_barkod; sidrena_cijena; naziv_posebnog_oblika_prodaje; dostupnost; datum_sidrene_cijene`
- Old format: same minus `neto_kolicina` and `ean_barkod` (and reordered slightly).
- Measured facts (full files):
  - `maloprodajna_cijena`: never empty, never 0 (48,521/48,521 rows).
  - `posebni_oblik_prodaje`: 0/1 flag (7,924 sale rows in the new file; 8,932 in the old).
  - Every sale row carries `naziv_posebnog_oblika_prodaje` = "Sniženje proizvoda" (100%).
  - `dostupnost`: exactly `dostupno`/`nedostupno` (base TRUE_VALUES/FALSE_VALUES cover both).
  - `sidrena_cijena`: never empty; `datum_sidrene_cijene` never empty, ISO dates
    (2026-09-10 dominant; 2025-05-02, 2026-10-16, 2026-09-24 also present) → per-row
    anchor date wins over any header date (there is none).
  - `barkod` never empty; `ean_barkod` equals `barkod` in **all** 48,521 rows.
  - `marka` empty in 574 rows; `neto_kolicina` empty in 44,260 rows (optional).
  - No category column published → `category` mapped to "" (row-optional), like bipa/ina.
- One price column + 0/1 sale flag: on sale rows the published price **is** the sale
  price (regular price not published) → `fix_product_data` sets
  `special_price = price` when the flag is on (mueller pattern).

## 3. Implementation

- `crawler/store/pevex.py` — `PevexCrawler(BaseCrawler)`, `CHAIN = "pevex"`,
  `INDEX_URL = https://www.pevex.hr/objava-cjenika`, `STORE_ID = "webshop"`
  (single national list, dm-style single Store).
  - Browser UA + `Accept-Language` headers set on the httpx client.
  - `REQUEST_DELAY = 2.0` (issue rule: ≥2 s between retailer requests).
  - `BLOCKED_STATUS = frozenset()`, 403 added to `RETRY_STATUS`: the Cloudflare
    403 is transient; a sustained 403 exhausts MAX_RETRIES and fails the chain.
  - Both filename date formats parsed; latest-published file wins for a date;
    `aktualni.csv` (undated) and any "usluge" (services) list ignored.
  - Decoding: `utf-8-sig` first (BOM), then `utf-8`.
  - Anchor price, sale flag and availability mapped (#507/#509 depend on them);
    all three in `REQUIRED_COLUMNS` (a file missing one is a breaking change).
    `neto_kolicina`, `ean_barkod`, unit price, sale name and anchor date column
    are `OPTIONAL_COLUMNS`.
  - `crawler/crawl.py` NOT edited (registry lane owns it) — registration is a
    follow-up (see §7).

## 4. Fixtures and trimming

Both real files are >2 MB, so fixtures are **real leading excerpts**: header +
first 300 data rows, raw bytes preserved (BOM included).

- `tests/fixtures/pevex/pevex_20261207_leading.csv` — 38,812 bytes, 300 rows
  (new format; 27 sale rows, 42 unavailable, 4 empty brands).
- `tests/fixtures/pevex/pevex_20261130_leading.csv` — 34,266 bytes, 300 rows
  (old format; 27 sale rows, 38 unavailable, 4 empty brands).

Both excerpts contain sale rows, both availability values, and the two known
rows used for exact-value assertions (000911 regular, 001043 sale).

## 5. Tests (issue step 4)

`tests/crawler/store/test_pevex.py` — 12 tests, all passing against BOTH
fixtures: price, unit price, barcode, availability, sale flag + sale name,
anchor price + per-row anchor date, exact known-row values, quantity only in
new format, missing required column abandons the file, filename date parsing,
index selection (dated file wins, undated skipped, missing date raises).

Proving command:

```
uv run --frozen pytest -q -o addopts= tests/crawler/store/test_pevex.py
→ 12 passed in 0.37s
```

## 6. Scratch-DB import proof (issue step 5)

- Read `service/db/import.py` docstring and `crawler/store/archive-info.txt`:
  archive layout `<chain>/stores.csv|products.csv|prices.csv`, UTF-8 no BOM,
  comma-separated; `prices.csv` carries `available`, `special_sale_type`,
  `anchor_price_date` (added columns).
- Proof script (kept out of the repo; run once): instantiated `PevexCrawler`
  directly, parsed the 2026-12-07 fixture, wrote the archive layout with
  `crawler.store.output.ChainWriter`, then imported with
  `service.db.import.import_directory` against a scratch DB provisioned by
  `tests/_db_provision.provision_scratch(with_schema=True)` + the
  `ops/apply_schema.sh` workaround steps applied as the postgres superuser
  (search_path pin + trgm index) and DML grants to the private role.
  **Never the live cjena DB.**
- Result (`evidence/adapter-pevex/scratch-import.txt`):
  - `import_directory` failed chains: `[]`
  - chains: `pevex` id=1; stores 1; products 300; chain_products 300;
    prices 300; chain_prices 258; chain_stats 1.
  - Sample rows confirm anchor price/date, sale type "Sniženje proizvoda" and
    availability land in `prices` correctly.

Proving command: `uv run --frozen python /tmp/pevex_scratch_import.py`
(output saved to `evidence/adapter-pevex/scratch-import.txt`).

## 7. Acceptance criteria and proving commands

| # | Criterion | Command / evidence | Result |
|---|-----------|--------------------|--------|
| 1 | Published URL reachable, file pattern confirmed | curl probes above (§1) | 200s after UA fix; pattern confirmed |
| 2 | Adapter on BaseCrawler pattern, CHAIN="pevex", anchor/sale/availability mapped, delimiter/columns from real files | `crawler/store/pevex.py`; format analysis §2 | done |
| 3 | 2 real sample files in fixtures | `tests/fixtures/pevex/*` (§4) | done, trimmed excerpts noted |
| 4 | Parser tests vs BOTH fixtures, pytest passes | `uv run --frozen pytest -q -o addopts= tests/crawler/store/test_pevex.py` | 12 passed |
| 5 | Scratch-DB import proof, row counts verified | `evidence/adapter-pevex/scratch-import.txt` (§6) | 300/300/300 rows, 0 failed chains |
| 6 | Lint green | `uv run --frozen ruff check` | All checks passed |
| 7 | Ordering guard (#511/#60 merged) | `git log gh/main --oneline -1` | `00aae04 Add chains.category for NN 101/2026 retail coverage (#511) (#60)`; `gh pr list ... --search "511"` → no open PR |

## 8. Deviations

- Fixtures are leading excerpts (300 rows), not whole files — both real files
  exceed 2 MB (6.8 MB / 6.0 MB). Raw bytes preserved; noted per issue step 3.
- 403 handled as retryable instead of `BLOCKED_STATUS`: measured Cloudflare
  challenge behavior (§1). A sustained ban still fails via MAX_RETRIES.
- `ean_barkod` accepted as a barcode-column alternative (identical values
  measured); `barkod` remains the required column name, with `ean_barkod`
  accepted as its alternative so a future rename doesn't break the chain.
- No `category` column exists in Pevex files → mapped empty (row-optional),
  consistent with bipa/ina/mueller.

## 9. Follow-ups

- **Registration pending registry lane**: `crawler/crawl.py` must import and
  register `PevexCrawler` (owned by the registry lane; not touched here).
- `enrichment/stores.csv` has no `pevex` row; the single webshop store uses
  `store_id="webshop"` and needs no map entry (dm-style), but the registry
  lane may want an explicit row for the archive's `stores.csv`.
- Cloudflare may tighten further; if the index starts returning 403
  persistently, the crawler fails the chain loudly (by design) and a browser
  fetch path (like mueller's `get_links_from_browser`) would be the follow-up.
- `aktualni.csv` (undated current list) is ignored by `get_index`; if the
  chain ever stops dating files, index parsing needs a new rule.
