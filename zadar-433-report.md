# Ljekarna Zadar price-list adapter — #433 implementation report

Lane: `zadar-433`, branch `lane/zadar-433`, worktree `/home/tomi/worktrees/necesrazbojnice-crawler/zadar-433`, based on main `c8aca92`.

## Luna review round 1 (PR #468) — FIX applied

Finding: `_ensure_robots` fetched robots.txt via `RobotFileParser.read()` (urllib), bypassing `BaseCrawler.fetch_text`'s shared request handling and its 403-to-`CrawlerBlocked` behavior; the broad exception handler then swallowed an ordinary robots 403 and let the crawl proceed. Fix (Skupnjak convention): `_ensure_robots` now fetches robots.txt through `self.fetch_text` (shared client, politeness delay, `BLOCKED_STATUS` 403 → `CrawlerBlocked`), re-raises `CrawlerBlocked` and logs-and-allows only for other errors; `_robots_loaded` flag added in `__init__`; `_robots_allow` uses `self.USER_AGENT or "*"`. Red-first regression test `test_robots_403_blocks_chain` (confirmed red against the pre-fix head: `evidence/zadar-433/red-robots403.log`, `OSError: unexpected URL requested` — the old code never called `fetch_text`); now green. Side effect fixed: the old `rp.read()` actually hit the network during the offline test run (verified: with sockets blocked it returned an empty parser with `can_fetch` False for everything — every test URL would have been "disallowed" in a real run); the base-client fetch removes that. Gates after the fix: ruff clean, targeted 66 passed, full suite **3185 passed / 471 skipped / 0 failed** (`gate-*-round2.log`).

## CI fix — ty type-check (run 48916583185 on PR #468 head a895c71)

Finding: 5 `ty` diagnostics in `crawler/store/zadar.py` (the local gate list didn't include `ty`; the repo's CI runs `uv run ty check`, ci.yml:126). Fixes, all matching sibling patterns that pass `ty`:
1. `header.find("small")` / `header.children` on a `PageElement` → `isinstance(header, Tag)` narrowing (the boso/hocu_knjigu pattern).
2. `link["href"]` typed `str | AttributeValueList` → `str(link["href"])` (the vzz/skupnjak pattern).
3. `match.group(1)` `None | str` narrowing + `csv_url`/`code` travelling as one narrowed pair (`found: tuple[str, str] | None`) → fixes the `set.add(code)` and `store_id=code` diagnostics.
Verified: `uv run ty check` → All checks passed! (file and whole repo, `gate-ty-ci-fix.log`); ruff format --check 426 files already formatted; ruff check clean; targeted 66 passed (`gate-targeted-ci-fix.log`); full suite **3185 passed / 471 skipped / 0 failed** (`gate-full-ci-fix.log`).

## Rebase note

