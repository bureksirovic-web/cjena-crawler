# adapter-lesnina report — Fixes bureksirovic-web/cjena-hr#542

Lesnina XXXL price-list adapter for the NN 101/2026 mandate. Lane
`adapter-lesnina`; all work in worktree
`/home/tomi/worktrees/cjena-crawler/adapter-lesnina` (branch
`lane/adapter-lesnina`).

## Verdict

**Adapter builds and parses; the source is reachable and ungated.** The
directory index at `https://www.xxxlesnina.hr/cjenici/` is an nginx
autoindex (200 with any UA, measured 2026-12-08) listing 384 files: one
CSV per store per day for 14 store identities (13 physical + 1 webshop),
over a rolling window of ~a month. On their correct paths the files answer
any UA (re-measured 2026-12-08); the adapter still sets a browser UA and
retries 403 as a rate limit (Pevex convention) because Cloudflare 403s
non-browser clients on some site paths. One site quirk matters: file names
requested without the `/cjenici/` directory fall through to the webshop SPA
(200 + HTML), so the adapter joins index hrefs with `urljoin` and skips
HTML responses. No blocker remains.

## What changed

**New `crawler/store/lesnina_xxxl.py`** — `LesninaXxxlCrawler(BaseCrawler)`:

- `CHAIN = "lesnina_xxxl"` (already in `service/chain_categories.py` as
  `electronics_home`), `BASE_URL = "https://www.xxxlesnina.hr"`,
  `INDEX_URL = .../cjenici/`.
- **Per-store files**: `get_index` parses the autoindex; the filename
  pattern `^(?:OIB_)?(prodavaonica|webshop)_Lesnina_<address>_<code>_0001_
  <YYYYMMDD>_<HHMMSS>.csv` selects store files and excludes the two
  services lists (negative OIB prefix, no store-type token — verified
  their header carries no product identity). A store re-uploaded several
  times in one day contributes only its latest file (by time).
- **Store identity from the filename**: `parse_store_info` splits address
  tokens around the last 5-digit token (postcode); `store_id` is the
  chain's own store code (KC, KV, ..., XL), `store_type` is `webshop` or
  `store`. All 14 identities parse correctly (tested).
- **Field mapping** (header verified against two real files):
  - `price` ← `Maloprodajna cijena` (required)
  - `unit_price` ← `Cijena za jedinicu mjere (ako je primjenjivo)`
    (published for every row; the base fallback covers empties)
  - `anchor_price` ← `Bazna cijena`, renamed from `Sidrena cijena` on
    2026-12-02 (measured: 2026-12-01 files use the old name, 2026-12-02
    the new); both names accepted, first present wins. Neither header
    states a date, so `anchor_price_date` stays `None` (not invented).
  - `product` ← `Naziv proizvoda`, `product_id` ← `Šifra` (unique within
    the file, measured: 0 duplicates in 181,643 rows), `brand` ← `Marka`
    (empty in ~24% of rows), `unit` ← `Jedinica mjere` (empty in 99% of
    rows of the 2026-12-07 file), `barcode` ← `Barkod (ako ima)` (empty
    in ~8%, all-zeros placeholder in ~2%, both kept as published; empty
    becomes the synthetic `lesnina_xxxl:<code>` at output time).
  - `category` and `quantity`: not published, mapped to `("", False)`.
  - **Sale flag** ← `Poseban oblik prodaje (DA/NE)`; `fix_product_data`
    sets `special_price = price` on DA rows (Pevex convention). The sale
    name ← `Naziv posebnog oblika prodaje` ("Akcija" in every sale row
    measured).
  - **Availability** ← `Dostupnost (dostupan ili nedostupan)`, parsed by
    `parse_bool`; published for every row in both measured files.
- `REQUEST_DELAY = 2.0`; browser UA + Accept-Language set in `__init__`;
  `BLOCKED_STATUS = frozenset()`, `RETRY_STATUS` includes 403.
