# Report — issue #441: Ljekarna Krapinsko-zagorske županije adapter (lane/krapina-441)

**Issue:** bureksirovic-web/necesrazbojnice-crawler#441 — new pharmacy store
adapter for ljekarna-kzz.hr (chain "Ljekarna Krapinsko-zagorske županije";
census: 6 pharmacies, towns Desinić, Hum na Sutli, Krapina, Sveti Križ
Začretje, Zabok).

**Branch:** `lane/krapina-441` (created from main @ `92a6950f`; rebased onto
gh/main @ `ec55c732` — Ljekarne Jagatić #434 merged mid-lane — so the branch
merges cleanly; no conflicts).

## What was built

`crawler/store/krapina.py` — `KrapinaCrawler(BaseCrawler)`, `CHAIN = "krapina"`,
`BASE_URL = "https://ljekarna-kzz.hr"`, `INDEX_URL = "https://ljekarna-kzz.hr/cijene/"`,
`REQUEST_DELAY = 2.0` (ticket asks >= 1.0 s), `USE_CHAIN_ID_FOR_INVALID_GTIN = True`.

Methods: `get_index(date)`, `get_index_page(html, date)`, `iter_stores(date)`,
`keep_row`, `parse_csv_row` (barcode preference), `fix_product_data`, plus
`_is_chain_url`, `_ensure_robots`, `_robots_allow`, `fetch_text` override
(robots gate), following the established pattern of `crawler/store/zadar.py`
(the canonical semicolon-CSV example), `crawler/store/lepes.py` and
`crawler/store/talan.py`; helpers from `crawler/store/base.py`.

### Price-list parsing

The published CSV header (the NN schema family; note the spelling
`poseban_oblik_prodaje`, as Ljekarne LEPEŠ):

```
naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;
poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;bazna_cijena
```