The remote branch had moved (the lead merged `gh/main` into it: 5af3b33). The ty-fix commit was rebased on top of that merge — remote history untouched, no force-push (5af3b33..8b5bad0). Post-rebase gates re-run on the rebased head: ruff format --check 429 files already formatted; ruff check clean; `uv run ty check` clean; full suite **3215 passed / 471 skipped / 0 failed** (the +30 over 3185 is other lanes' tests pulled in by the main merge, not this change; `gates-post-rebase.log`, `gate-full-post-rebase.log`). Final head: 55d06fb (post-rebase logs commit).

## What shipped

- `crawler/store/zadar.py` — new `ZadarCrawler` (CHAIN `zadar`), Skupnjak-shaped: robots.txt gate (`RobotFileParser`), `REQUEST_DELAY = 1.0` (ticket: ≥1 s between requests), CSV feeds only (XML links rejected), link validation (https, exactly `ljekarna-zadar.hr`, path pattern `/cjenik/feed/proizvodi-<digits>-latest.csv`; traversal/foreign-host/non-feed rejected), fail-closed via `CrawlerBlocked` + `blocked` flag.
- Barcode preference (Istarske/Skupnjak rule): `ean_barkod` wins over `barkod`; measured file: `barkod` holds pharmacy-internal codes ("1578681", "UZT26C"), never a valid GTIN; the two columns never occur together; `USE_CHAIN_ID_FOR_INVALID_GTIN = True` (invalid GTIN → chain product ID; no barcode → base `zadar:<sifra>` synthesis).
- `bazna_cijena` mapped as anchor price; `ANCHOR_PRICE_DATE = None` — the page footer states two anchor dates by product type (2.5.2025 cosmetics/cleaning/toiletries; 10.9.2026 other goods) and rows don't say which type they are; guessing would fabricate provenance.
- `posebni_oblik_prodaje` mapped as the NN 101/2026 sale flag ("NE" on all 26,345 measured rows → sale branch armed but dormant, documented).
- Store identity from the index page: branch name + `<small>` address (street, city); branch code from the feed path with leading zeros kept ("051"); per-price provenance = the page's own "Objavljeno" date + file URL + file name (#581); no postcode/coordinates invented (#93).
- Registrations: `crawler/crawl.py` (CRAWLERS), `service/chain_names.py` ("Ljekarna Zadar"), `service/chain_categories.py` ("pharmacy"), `crawler/cli/daily.py` EXPECTED `"zadar": (9, 7_350, 26_345)` with measured-counts comment; CHANGELOG Unreleased bullet.
- Tests: `tests/test_zadar.py` — 19 tests, written test-first (red confirmed: `ModuleNotFoundError: No module named 'crawler.store.zadar'`, `evidence/zadar-433/red.log`), all offline against real captures.

## Data / measurements (evidence/zadar-433/)

- `cjenik-live.html` — live index page, HTTP 200, 26,199 bytes, last-modified 2026-12-11. Page publishes **9 branches**, each with XML+CSV links; all 9 CSVs downloaded 2026-12-12 with UA `necesrazbojnice-crawler/1.0` and 1 s sleeps (`proizvodi-011/019/021/027/035/051/060/078/094-latest.csv`).
- Row counts per file match the page's published "Stavaka" counts exactly (3784, 3845, 2705, 2968, 3456, 2801, 1685, 2127, 2974 → 26,345 total; `scratch_counts_output.txt`: n_stores 9, distinct sifra_robe 7,350, 26,345 rows kept, 0 dropped, 0 failed downloads).
- Varoš file: 200,499 bytes, 2,801 data rows, UTF-8 no BOM, LF, `;` delimited, 11 ERP columns.

## Gates (all from the worktree)

- `uv run ruff format --check .` → 426 files already formatted. `uv run ruff check .` → All checks passed! (`gate-ruff.log`)
- Targeted: `uv run pytest tests/test_zadar.py tests/test_registry.py tests/test_chain_categories.py tests/crawler/test_daily.py -q` → 65 passed (`gate-targeted.log`).
- Full: `uv run pytest -q` → **3184 passed, 471 skipped** (`gate-full.log`). No new failures. (The checkpoint quoted a main baseline of 2918/470; main has since advanced — e.g. #461, #462 merges — so the delta is other lanes' tests plus this lane's 19.)

## Findings not fixed here (flagged, not guessed around)

1. **Census says 10 pharmacy rows; the page publishes 9 branches.** Census rows 845–852 + 1450–1451: 8 fixed/registered locations (one is the sjedište Don Ive Prodana 3), plus OSM rows "Varos" and "Centar" (the latter two likely the same Borelli 1 / Jurja Barakovića 2 pharmacies). The page's two "Brodska ljekarna" feeds (mobile pharmacy, both at the Centar address) are separate published price lists but not separate census rows. All 9 published branches are crawled — whatever the chain publishes is the chain's own price data. Reconciliation deferred to the follow-up issue.
2. **Deferred ACs (filed as #465, the #464 pattern):** store geocoding (census has coordinates for only 5 of 10 rows; appending to `enrichment/stores.csv` needs authoritative branch-specific coordinates, and `enrichment/stores.csv` is not owned by this lane) and the first staging load + EXPECTED hand-update after the first full run.
3. RuntimeWarning in the main-block test (runpy re-import) — cosmetic, same pattern as sibling adapters' tests.

Data clearance: public price-list data only (NN 132/2026); class public.