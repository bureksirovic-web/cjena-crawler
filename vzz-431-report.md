# vzz-431 report — Ljekarna Varaždinske županije adapter (#431)

Verdict: DONE. Branch `lane/vzz-431`, worktree `/home/tomi/worktrees/necesrazbojnice-crawler/vzz-431`. Pushed; PR opened against main. The branch was stacked on #457 (primapharme); #457 merged as 34c9d8a before push, so the branch was rebased onto it and the registration-file conflicts resolved keeping both the primapharme and ljzz entries plus vzz.

## What changed

- `crawler/store/vzz.py` (new): `VzzCrawler`, chain code `vzz`, base URL `https://cjenik.ljekarna-vzz.hr`.
  - Index walk: the archive is paginated ("Stranica X od Y"); `get_index` follows the "Starije" link page by page (capped at `MAX_INDEX_PAGES = 50`, revisit-safe) and merges the requested date's section across EVERY page carrying it, stopping at the first page that no longer carries the date (Luna review round 1 on PR #462: a date section can straddle a page boundary — measured 2026-12-09 splits 6/14 across pages 1–2). A capped walk that ends with the date section still present fails closed (blocked flag + `CrawlerBlocked`) rather than returning a partial list (Luna review round 2). A date on no page is a format break: blocked flag + `CrawlerBlocked` (Čakovec rule).
  - Selection: only files under `/cjenici/<date>/` with a case-insensitive `.csv` extension; `_USLUGA_` services lists skipped; duplicates deduped; off-host / non-HTTPS / path-traversal links rejected (verified 2026-12-12 with an explicit evil/traversal/admin fixture test).
  - CSV: the 11-column NN 132/2026 ERP shape, ";" delimited. `bazna_cijena` → `anchor_price` (`ANCHOR_PRICE_DATE = None`, the header states no reference date); `poseban_oblik_prodaje` → sale flag (published empty on every measured row — armed but dormant); no availability column; `barkod` primary barcode column with `ean_barkod` as alternative spelling; invalid GTINs export `vzz:<sifra>` (`USE_CHAIN_ID_FOR_INVALID_GTIN = True`, #416 pattern); rows without a valid positive price rejected in `keep_row`.
  - Store identity: branch code from the file name kept as a STRING with leading zeros (e.g. `"008"`), per the binding decision; both owner OIBs (43158005754, 770677061) are the same chain; address slugs published ASCII-folded are kept as-is; coordinates never invented (`lat`/`lon` stay None).
  - Politeness: `REQUEST_DELAY = 1.0`; robots.txt (verified 2026-12-12) disallows only `/admin`; default httpx UA served HTTP 200 on index and files.
  - `__main__` block tolerates `CrawlerBlocked` ("Chain incomplete: …"), cakovec pattern.
- Registrations: `crawler/crawl.py` (`CRAWLERS`), `crawler/cli/daily.py` (`EXPECTED["vzz"] = (20, 14_485, 63_256)`), `service/chain_names.py` (`"vzz": "Ljekarna Varaždinske županije"`), `service/chain_categories.py` (`"vzz": "pharmacy"`).
- `CHANGELOG.md`: Unreleased entry (pre-existing in the worktree, left as-is).
- `tests/test_vzz.py`: 17 tests, all network-mocked against saved index captures.
- `evidence/vzz/`: real captures (index pages 1–2, 2026-12-12; seven-row Bednja CSV excerpt).
- `evidence/vzz-431/`: `scratch_counts.py` + `scratch_counts_output.txt` — live measurement run, 2026-12-12.

## Red → green evidence

- RED: `tests/test_vzz.py` failed at collection with `ModuleNotFoundError: No module named 'crawler.store.vzz'` before the adapter existed.
- GREEN (proving command): `uv run --frozen pytest -q tests/test_vzz.py tests/test_registry.py tests/test_chain_categories.py tests/crawler/test_daily.py` → **62 passed**.
- Full suite: `uv run --frozen pytest -q` → **2908 passed, 470 skipped**.
- Live CLI crawl: `uv run --frozen python -m crawler.cli.crawl staging/vzz --chain vzz --date 2026-12-11` → exit 0; `staging/vzz/2026-12-11.zip` holds 20 stores + 14,485 products + 63,256 prices (77,761 rows incl. headers), matching `EXPECTED`; transcript `evidence/vzz-431/crawl_cli_output.txt`.
- Gates: `ruff check` → All checks passed; `ruff format --check` → 410 files already formatted; `ty check` → All checks passed.

## EXPECTED counts (live measurement, not guessed)

The guide's staging run had failed (read-only fs), but the host resolves from this rig (157.90.35.173, robots.txt HTTP 200), so the counts were measured live on 2026-12-12 against the newest published date (2026-12-11), respecting robots.txt and the 1 s delay:

- 20 stores (all branch ROBA files downloaded, 0 failed downloads)
- 14,485 distinct product_ids
- 63,256 price rows

The existing `staging/vzz/2026-12-11/` output (untracked; not a lane-owned path) independently confirms the same three numbers (21/14486/63257 lines incl. headers). The `EXPECTED` entry cites the evidence file and follows the #23/#643 hand-update pattern.

## Deviations from the guide / notes

1. The guide referenced `cakovec.py` line ranges and a `keep_row(row, context)` / `fix_product_data(data, row)` signature pair; the actual base signatures at this HEAD are `keep_row(row)` and `fix_product_data(data)` (the guide's line numbers were stale at 5127d8f). Implemented against the real signatures; tests pass.
2. `parse_index` accepts any `.csv` under the date directory except `_USLUGA_` lists, rather than requiring a `_ROBA_` marker — the test's `OK.CSV` fixture (no marker) must be accepted, and the date directory + USLUGA exclusion selects ROBA files only (the binding decision).
3. The 2026-12-09 section spans pages 1–2 in the captures (6 + 14 links); `get_index` merges the date across both pages and stops at the first page no longer carrying it (regression test `test_get_index_merges_date_across_pages` pins all 20 branches). Supersedes the filed finding #463.
4. Census reconciliation (17 pharmacies vs 20 published branches) is left offline as instructed; no coordinates invented.
5. `staging/` output left untracked (not a lane-owned path).