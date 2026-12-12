# rijeka-440 report — Ljekarna Rijeka adapter (#440)

**Rebased head:** `4072684` (branch `lane/rijeka-440`, base `gh/main` = `c376767`, the Zadar #433 merge). Not pushed.

## What landed (one commit, lane-owned files only)
- `crawler/store/ljekarna_rijeka.py` — new adapter: NN 132/2026 `<Cjenik>` XML from `ljekarna-rijeka.hr/cjenik/`; newest publication per branch on/before the requested date; six published branches P-2..P-7 (HQ publishes no feed, never manufactured); malformed link (file name in host position) recovered under `/wp-content/cjenici/` on the chain's own HTTPS host; `SidrenaCijena` anchor (no ref date), `PosebanOblikProdaje` sale flag (armed, dormant — all rows NE), `NazivPosebnogOblika` → `special_sale_type`, `Dostupnost` → availability; `//Usluge` excluded; invalid GTINs → chain product ID (#416); empty index = normal gap; download/parse failure = blocked (vzz #431 convention).
- `tests/test_ljekarna_rijeka.py` — 4 offline tests (ticket sample against the real P-2 file; index-page selection of six branches + malformed-link recovery; pre-publication ValueError). RED confirmed first (ModuleNotFoundError), then GREEN.
- Registered: `crawler/crawl.py` (import + CRAWLERS entry), `service/chain_names.py` ("Ljekarna Rijeka"), `service/chain_categories.py` ("pharmacy").
- `enrichment/stores.csv` — 6 rows appended, ids 10665–10670, published P-code identity, census-verified zipcodes (51000 ×5, 51213 Jušići), blank lat/lon/phone.
- `CHANGELOG.md` — entry under Unreleased (rebase kept both the Zadar and Rijeka entries).
- Evidence: `evidence/ljekarna-rijeka/` (sample.xml, index.html, archive-cjenici.html), `evidence/rijeka-440/evidence-run-2026-12-12.txt`.

## Census reconciliation (binding guide decisions)
- Six published branches verified independently (live HTTP 200 on all six files); census lists 7 Ljekarna Rijeka rows — HQ (Cambierieva bb, sjedište) has no feed, P-1 absent, no seventh feed manufactured.
- Published wins where they differ: P-4 "T. Strižića 5" (census said M.Albahari 7a); P-7 city "Jušići" (census place Jurdani); P-5 "Vukovarska 96a" (census said 96).
- Staging price counts (live evidence run, 2026-12-12): P-2 26,889 / P-3 19,178 / P-4 17,186 / P-5 15,339 / P-6 16,130 / P-7 17,088 = **111,810 products** total.

## Decisions
- **lat/lon left blank** in stores.csv: cakovec precedent (only pharmacy chain in the file, all rows blank) and issue #93 (no invention); `scripts/enrich_stores_from_crawl.py` documents the same convention (geocoding is a later pass). The census coordinate for Vukovarska 96 conflicts with the Nominatim reference by ~2.5 km, so geocoding is deferred, not guessed.
- ruff/format/ty verified with the worktree `.venv` versions (ruff 0.11.10, ty 0.0.83 = uv.lock/CI pins): all green on lane files. (The job venv's ruff 0.17.6 reports G201/RUF012/UP035 noise that every existing merged adapter also reports — 9–11 errors each — so not lane-specific.)

## Deviations / blockers for the lead
1. **`crawler/cli/daily.py` is not lane-owned**, so the `ljekarna_rijeka` EXPECTED entry could not be added. Full suite post-rebase (with conftest, worktree venv): **2 failed, 3217 passed, 471 skipped** — both failures are the EXPECTED gap: `tests/crawler/test_daily.py::test_expected_covers_all_chains` and `ops/test_crawl_completeness.py::PassTests::test_all_chains_complete_exits_zero` (post-rebase output: "Complete: 74/75", "registered chain with no EXPECTED baseline: ljekarna_rijeka"; verified still failing at head 4072684). Suggested entry for a lane that owns daily.py: `(6, 111_810, 223_620)` — 6 branches, 111,810 products, 223,620 prices (2× products; SidrenaCijena + MaloprodajnaCijena per product), measured 2026-12-12.
2. Rebase conflicts in `crawler/crawl.py`, `service/chain_categories.py`, `CHANGELOG.md` resolved by keeping BOTH the Zadar and Rijeka registrations (append, not overwrite), per lead instruction. `chain_names.py` and `stores.csv` auto-merged cleanly (no id collisions — Zadar deferred its stores rows to #465).

## Proving commands (all green at head 4072684)
- `~/Research/jobs/2026-12-06-cjena-hr/.venv/bin/python -B -m pytest -qs --noconftest -p no:cacheprovider tests/test_istarske.py tests/test_cakovec.py tests/test_pharmacy_barcodes_416.py tests/test_ljekarna_rijeka.py` → **68 passed** (64 baseline + 4 new).
- `tests/test_registry.py` + `tests/test_chain_categories.py` → **13 passed**.
- `.venv/bin/ruff check` / `.venv/bin/ruff format --check` / `.venv/bin/ty check` on all five lane source files → all green.