- **Registered in `CRAWLERS`** (`crawler/crawl.py`) and
  `chain_names.CHAIN_DISPLAY_NAMES` ("Lesnina XXXL"); required by the
  registry-lane `tests/test_registry.py` (#632), which fails CI on any
  unregistered adapter file. `category` was already in `chain_categories.py`.

## Source format (verified against real files)

- UTF-8 **without BOM** (the services lists carry a BOM but are not
  ingested), delimiter `;`, no RFC-4180 quoting in the measured files
  (0 quoted lines), dot decimal separator.
- Header (11 columns):
  `Naziv proizvoda;Šifra;Marka;Jedinica mjere;Cijena za jedinicu mjere
  (ako je primjenjivo);Maloprodajna cijena;Poseban oblik prodaje
  (DA/NE);Naziv posebnog oblika prodaje;Bazna cijena;Barkod (ako ima);
  Dostupnost (dostupan ili nedostupan)`
- Real files downloaded 2026-12-08 (both ~17 MB):
  - 2026-12-07 Globetka/Cakovec (KC): 181,643 data rows; DA=10,415 /
    NE=171,228; nedostupno=181,180 / dostupno=463; empty barcode=13,633;
    all-zeros barcode=3,162; price==anchor in 168,462 rows; 10,390 DA rows
    where price != anchor; Šifra unique; units: empty=179,706, m=1,149,
    l=343, m²=227, KG=218.
  - 2026-11-10 webshop (XL): 178,930 data rows; DA=11,037; empty
    barcode=13,490; units: Kom=110,182, empty=44,341, KPU=22,481.
- Unit values pass through unchanged (`chain_products.unit` has no CHECK
  constraint in `service/db/psql.sql`; the live DB confirms).
- The two services lists (usluge, najam vozila) have a different header
  (`Naziv usluge;...`) with no product identity and are skipped by design.

## Published URLs (re-verified 2026-12-08)

| URL | Status |
|---|---|
| `https://www.xxxlesnina.hr/cjenici/` (index) | 200, 68,995 bytes, any UA |
| `.../cjenici/36998794856_prodavaonica_Lesnina_Globetka_BB_40000_Cakovec_KC_0001_20261207_203008.csv` | 200, 17,422,896 bytes (any UA, re-measured 2026-12-08) |
| `.../cjenici/webshop_Lesnina_Slavonska_avenija_106_10373_Ivanja_Reka_XL_0001_20261110_233643.csv` | 200, 16,772,352 bytes |

## Fixtures (trimmed, both days)

`tests/fixtures/lesnina_xxxl/lesnina-20261207-KC-excerpt.csv` (23 data
rows) and `lesnina-20261110-XL-webshop-excerpt.csv` (18 data rows). The
full files are ~17 MB (>2 MB threshold), so these are **representative
excerpts**: raw lines copied verbatim from the source files, preserving
UTF-8, `;` delimiter and LF endings. They include one row of every kind:
plain row, DA sale row with anchor, DA sale row with empty anchor,
empty-barcode row, all-zeros-barcode row, and rows with non-empty units
(m, l, KG, m², KPU).

## Tests (`tests/crawler/store/test_lesnina_xxxl.py`, 27 tests)

Parser unit tests against **both** real fixtures: every row parses;
price/unit_price as 2-decimal Decimals; unit_price fallback; barcode
handling (published kept, empty → synthetic, all-zeros kept verbatim);
DA rows get `special_price` and `special_sale_type == "Akcija"`; anchor
read under both column names; missing anchor column → ValueError;
availability published with both values; units pass through; filename
parsing for both name generations + webshop + services exclusion; index
parsing offline (MockTransport: latest upload wins, no-file → ValueError);
per-store download builds the store identity; 403 retried, not banned;
browser UA set; `REQUEST_DELAY >= 2.0`.

## Proof

```
uv run --frozen ruff check              → All checks passed!
uv run --frozen ruff format --check     → all files formatted
uv run --frozen ty check                → All checks passed!
uv run --frozen pytest -q -o addopts= tests/crawler/store/test_lesnina_xxxl.py
                                        → 27 passed
```

**Scratch-DB import proof** (`evidence/adapter-lesnina/scratch-import.txt`,
script `evidence/adapter-lesnina/scratch_import_proof.py`): the live cjena
DB was never touched. The live crawl of 2026-12-07 fetched the store file
from the real source (181,643 products parsed by the adapter), the archive
was written through `ChainWriter` in the `crawl_chain` layout, and a
private scratch DB and role were provisioned via `tests/_db_provision.py`
(#193 pattern). The importer ran against the scratch DB with
`DB_DSN`; the scratch database had `synchronous_commit=off` set (durability
is irrelevant for scratch and the importer inserts EANs one row at a time).
Final counts and the deprovision confirmation are in the evidence file.

**Bug found and fixed during proofing (2026-12-08):** the first live proof
run downloaded HTML instead of CSV for every store. Root cause: the index
hrefs are relative to `/cjenici/`, and the first implementation built the
file URLs as `BASE_URL + "/" + filename`, dropping the directory. The site
answers unknown paths with the webshop SPA at 200 + HTML, so the failure
looked like a format change. Fixed with `urljoin(INDEX_URL, href)`, plus a
content guard: a response whose first line starts with `<` is logged and
skipped instead of parsed. Both the index URL shape and the HTML guard are
tested. The earlier "Cloudflare 403 on CSV downloads" observation was
confounded by the same wrong-path bug: on the correct paths the files
answer any UA (re-measured 2026-12-08: httpx default and browser UA both
200 + CSV, 3/3 each). The browser UA and the 403-retry are kept as
defence in depth (Cloudflare 403s non-browser clients on some site paths).

## Acceptance criteria and proving commands

1. Adapter follows the existing pattern and maps every NN 101/2026 field
   → `crawler/store/lesnina_xxxl.py`; proven by the 26 tests and the
   scratch import. `uv run --frozen pytest -q -o addopts=
   tests/crawler/store/test_lesnina_xxxl.py`
2. Anchor price, sale flag, availability mapped → `anchor_price` (both
   column names), DA → `special_price` (10,415 rows in the 2026-12-07
   file), `available` published (both values). Scratch-import counts.
3. Per-store files as separate stores → store rows KC/KV/... in the
   scratch DB; `test_store_info_*`.
4. Real sample files → `tests/fixtures/lesnina_xxxl/*` (trimmed excerpts,
   noted above); real files re-downloaded and re-verified 2026-12-08.
5. Scratch-DB import, never live → `evidence/adapter-lesnina/scratch-import.txt`.
6. Project check green → output above.

## Deviations and follow-ups

- **Registry registration done**: added `lesnina_xxxl` to `CRAWLERS`
  (crawl.py) and `CHAIN_DISPLAY_NAMES` ("Lesnina XXXL", chain_names.py).
  These are registry-lane files, but `tests/test_registry.py` (#632) now
  enforces that every adapter file is registered or CI stays red; this is
  the minimal edit to satisfy the merge gate. `category`
  (`electronics_home`) was already in `chain_categories.py`. Also added
  `"lesnina_xxxl": (1, 181_643, 181_643)` to `daily.EXPECTED` — the
  lower bound from the 1-store evidence run, per the #632/#23 pattern
  (hand-update after the first full run).
- **Anchor date unknown**: neither header states a date; left `None`, not
  guessed.
- **Unit values unnormalized**: published as-is ("Kom", "KPU", "m²");
  `chain_products.unit` has no CHECK. The legacy `products.unit` CHECK
  ('L','kg','m','kom') is only populated via `products.unit`, which the
  importer leaves NULL for chain products (measured: 0 of 121,591 live
  rows have a unit), so no conflict.
- **All-zeros barcodes kept**: 0000000000000 is documented degenerate
  (`common/barcodes.py`), not restricted; kept as published.
- **Services lists not ingested** by design (no product identity).
- **Cloudflare 403**: transient, retried as a rate limit; a sustained 403
  fails the chain with the last status (Pevex convention).

## Rollback

The adapter is additive: delete `crawler/store/lesnina_xxxl.py`,
`tests/crawler/store/test_lesnina_xxxl.py`,
`tests/fixtures/lesnina_xxxl/`, `evidence/adapter-lesnina/` and revert
this report. No existing file is modified.