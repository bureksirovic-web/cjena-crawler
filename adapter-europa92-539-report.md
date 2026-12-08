# Europa 92 price-list adapter — report (issue #539)

Lane: `adapter-europa92-539`, worktree `/home/tomi/worktrees/cjena-crawler/adapter-europa92-539`,
branch `lane/adapter-europa92-539`. Date of work: 2026-12-08.

## Verdict

Adapter implemented, tests green locally (1270 passed, 7 skipped, full
suite), scratch-DB import proof PASS, evidence saved. PR #111 opened;
merge gate enforced — not merged by this lane.

CI verdict on PR #111 (run 47961173362): ruff, format, ty, gitleaks,
pip-audit all green; pytest red on ONE test only —
`tests/test_registry.py::test_no_adapter_file_is_unregistered`:
"adapter files missing from CRAWLERS: ['europa92']". That guard was
added by registry PR #98 (cjena-hr#632) and requires every adapter file
to be registered in `crawler/crawl.py` CRAWLERS (+ `crawler/cli/daily.py`
EXPECTED), which are registry-lane files outside this lane's owned glob.
Filed as bureksirovic-web/cjena-hr#663 (registry follow-up, same
division as #632; Lesnina #104 is the precedent of an adapter lane
registering itself after the guard landed). Not fixable from this lane.

## STEP 0 re-verification (done first)

`https://objavacjenika.biz/Europa92` returned HTTP 200 on 3/3 attempts
(curl, 2026-12-08). Adapter path confirmed. The directory page is static
HTML listing the last 13 days of price lists; per-store downloads are
`/Europa92/cjenik.csv?prod=<id>&datum=<YYYY-MM-DD>&tip=roba|usluga`.
Only published files were read; no product pages scraped.

## Acceptance criteria (#539) and how each is met

