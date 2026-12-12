# Lane report — skupnjak-445

Issue: bureksirovic-web/necesrazbojnice-crawler#445 — new store adapter for
ljekarne-skupnjak.hr pharmacy price lists (chain "Ljekarne Skupnjak").
Branch: `lane/skupnjak-445`, base main @ 5127d8f. Guide comment
("### ENRICHED (codex gpt-6.3-astra)") is binding; all its IMPLEMENTATION
decisions were followed, no PRODUCT decision was open.

## What was built

- `crawler/store/skupnjak.py` — new `SkupnjakCrawler(BaseCrawler)`,
  `CHAIN = "skupnjak"`. Implements `get_index`, `get_index_page`,
  `iter_stores`, `get_all_products`, `parse_csv_row`, `keep_row`,
  `fix_product_data` per the guide, following the cited references
  (`crawler/store/cakovec.py` for the incomplete-chain/blocked contract and
  host-pinning; `crawler/store/istarske.py` for the ean_barkod-over-barkod
  preference and the "poseban_oblik_prodaje" spelling).
  - Guide decisions implemented: publisher PJ identifiers kept with leading
    zeros as store IDs; dated `ROBA` downloads discovered from `/cjenici`;
    foreign hosts, stale dates (> `MAX_STALE_DAYS = 2`) and duplicate branch
    files rejected (newest wins); `ean_barkod` preferred over `barkod`;
    `USE_CHAIN_ID_FOR_INVALID_GTIN = True`; `poseban_oblik_prodaje` mapped
    exactly (DA/NE sale flag); missing price headers rejected via
    `REQUIRED_COLUMNS`; nonpositive prices skipped; robots.txt honoured
    (fail-open when unavailable, block on disallow/403);
    `REQUEST_DELAY = 2.0`; `CrawlerBlocked` on incomplete downloads.
  - Politeness note: the adapter uses the shared `BaseCrawler.fetch_text`
    (retry/backoff) with `REQUEST_DELAY = 2.0`; robots.txt is checked before
    the first request via the same pattern as `crawler/store/locator.py`.
    No locator exists for this chain, so coordinates stay `None` — never
    invented (#93); the census addresses belong to the deferred geocoding.
- `crawler/crawl.py` — one import line + one `CRAWLERS` entry (additive).
- `crawler/cli/daily.py` — `EXPECTED["skupnjak"] = (3, 3, 3)` (additive).
  Stores = 3: the census's 4 pharmacy rows are 3 distinct addresses
  (Zagrebačka 13, Varaždin appears twice; Frana Supila 50, Varaždin;
  Koprivnička 78/A, Šemovec/Trnovec Bartolovečki), and the census lane
  verified 3 daily goods files on `/cjenici`. Products/prices = 3 is a
  minimal floor, NOT a measured count: this rig cannot resolve
  ljekarne-skupnjak.hr (no DNS) and the staging load is deferred, so the
  only measured products are the 3 rows of the 2 KB sample. Comment in the
  file says hand-update after the first full run (#23, #643 pattern).
- `service/chain_names.py` — `"skupnjak": "Ljekarne Skupnjak"` (additive).
- `service/chain_categories.py` — `"skupnjak": "pharmacy"` (additive).
- `tests/test_skupnjak.py` — 24 tests, including the guide's required
  `test_real_csv_preserves_prices_and_identifiers` asserting exactly the
  guide's three expected `(product_id, price, anchor_price, barcode)`
  tuples. Network paths mocked at `fetch_text` per
  `tests/test_cakovec.py` / `tests/test_istarske.py` patterns.
- `evidence/skupnjak/sample.csv` — fixture from REAL data only: the header
  and the two ABAN rows verbatim from the census sample file
  (`~/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/verify/samples/
  ljekarne-skupnjak.hr.txt`); the third row (ABASAGLAR 1106332, EAN
  3837000155761, 95.00) completed from the same census run's full head
  recorded in `verify/verify.json` (identical 206 range fetch of the same
  URL — real values, nothing invented). CRLF line endings as published.
  The tests read this file.

## Red / green evidence

- RED: `evidence/skupnjak-445/red.log` — tested revision
  `5127d8fee3cdbd6f0bf6b3a0da2f7b5e3e658e27` (base, adapter absent).
  Result: `ERROR tests/test_skupnjak.py` /
  `ModuleNotFoundError: No module named 'crawler.store.skupnjak'`
  (collection error, exit 2).
- GREEN: `evidence/skupnjak-445/green.log` — tested revision
  `a5dd5b06346d06f788c6881910787e0f4d95ed2d` (commit
  `feat(#445): Skupnjak adapter — parse pharmacy price-list CSV, register
  chain, fixture tests`).
  - `uv run pytest tests/test_skupnjak.py -v`: 24 passed.
  - Guide proving command (same four suites, run with the repo venv):
    `tests/test_registry.py tests/test_cakovec.py
    tests/test_pharmacy_barcodes_416.py tests/test_skupnjak.py` → 63 passed.
  - `uv run ruff check`: All checks passed.
  - `uv run ruff format --check`: 406 files already formatted.
  - `uv run ty check`: All checks passed.
  - Full suite `uv run pytest -q`: **1 failed, 2901 passed, 470 skipped**.
    The single failure is the pre-existing, tracked
    `tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`
    (#413/#427). Verified by stashing all lane changes and re-running the
    suite at base: `1 failed, 2877 passed, 470 skipped` — same single
    failure, same skip count; the lane adds exactly 24 passing tests
    (2877 + 24 = 2901). No other failure.

## Shared-file collision note

Parallel lane #429 (primapharme) edits the same four shared files
(`crawler/crawl.py`, `crawler/cli/daily.py`, `service/chain_names.py`,
`service/chain_categories.py`) concurrently. All four edits in this lane are
strictly additive single insertions (`git diff --stat`: 945 insertions,
0 deletions across the whole commit); no existing line was reformatted or
reordered. Merge conflicts in these files are expected and are for the
orchestrator to resolve at merge time. `enrichment/stores.csv` was NOT
touched. No other adapter, no shared barcode handling, no schema, no
production data.

## Deferred (with reasons)

- **Geocoding / `enrichment/stores.csv` append and staging load — DEFERRED.**
  Per the lane brief: census count 4 is not a download target, and this rig
  cannot resolve ljekarne-skupnjak.hr (no DNS), so no live verification or
  staging measurement was possible here. The adapter never invents
  coordinates; the census addresses (Zagrebačka 13 and Frana Supila,
  Varaždin; Koprivnička 78/A, Šemovec/Trnovec Bartolovečki) are recorded in
  the adapter docstring for the deferred geocoding step.
- **Live index recheck and `EXPECTED` refresh.** The guide asks to recheck
  the live index before implementing selectors and measuring counts; the rig
  has no DNS for the host. The link rules follow the verified file shape
  (byte-verified PJ-02 filename) and the census findings (3 daily files);
  `EXPECTED["skupnjak"]` is a documented floor to be hand-updated after the
  first full run (#23, #643 pattern), exactly as the sdz/joukhadar/farmacia/
  cakovec/istarske entries document their own provenance.
- **CHANGELOG entry.** The guide lists `CHANGELOG.md:3` — Unreleased entry;
  CHANGELOG.md is not in this lane's owned-files list, so the entry is left
  to the orchestrator/merge step. Noted here so it is not lost.

## PR state

**PR HELD for team slot.** Checked at 01:10 with
`gh pr list -R bureksirovic-web/necesrazbojnice-crawler --state open`:
7 open PRs, none mine — including #426 (cat8-410) and #457
(lane/primapharme-429, the parallel #429 lane). The team's ≤2 open-PR cap
is exceeded, so per the lane brief the branch was pushed
(`git push -u gh lane/skupnjak-445`, new branch on bureksirovic-web) and
NO PR was created (lane-done was not run). The orchestrator should open
the PR when a slot frees; the PR body must say "Fixes
bureksirovic-web/necesrazbojnice-crawler#445" (the issue lives in the
crawler repo, not cjena-hr).

## Blockers

None for the code lane. Environment limits only: no DNS for
ljekarne-skupnjak.hr (offline fixture instead of live fetch; `EXPECTED`
counts are floors), and no DB provisioning (pure-function tests only, per
the brief — DB-backed tests skip as the suite's documented offline baseline).