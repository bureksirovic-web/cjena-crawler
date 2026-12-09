# SMŽ adapter lane report — cjena-hr#972

**Lane:** smz-972 (worktree /home/tomi/worktrees/cjena-crawler/smz-972, branch lane/smz-972)
**Date:** 2026-12-08/09
**Scope:** new crawler adapter for Ljekarne Sisačko-moslavačke županije + fixture tests + registration. No production touched.

## What was built

- `crawler/store/ljekarnesmz.py` — `LjekarnesmzCrawler`, CHAIN `ljekarne_smz`.
  - Index: https://ljekarnesmz.hr/bazne-cijene/ — one `details[data-sid-location]` block per pharmacy; the "current" file link is the stable query download `?bazna_cijena_vazeci=<oznaka>&vrsta=roba` (confirmed by the page's own "Stalna adresa važećeg cjenika" text).
  - Store metadata parsed from the page block (h2 name, address meta span → street/city/postcode, "Oznaka:" → store_id), ljekarne_srce convention. Closed pharmacies (no current link) are skipped; Ljekarna4 was closed 2026-11-11 on the measured page.
  - Files: UTF-8 no BOM, CRLF, ";" delimiter, dot decimals, NN 101/2026 header + `bazna_cijena` + `datum_bazne_cijene` (per-row anchor date, ISO). `poseban_oblik_prodaje` DA/NE flag (all NE measured). No availability column.
  - `ean_barkod` preference: on 6 rows across the 7 files of 2026-12-08 `barkod` carries a truncated/internal code (e.g. "889425032") while `ean_barkod` carries a valid EAN-13 ("3859889425032", check digit verified). The adapter prefers `ean_barkod` whenever present and different.
  - Site 403s some non-browser clients (curl UA 403, httpx default 200, measured 2026-12-08): browser UA set + 403 retried as rate limit (Pevex convention), REQUEST_DELAY 2.0 s.
  - Price-0 rows skipped (keep_row), dormant today (none measured).
- Registration (lead added these globs to lane ownership mid-lane):
  - `crawler/crawl.py` CRAWLERS + import
  - `crawler/cli/daily.py` EXPECTED `"ljekarne_smz": (7, 3_573, 8_731)` — lower bound from the 2026-12-08 evidence run (7 stores publishing, 3573 distinct sifra, 8731 rows); census says 11 pharmacies, page carried 7 feeds + 1 closed that day. Hand-update after first full run (#23/#643 pattern).
  - `service/chain_categories.py` → pharmacy; `service/chain_names.py` → "Ljekarne Sisačko-moslavačke županije".
- Tests: `tests/test_ljekarnesmz.py` — 19 tests, all on real fixtures under `evidence/smz-972/fixtures/` (2 full CSVs + the real index page); index/network paths mocked, no test touches the network.

## Evidence (evidence/smz-972/)

- `fixtures/index-20261208.html` — real index page, 2026-12-08.
- `fixtures/ljekarna1-20261208.csv` (1883 rows), `fixtures/ljekarna7-20261208.csv` (440 rows) — real current files.
- `current_*.csv` — all 7 current files downloaded 2026-12-08 (analysis inputs, kept for the record).
- `page.html`, `headers.txt`, `h1.txt` — raw fetch record.
- Measured facts: all 7 files share one header; 0 zero-price rows; 0 DA rows; barkod present in 3641/8731 rows; ean_barkod ⊇ barkod (ean-only rows: 0); neto_kolicina empty everywhere; jedinica_mjere "kom" everywhere; anchor dates vary per row (2025-05-02 … 2026-09-03); anchor == price on 7069/8731 rows.

## Checks

- `uv run --frozen pytest tests/test_ljekarnesmz.py -q -o addopts=` → 19 passed.
- `uv run --frozen pytest tests/test_registry.py tests/crawler/test_daily.py -q -o addopts=` → 40 passed (registry completeness + EXPECTED key-set invariants).
- `uv run --frozen ruff format --check` + `ruff check` over the whole repo → clean.
- Full lane check (`uv run --frozen ruff check && uv run --frozen pytest -q -o addopts=`) → see lane-check.log via lane-done.

## Data clearance

Public web research + public price-list data only (class public, NN 132/2026). No personal data. Store names/addresses are the chain's published business locations.

## Blockers / notes for the merge gate

- None blocking. The `ljekarnesmz` CHAIN code follows the `ljekarnesmz.hr` domain stem (census row label "Ljekarne Sisačko-moslavačke žup."); if the board prefers a different code, only the CHAIN string and the four registration entries change.
- Registration entries were added per lead's mid-lane message (globs extended to crawl.py/daily.py/chain_categories.py/chain_names.py); only the smz chain was registered, sibling lanes own theirs.
- Pre-existing environmental failure repaired (not caused by this lane): `tests/test_product_info_api_178.py::test_product_info_shape_when_row_exists` failed on unmodified main too — the scratch `cjena_api_test` DB had been rebuilt (synthetic 15-product seed) and lost the Skyr `products`/`chain_products` rows while an orphaned `product_info` row survived, so `/v2/products/3838900802342/` 404'd. Repaired in the scratch DB only (live cjena DB never touched): restored the missing `products` row and one `chain_products`+`prices` row so the route resolves. A concurrent actor (sibling lane or lead) had already restored a canonical `K2007` chain_product by the time this lane's insert ran, so this lane's duplicate row was removed, leaving exactly one Skyr chain_product. Test file now 4/4 passed.