1. **NEW `crawler/store/europa92.py` on the BaseCrawler pattern,
   CHAIN="europa92".** Done. `Europa92Crawler(BaseCrawler)` with
   PRICE_MAP (Cijena→price, CijenaJediniceMjere→unit_price,
   BaznaCijena→anchor_price), FIELD_MAP (Naziv, Sifra, Marka, JM,
   Barkod/EANBarkod), BOOL_MAP (Prilika→on_special), REQUIRED_COLUMNS
   including BaznaCijena, ANCHOR_PRICE_DATE=None (no date stated by the
   chain). Store identity: the `prod` parameter is the store id, stable
   across all 13 listed days; name from the page's naziv; city/street
   parsed from the published file name (Bauhaus `build_store` pattern —
   europa92 has no enrichment rows). Webshop store (prod=49) gets
   store_type="webshop". Coordinates published nowhere → None (#93).
   The usluga (services) twin is skipped: 4 columns, no Sifra; emmezeta
   and intersport skip non-roba files the same way. REQUEST_DELAY=1.0.
2. **Tests on 2 real sample files under `tests/fixtures/`, pytest
   green.** `tests/fixtures/europa92/prod_7_roba_20261207.csv` (1.27 MB,
   12,422 rows) and `prod_22_roba_20261207.csv` (2.34 MB, 22,636 rows)
   are the COMPLETE verbatim published files of two stores of
   2026-12-07 (UTF-8 BOM, ";", CRLF), plus the complete 8-row usluga
   fixture documenting why tip=roba is filtered. `tests/
   crawler/store/test_europa92.py` covers parsing, keep_row drops,
   malformed rows, the anchor mapping (#507/#509), the sale-flag
   convention, address parsing, index parsing against the saved
   evidence page, and the scratch import.
3. **Scratch-DB import proof via `tests/_db_provision.py`, never the
   live cjena DB; row counts recorded.** Done twice: inline in the test
   file (test_bauhaus pattern) and as
   `evidence/adapter-europa92-539/scratch-import.py` (intersport
   pattern), with its output saved to
   `evidence/adapter-europa92-539/scratch-import-output.txt`. Measured
   2026-12-08, CJENA_REQUIRE_DB=1, local postgres:
   `failed: []`, `n_prices => 32433`, `n_stores => 2`,
   `n_products => 23262`, `n_fresh => 1`, `n_anchor => 32433`,
   `n_city => 2`.
4. **Map anchor price, sale flag, availability when present (#507/#509).**
   - Anchor: `BaznaCijena` → `anchor_price` on every row but one
     measured (NN 101/2026). On sale rows it is the pre-sale regular
     price (above Cijena on ~11% of rows); otherwise equal to price.
     No column states its date → ANCHOR_PRICE_DATE=None.
   - Sale flag: `Prilika` → `on_special` → mirrored into
     `special_price` by fix_product_data (emmezeta convention) so the
     fake-sale check (#507) reads it. Empty on all measured rows.
   - Availability: no column published → `available` stays None, never
     read as "unavailable" (NN 101/2026, #509).
5. **No edit of `crawler/crawl.py`, `service/chain_names.py`,
   `service/chain_categories.py`.** None touched (git status clean
   outside owned paths). `chain_categories.py` already carries
   `"europa92": "fashion"` from the registry lane; CRAWLERS has no
   europa92 yet, which is expected and `tests/test_chain_categories.py`
   still passes.
6. **PR "Fixes bureksirovic-web/cjena-hr#539", CI green, then merge.**
   PR #111 opened with that exact closing line; CI watched via
   `gh run watch`; verdict reported to the orchestrator (red on the
   registry guard only, filed as cjena-hr#663). Not merged by this lane.

## Measurements on the real files (2026-12-08)

Directory page: 1000 links, 13 dates 2026-11-25..2026-12-07, 40 roba
stores per complete day; 2026-11-25 truncated (20 of 40) — the page
notes "Prikazano prvih 1000 cjenika; ima ih još". File-name format
`OIB_Prodavaonica_<address>_<code>_<tip>_<batch>_<YYYYMMDD>_<HHMM>.csv`;
the batch token varies per day (328..340), the code token is stable
(POSLn for stores, bare digits for webshop and a few others).

prod=7 (Importanne, Zagreb): 12,422 data rows → 12,417 kept, 11,807
unique codes; dropped: 5 zero-price-no-unit artifact rows (display
mannequin, loyalty card, 3 gift bags). No empty Naziv/Sifra/BaznaCijena.

prod=22 (Split Joker, Split): 22,636 data rows → 22,626 kept, 20,626
unique codes; dropped: 7 zero-price artifact rows + 1 empty-Sifra row
(ADWS22J546print, required-field drop) + 2 empty-Naziv rows (no price,
keep_row drop). 1 row (9 fields, missing EANBarkod+BaznaCijena) parses
with no anchor; it shares its barcode with another row that has one, so
every inserted price carries an anchor.

Prices.csv declares 35,043 rows (12,417 + 22,626). The chain publishes
duplicate product codes within each file — 610 extra rows in prod=7,
2,000 in prod=22 — with identical price and anchor (one group differs
only in anchor), different barcodes. The importer keys prices by the
global product, so UNIQUE(chain_product_id, store_id, price_date)
collapses them: 11,807 + 20,626 = 32,433 prices in the DB. This is
pre-existing importer behavior, not an adapter defect; the per-store
counts (11,807 / 20,626) equal the unique-code counts exactly.

Barkod == EANBarkod on every measured row (both fixtures, prod=49, and
the 31k-row spot check); max barcode length 13 (< MAX_BARCODE_LENGTH 50).
No prices in (0, 0.05). All Cijena values parse as decimals.

## Owned files

- `crawler/store/europa92.py` (new)
- `tests/crawler/store/test_europa92.py` (new)
- `tests/fixtures/europa92/` (3 new fixture files)
- `evidence/adapter-europa92-539/` (saved directory page, scratch-import
  script + output)
- `adapter-europa92-539-report.md` (this file)

## Not done / follow-ups

- Not merged (merge gate: orchestrator merges after the CI verdict).
- CI red on `test_registry.py::test_no_adapter_file_is_unregistered`
  only: europa92 must be registered in `crawler/crawl.py` CRAWLERS +
  `crawler/cli/daily.py` EXPECTED (registry-lane files). Filed as
  bureksirovic-web/cjena-hr#663; the adapter lane is barred from those
  edits by its owned glob (criterion 5).
- europa92 absent from `service/chain_names.py` — registry-lane scope
  (display name), left untouched per criterion 5.