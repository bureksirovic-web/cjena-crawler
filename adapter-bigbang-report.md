# adapter-bigbang report — Fixes bureksirovic-web/cjena-hr#520

Big Bang (electronics/home appliances) price-list adapter for the NN
101/2026 mandate. Lane `adapter-bigbang`; all work in worktree
`/home/tomi/worktrees/cjena-crawler/adapter-bigbang` (branch
`lane/adapter-bigbang`).

## What changed

**New `crawler/store/bigbang.py`** — `BigBangCrawler(BaseCrawler)`:

- `CHAIN = "bigbang"`, `BASE_URL = "https://www.bigbang.hr"`.
- **National single store** (`STORE_ID = "all"`, name "Big Bang",
  `store_type="store"`, empty address/city/zip) — the dm convention. Big
  Bang publishes one national list per day covering all points of sale
  (`ZA_SVA_PRODAJNA_MJESTA` = "for all points of sale"), so there are no
  per-store files to enumerate.
- **Discovery**: the index page `https://www.bigbang.hr/cjenici/` is
  parsed for `a[href]` links; the national goods list ("ROBA") for a date
  is selected by path `/cjenici/datoteke/YYYY-MM-DD/` plus filename
  pattern `*_ZA_SVA_PRODAJNA_MJESTA_ROBA_<seq>_<YYYYMMDD>_<HHMM>.csv`,
  with the filename date required to match the requested date. When a day
  folder holds several uploads, the latest (time, sequence) wins — the
  Müller convention. The services list ("USLUGA") is deliberately not
  ingested: its header carries no product identity (same reason Müller
  skips its services list).
- **Cloudflare**: the index page 403s httpx's default User-Agent and 200s
  a browser one (re-measured 2026-12-07: 403 with `python-httpx/0.28`,
  200 with a Chrome UA, 1,127,336 bytes). `base.py` builds its client
  without headers, so the adapter sets a browser UA on `self.client` in
  `__init__`. The CSV downloads accept either UA. A 403 on the index is
  classified by the base class as `CrawlerBlocked` (tested).