`maloprodajna_cijena` → price; `cijena_za_jedinicu_mjere` → unit_price (empty
on most rows; the base falls it back to the retail price — on the sample the
two ABENA items publish 5.10 € / 0.25 litre = 20.40, exactly as captured);
`bazna_cijena` → anchor_price (NN 132/2026 anchor; EMPTY on 18 of the 34
priced sample rows — never filled with an invented value; on the rows that
publish it it equals the retail price except ABOUND VREĆICE A 30: 70.16 vs
73.85). No reference date is published → `ANCHOR_PRICE_DATE = None`. No
availability column → `available` stays None (#509 has nothing to read).
`poseban_oblik_prodaje` (NN 101/2026 sale flag) is empty on every sample row;
the sale semantics (price stored as both regular and special on sale rows,
Čakovec #973/#37/#507) are armed but dormant.

Barcode preference (#441): `ean_barkod` when it carries a valid GTIN, else
`barkod` when it carries one, else empty — the base synthesizes
`krapina:<sifra>` through `USE_CHAIN_ID_FOR_INVALID_GTIN` (#416). On every
sample row the two barcode columns carry the SAME value (6 rows publish a
valid EAN-13 in both; 28 rows leave both empty), so the preference is
dormant but correct for either shape.

Rows with a price of 0 or below are skipped in `keep_row` (not for sale); a
missing or malformed price is rejected there too (the Talan pattern), so no
product is ever emitted without a valid price. The truncated last row of the
census capture ("ACIDOSALUS OT. ", cut mid-row by the 2 KB range fetch) is
rejected the same way. A file missing a required column (the price header
among them) is abandoned (ValueError from `check_columns`).

### Index discovery (never the hardcoded dated sample)

Files are discovered through the Cjenik index page. `PRICE_FILE_PATTERN`
requires the chain's name shape `<OIB>_<STORE>_<NN>_ROBA_<seq>_<YYYYMMDD>_<HHMM>.CSV`
(case-insensitive extension); services files (USLUGE) do not match. Per store
(the store token, e.g. `DESINIC_TABORGRADSKA-8`) the newest file published on
or before the wanted date wins; future-dated files are skipped. A link whose
8 date digits are not a real calendar date (month 13) is skipped with a
warning (the Lepes Luna finding, PR #467) so one bad link does not mark the
chain incomplete while valid files remain. The date and time come from the
file name and are recorded per price (#581), never guessed.

### Link validation (fail closed)

Only HTTPS on EXACTLY `ljekarna-kzz.hr` (no subdomain — none verified in real
data), no userinfo, no non-default port, and no path traversal (a `..`
segment in the raw href, percent-decoding included) is fetched; everything
else is skipped (the Čakovec/Talan rule, PR #213/#466 findings).

### robots.txt + politeness

`fetch_text` checks the host's robots.txt once before the first request
(RFC 9309): a disallowed URL raises `CrawlerBlocked`; a 404 robots.txt means
"no rules" (allow all, logged); 403, 429, 5xx and network errors fail closed
(disallow all for the run). `REQUEST_DELAY = 2.0` s between requests to the
host. The live robots.txt (fetched once during the measurement run below) is
a YOAST block with an empty Disallow — allow all.

### Fail-closed conventions

An index with no recognized goods lists, a branch file that fails to download,
or a branch file that fails to parse marks the chain incomplete: the blocked
flag plus `CrawlerBlocked`, the Čakovec/Skupnjak pattern. Stores yielded
before a failure are kept by `crawl_chain`.

## Acceptance criteria status (issue #441)

1. **New adapter per crawler/store/base.py following the established
   pharmacy pattern** — DONE. `crawler/store/krapina.py`, red→green tests.
2. **Fixture test from the sample** — DONE. `tests/test_krapina.py` parses
   the REAL census capture (`evidence/krapina/sample.csv`, the census 2 KB
   range fetch of the Desinić file, kept byte-for-byte; the verbatim census
   capture beside it as `evidence/krapina/raw-capture.txt`). Fixture rows are
   never invented: every price, EAN, barcode, quantity and date asserted in
   the tests is an immutable copy of a captured sample row. Empty trailing
   fields and empty `bazna_cijena` are handled honestly (None, never filled).
   Synthetic guard rows (clearly marked in the test file) exist only to pin
   the guards; they are schema-level scaffolding, not published data.
3. **Stores geocoded** — DEFERRED to tracker issue #464 (per the issue
   instructions). The census carries no coordinates for this chain; lat/lon
   stay None and no coordinate is ever invented (issue #93). Address
   mapping belongs to enrichment/stores.csv via `get_mapped_store`, which is
   where #464 will add the rows.
4. **Staging load shows the branches with prices** — DEFERRED to #464 (same
   reason; the live measurement run below proves the full chain downloads and
   parses, but the staging load itself is #464's acceptance).
5. **Polite (>= 1 s/request, robots.txt respected)** — DONE.
   `REQUEST_DELAY = 2.0`; robots.txt gate fail-closed (403/429/5xx/network →
   `CrawlerBlocked` via the base-class contract; 404 = no rules).
6. **EXPECTED floor in crawler/cli/daily.py** — DONE, and MEASURED: the rig
   resolves the host (DNS works for ljekarna-kzz.hr, unlike the talan case),
   so the full-chain counts are real, not a lower bound:
   `"krapina": (6, 14_859, 42_190)` (see below).

## Full-chain measurement (live, 2026-12-12)

The rig has DNS for ljekarna-kzz.hr, so the network path was exercised once,
politely (one request per file at 2 s spacing):

```
Command: crawl_chain('krapina', datetime.date(2026, 12, 12), /tmp/krapina-441-scratch)
CrawlResult(elapsed_time=15.179331064224243, n_stores=6, n_products=14859, n_prices=42190)
```

All 6 branch ROBA files for the newest published date (2026-12-11) downloaded
and parsed, exit 0, 0 failed downloads, 0 blocked. Per-file data rows
(measured live): Desinić 5,074; Hum na Sutli 6,267; Krapina 8,232; Krapinske
Toplice 3,486; Sveti Križ Začretje 7,528; Zabok 11,604 — 42,191 raw data rows.
Reconciliation: 42,191 raw − 1 row rejected by `keep_row` = 42,190 price rows.
The single rejected row is a genuine 0.00 "not for sale" row published by the
chain (Zabok file): "IGLE MEDFINE PLUS 32G 4MM A100 €€", sifra C010626,
maloprodajna_cijena 0.00 — not a parse failure; the zero-price skip drops it
before parsing. products counts distinct product_id (14,859) since ChainWriter
dedupes by product_id. Evidence: `evidence/krapina-441/scratch_counts_output.txt`.

The census (2026-12-11) lists 6 pharmacy rows in Desinić, Hum na Sutli,
Krapina, Sveti Križ Začretje and Zabok; the live index publishes 6 locations
(the sixth, Krapinske Toplice, is not among the census towns). All 6 published
locations are crawled (whatever the index publishes is the chain's own price
data).

## Red→green evidence

- Red (before the adapter existed): `evidence/krapina-441/red.log` —
  `ModuleNotFoundError: No module named 'crawler.store.krapina'` (collection
  error; 1 error during collection).
- Green: `tests/test_krapina.py` — 36 passed after implementation (the red
  run had 1 collection error; the first green run after the adapter had 3
  test-side failures, fixed in the tests: the malformed-price warning logs
  the price value not the product id — the Talan pattern; the mocked
  `fetch_text` boundary replaces the robots check, so the robots gate is
  exercised through the real `fetch_text` in the dedicated robots tests —
  the Talan pattern; the EXPECTED floor now holds the measured counts).
- Full suite: `uv run pytest -q -o addopts=` → **3481 passed, 471 skipped,
  0 failed** (260 s; re-run on the rebased tree, which also carries Jagatić
  #434's 33 tests; the pre-rebase run on `92a6950f` was 3448 passed, 471
  skipped, 0 failed).

## Mutation matrix

Each guard was mutated in `crawler/store/krapina.py`, the target test run,
and the code restored (file verified identical to the original after the
run). Full record: `evidence/krapina-441/mutation-matrix.txt`.

| Mutant | Caught by |
|---|---|
| M1 unit_price column mis-mapped (← bazna_cijena) | `test_sample_unit_price_column` |
| M2 host check dropped (any https host accepted) | `test_index_rejects_offhost_and_malformed_links` |
| M3 date filter dropped (future files accepted) | `test_get_index_page_falls_back_to_older_file_for_earlier_date` |
| M4 robots 5xx fail-open (500 → allow all) | `test_robots_500_fails_closed` |
| M5 empty bazna_cijena treated as required (rows dropped) | `test_sample_empty_bazna_cijena_stays_empty` |
| M6 traversal guard dropped | `test_path_traversal_links_are_rejected` |
| M7 zero-price rows kept (<= → <) | `test_zero_price_row_is_skipped` |
| M8 invalid-date link aborts the index (skip → raise) | `test_get_index_page_skips_links_with_invalid_dates` |

All 8 mutants caught. One mutant initially SURVIVED and the test was fixed:
M2 first targeted `test_get_index_page_selects_latest_file_per_store`, whose
off-host links share the real Desinić file name, so no distinct store entry
appeared and the guard was not pinned; the test was fixed with distinct store
tokens (`test_index_rejects_offhost_and_malformed_links`), after which M2 is
caught.

## Checks (all green before commit)

- `uv sync --frozen` — OK.
- `uv run pytest -q -o addopts=` (FULL suite) — **3481 passed, 471 skipped, 0 failed** (rebased tree; 3448 passed on the pre-rebase `92a6950f` base).
- `uv run ruff check` — All checks passed.
- `uv run ruff format --check` — 447 files already formatted (the two new
  files were reformatted by `ruff format` and re-verified).
- `uv run ty check` — All checks passed.

## Registration (additive, minimal, exactly four shared files)

- `crawler/crawl.py` — import + `CRAWLERS` entry (appended after Vuković).
- `crawler/cli/daily.py` — `EXPECTED["krapina"]` (appended after vukovic).
- `service/chain_names.py` — `"krapina": "Ljekarna Krapinsko-zagorske županije"`.
- `service/chain_categories.py` — `"krapina": "pharmacy"`.

No existing lines reformatted or reordered (diff is additions only). CHANGELOG.md
untouched (the orchestrator owns it).

## Data clearance

Public price-list data (NN 132/2026), class public, ruling owner Tomi 11.12
(census request). No client/member/price-sensitive numbers beyond the publicly
published price lists. The census directory
(~/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/) was read only, never
modified; the raw capture is copied verbatim to `evidence/krapina/raw-capture.txt`.

## Blockers / notes

- None for the adapter itself. The two deferred acceptance criteria
  ("stores geocoded", "staging load") are #464's, per the issue instructions;
  they are NOT implemented here.
- The census lists 6 pharmacy rows but the live index publishes 6 locations,
  one of which (Krapinske Toplice) is not among the census towns; all 6
  published locations are crawled. This mismatch is recorded, not resolved.
- `gh issue close` NOT run; no PR opened (the orchestrator does both after review).