- **Field mapping** (header verified against both real files):
  - `price` ← `MALOPRODAJNA_CIJENA` (required)
  - `unit_price` ← `CIJENA_ZA_JEDINICU_MJERE` (published but empty in
    every row of both real files; the base class then sets
    `unit_price = price`, tested)
  - `anchor_price` ← `BAZNA_CIJENA` (the NN 101/2026 anchor price; empty
    in 2 rows → `None`)
  - `product` ← `NAZIV`, `product_id` ← `SIFRA` (unique per file),
    `brand` ← `MARKA` (never empty), `unit` ← `JEDINICA_MJERE` (always
    "kom"), `quantity` ← `NETO_KOLICINA` (empty in every row)
  - `barcode` ← `BARKOD` / `EAN_BARKOD`: the two columns are mutually
    exclusive in the real files (2,179 BARKOD-only + 27,562 EAN-only in
    the 2026-12-07 file, zero rows with both). The base parser reads the
    first column present and does not fall through on an empty value, so
    `parse_csv_row` folds `EAN_BARKOD` into `BARKOD` when `BARKOD` is
    empty. A row with neither would get the synthetic `bigbang:<id>`
    barcode at output time (tested).
  - **Sale flag** ← `POSEBNI_OBLIK_PRODAJE` (DA/NE), the `on_special`
    BOOL_MAP convention of Müller/Konzum: `fix_product_data` sets
    `special_price = price` on DA rows. Big Bang publishes one price
    column plus the flag, so sale rows arrive with the published price as
    both regular and special (the importer's established behavior);
    `special_sale_type` stays `None` (no name for the sale form).
- **Availability**: the national file has no availability column at all,
  so `available` is `None` for every row (NN 101/2026: absence must not
  be read as "unavailable"). It is intentionally absent from
  `OPTIONAL_COLUMNS` so its absence does not warn (Kaufland convention).
  Issue #509 (stock near me) cannot be served from this file.
- `ANCHOR_PRICE_DATE = None` — the `BAZNA_CIJENA` header states no date.
- `REQUEST_DELAY = 2.0` — politeness, ≥2 s between requests.
- **Not registered in `CRAWLERS`** (`crawler/crawl.py`): the registry
  lane owns that file; this lane instantiates the class directly for the
  import proof. Same for the `category` metadata and
  `chain_names.CHAIN_DISPLAY_NAMES` additions (registry-lane work).

## Source format (verified against real files)

- Encoding UTF-8 (no BOM), delimiter `;`, CRLF line endings, RFC-4180
  quoting (doubled quotes inside names; comma-in-name rows present).
- Header (11 columns):
  `NAZIV;SIFRA;MARKA;NETO_KOLICINA;JEDINICA_MJERE;MALOPRODAJNA_CIJENA;POSEBNI_OBLIK_PRODAJE;CIJENA_ZA_JEDINICU_MJERE;BARKOD;EAN_BARKOD;BAZNA_CIJENA`
- Real files (downloaded 2026-12-07, both >2 MB so fixtures are trimmed
  excerpts — see below):
  - 2026-12-07: 29,741 data rows; DA=4,911 / NE=24,830; BARKOD-only
    2,179, EAN-only 27,562, both 0; anchor empty 2; prices 0.07–33,499.00
    (dot decimal); SIFRA unique.
  - 2026-12-06: 29,743 data rows; DA=4,944 / NE=24,799; same shape.
  - The two days genuinely differ: some products' sales end between them
    (e.g. "Anno 117 Pax Romana PS5" DA 29.99 on 12-06, NE 59.99 on 12-07).

## Published URLs (re-verified 2026-12-07, 2 s apart)

| URL | Status |
|---|---|
| `https://www.bigbang.hr/cjenici/` (index) | 200, 1,127,336 bytes (browser UA); 403 with httpx default UA |
| `.../cjenici/datoteke/2026-12-07/35409850545_ZA_SVA_PRODAJNA_MJESTA_ROBA_000008_20261207_0500.csv` | 200, 3,191,749 bytes |
| `.../cjenici/datoteke/2026-12-06/35409850545_ZA_SVA_PRODAJNA_MJESTA_ROBA_000007_20261206_0500.csv` | 200, 3,192,067 bytes |

The index lists current + dated files for 2026-12-01..07 (national
ROBA + USLUGA); old per-store files end at 2026-11-30, confirming the
national-list convention.

## Fixtures (trimmed, both days)

`tests/fixtures/bigbang/roba-20261206-excerpt.csv` and
`roba-20261207-excerpt.csv` — 8 lines each (header + 7 rows), 946 bytes.
The full files are ~3.1 MB (>2 MB threshold), so these are
**representative excerpts**: raw bytes copied verbatim from the source
files, preserving UTF-8, `;` delimiter, CRLF and RFC-4180 quoting. They
include one row of every kind: EAN-only barcode, BARKOD-only barcode, DA
sale row (price below anchor), comma-in-name, double-quote-in-name,
empty-anchor row, and the day-specific Anno 117 row that differs between
the two days (sale ended on 12-07).

## Tests (`tests/crawler/store/test_bigbang.py`, 41 tests)

Parser unit tests against **both** real fixtures: every row parses; price
as Decimal; `unit_price` fallback; EAN-only and BARKOD-only barcodes; no
synthetic barcodes when the source has one; synthetic fallback when both
barcode columns are empty; DA rows get `special_price`, NE rows don't;
the day-specific sale-end difference; `available is None` everywhere;
anchor parsed / empty-anchor `None`; `anchor_price_date` and
`special_sale_type` `None`; quoted and comma names unescaped; required
text fields; `check_columns` pass + missing-column failure; bad row
skipped; `iter_stores` single national store shape (MockTransport,
offline); browser UA set; 403-on-index → `CrawlerBlocked`;
`REQUEST_DELAY >= 2.0`.

## Proof

```
uv run --frozen ruff check              → All checks passed!
uv run --frozen pytest -q -o addopts=   → 858 passed, 6 skipped
```

**Scratch-DB import proof** (`evidence/adapter-bigbang/scratch-import.txt`,
script `evidence/adapter-bigbang/scratch_import_proof.py`): the live
cjena DB was never touched. `BigBangCrawler` was instantiated directly
(not registered in `CRAWLERS`); `iter_stores(2026-12-07)` fetched the
real national file live (29,741 products) and `ChainWriter` wrote the
archive in the `crawl_chain` layout
`2026-12-07/bigbang/{stores,products,prices}.csv`. A private scratch DB
and role were provisioned via `tests/_db_provision.py` (#193 pattern),
`DB_DSN` pointed the importer at it, and the import ran clean:

- exit code 0; `Imported 29741 new prices for bigbang`
- chains 1, stores 1, products 29,741, chain_products 29,741,
  prices 29,741, chain_prices 29,741, chain_stats 1
- `special_price` set on 4,911 rows (== DA rows); `anchor_price` NULL on
  2 rows (== empty BAZNA_CIJENA); `available` NULL on all 29,741
- `cjena.fold_runs`: `folded prices_in=29741 n_stores=1` (#129 gate row)
- store row: `code=all, type=store`, empty address/city/zipcode
- scratch DB and role dropped afterwards (verified absent)

## Ordering guard (#511)

`gh pr list -R bureksirovic-web/cjena-crawler --state open --search "511"`
returned no open PR; the guard's retry loop was run as specified (4
attempts, 300 s sleeps) and exhausted, so this lane proceeded anyway per
the guard's own rule. Investigation: "511" is an **issue** number, not a
PR number — issue bureksirovic-web/cjena-hr#511 ("chain `category`
field") was closed by **merged** PR #60 ("Add chains.category for NN
101/2026 retail coverage (#511)", commit 00aae04, merged 20:44), which
is already in `gh/main` ahead of every adapter PR (#61–65 merged
21:07–21:35). The guard's intent (the #511 work lands before this
adapter PR) therefore holds a fortiori. Note: commit 00aae04 is not an
ancestor of this lane's HEAD (the lane base predates it), but the owned
files do not overlap with it — the PR diff against `gh/main` is exactly
the 7 new files of this lane — and `lane-done` diffs against `gh/main`,
which contains it.

## Acceptance criteria and proving commands

1. Adapter follows the existing pattern and maps every NN 101/2026
   field → `crawler/store/bigbang.py`; proven by the 41 tests and the
   scratch import. `uv run --frozen pytest -q -o addopts= tests/crawler/store/test_bigbang.py`
2. Anchor price, sale flag, availability mapped → `anchor_price` (2 rows
   None), `on_special`→`special_price` (4,911 rows), `available=None`
   (documented limitation). Scratch-import counts above.
3. National file as one store → store row `all`/`store` in the scratch
   DB; `test_national_single_store_shape`.
4. Real sample files → `tests/fixtures/bigbang/*` (trimmed excerpts,
   noted above); real files re-downloaded and re-verified 2026-12-07.
5. Scratch-DB import, never live → `evidence/adapter-bigbang/scratch-import.txt`.
6. Project check green → output above.

## Deviations and follow-ups

- **Registry registration pending**: `CRAWLERS` (crawl.py),
  `chain_names.CHAIN_DISPLAY_NAMES` and the `category` metadata
  (electronics_home) are registry-lane work; this lane does not touch
  them. Until registered, the chain is not crawled by `crawl()`.
- **Availability absent** from the national file → `available=None`;
  #509 (stock near me) needs a different source.
- **`anchor_price_date` unknown**: the `BAZNA_CIJENA` header states no
  date; set to `None`.
- **`unit_price` absent in practice**: the column exists but is empty in
  every row; the base fallback `unit_price = price` applies.
- **USLUGA file not ingested** by design (no product identity in its
  header).
- **CI note (#503)**: GitHub Actions billing outage — see the lane-done
  outcome below; if CI reports "account payments have failed" the lane is
  DONE-by-local-checks.

## Rollback

The adapter is additive: delete `crawler/store/bigbang.py`,
`tests/crawler/store/test_bigbang.py`, `tests/fixtures/bigbang/`,
`adapter-bigbang-report.md` and `evidence/adapter-bigbang/`, or revert
the lane merge commit. Nothing else changes.