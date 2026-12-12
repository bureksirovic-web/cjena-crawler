# krizevci-439 report

## What was built

`crawler/store/krizevci.py` (KrizevciCrawler, CHAIN="krizevci"): a price-list
adapter for https://www.ljekarna-krizevci.hr, the host that publishes the
NN 132/2026 price lists of Ljekarna Križevci and Ljekarne ŠAMUGA under one
OIB (50560357007).

- **Discovery**: files are found through the public index page
  `/objava-cjenika/` (never a hardcoded dated URL, the lepes/talan rule).
  File names match `<OIB>_<STORE-NAME>_<NN>_ROBA_001_<YYYYMMDD>_<HHMM>.CSV`;
  only ROBA (goods) files are price lists; the newest file published on or
  before the wanted date wins per store; date/time come from the file name
  and are recorded per price (#581 provenance: `source_file`, `source_url`,
  `published_date`).
- **Guards**: HTTPS only on exactly `www.ljekarna-krizevci.hr` (no apex,
  subdomain, userinfo or non-default port); path must sit under
  `/wp-content/uploads/kt_bazna_cijena/` with no `..` (raw-href traversal
  rejected before urljoin can fold it); invalid calendar dates in file
  names are skipped with a warning.
- **Fail-closed**: robots.txt checked before every fetch (RFC 9309);
  Disallow → CrawlerBlocked; 404 robots.txt = no rules; 403/429/5xx/network
  fail closed. An unreachable index, a failed store download, an unparsable
  store file, or an empty store file all set the blocked flag and raise
  CrawlerBlocked("chain incomplete") after the stores yielded before it
  (the Čakovec/Vuković pattern).
- **Row guards**: keep_row rejects rows with no valid positive price
  (case-insensitive price column lookup, so a header casing change cannot
  silently drop every row); value-based barcode preference
  (valid `ean_barkod` → valid `barkod` → empty), then the base synthesizes
  `krizevci:<sifra>` via USE_CHAIN_ID_FOR_INVALID_GTIN (#416 mechanism) —
  an invalid GTIN is never exported.
- **Honest empty fields**: empty `bazna_cijena` stays None (no reference
  date in the header → ANCHOR_PRICE_DATE=None); empty optional fields stay
  empty strings/None; the NN 101/2026 sale flag (`poseban_oblik_prodaje`)
  is armed but dormant (published empty on every measured row); no
  availability column → `available=None`.
- **Politeness**: REQUEST_DELAY = 1.0 s (ticket asks >= 1 s/request).

Registration (additive, minimal, exactly four shared files):
`crawler/crawl.py` (import + CRAWLERS entry), `crawler/cli/daily.py`
(EXPECTED `"krizevci": (3, 8_269, 14_376)` with measured-evidence comment),
`service/chain_names.py` (`"krizevci": "Ljekarna Križevci"`, alphabetical),
`service/chain_categories.py` (`"krizevci": "pharmacy"`). CHANGELOG.md
untouched per lane brief.

## Chain-key decision (evidence-based, nothing invented)

ONE chain key **"krizevci"** for the whole ljekarna-krizevci.hr host.

- Census `price_list_sources.csv` records ONE host row:
  `ljekarna-krizevci.hr`, owners "Ljekarna  Križevci | Ljekarna Križevci |
  Ljekarne ŠAMUGA", 7 pharmacies.
- All 7 census pharmacy rows point at that same host (owners split 4/3;
  towns Križevci 5, Sveti Ivan Žabno 1, Zagreb 1).
- Live probe 2026-12-12: every store file the index publishes carries the
  SAME OIB `50560357007` in its file name — one operator publishes the
  lists of both named chains on one host. Census lane logs (result_00,
  result_03, result_00.rushed) confirmed=true with notes "same operator"
  and "/objava-cjenika/ lists daily CSV per store (001/002/003)".
- The census names are owner names, not separate chains; no merged or
  invented chain name. Display name follows the site's own title
  "Ljekarna Križevci" (page title "Objava cjenika – Ljekarna Križevci",
  live 2026-12-12), which is also a census owner name and the issue title's
  first name.

Store identity: the census lists 7 pharmacy rows, but the site publishes
exactly THREE store files (tokens 001/002/003) under the one OIB — one per
pharmacy with a published list. Exactly those three are crawled; the census
count is not a download target. File names carry no pharmacy name, so every
store carries the fallback name "Ljekarna Križevci <token>" (no invented
name); lat/lon stay None (never fabricated, #93).

## Acceptance criteria status (issue #439)

| Criterion | Status |
|---|---|
| New adapter per crawler/store/base.py following istarske.py / cakovec.py | DONE — `crawler/store/krizevci.py` |
| Fixture test from the sample | DONE — `tests/test_krizevci.py` (33 tests), fixtures are byte-exact copies of the census captures (`evidence/krizevci/`) plus the issue body sample (`evidence/krizevci/sample-issue-body.csv`, sha256 a704bf5d…) |
| Stores geocoded | DEFERRED to #464 (enrichment/stores.csv append; no krizevci rows exist and the file is not lane-owned; coordinates never invented per #93) |
| Staging load shows the branches with prices | DEFERRED to #464 (same reason: staging append not lane-owned) |
| Polite (>=1 s/request, robots.txt respected) | DONE — REQUEST_DELAY=1.0, robots gate fail-closed |

## Red → green evidence

- Red (written first, before the adapter existed):
  `evidence/krizevci-439/red.log` — `ModuleNotFoundError: No module named
  'crawler.store.krizevci'`, "1 error in 0.81s".
- Green (adapter file): `evidence/krizevci-439/green.log` — 33 passed.
- Full suite: `evidence/krizevci-439/pytest-full.log` — 3445 passed,
  471 skipped, 0 failed (skips are all pre-existing DB-DSN-dependent tests,
  none krizevci-related).

## Mutation matrix (16 mutants, all killed)

Each mutant was applied to the adapter/registration, the targeted test(s)
confirmed to FAIL, then the original bytes restored. Full log:
`evidence/krizevci-439/mutation-matrix.log`.

| # | Mutant | Caught by |
|---|---|---|
| M1 | keep_row price guard disabled (zero/missing price accepted) | test_keep_row_rejects_zero_and_unparsable_prices; test_keep_row_rejects_missing_price_column_value |
| M2 | unit_price mapped to another column | test_unit_price_column_is_read_not_fallen_back |
| M3 | host rejection disabled | test_get_index_page_rejects_foreign_hosts_and_traversal |
| M4 | date filter disabled (postdate files accepted) | test_get_index_page_skips_files_published_after_the_date |
| M5 | robots 5xx fail-open | test_robots_5xx_fails_closed |
| M6 | robots 403 fail-open | test_robots_403_blocks_the_chain |
| M7 | robots network error fail-open | test_robots_network_error_fails_closed |
| M8 | barcode preference: invalid ean exported as-is | test_invalid_ean_barkod_falls_back_to_valid_barkod; test_no_valid_barcode_synthesizes_chain_code |
| M9 | USE_CHAIN_ID_FOR_INVALID_GTIN disabled | test_invalid_gtin_replaced_by_chain_code_in_fix |
| M10 | raw traversal check disabled | test_get_index_page_rejects_foreign_hosts_and_traversal |
| M11 | branch download failure swallowed | test_iter_stores_keeps_stores_yielded_before_a_failed_branch |
| M12 | empty store file accepted | test_iter_stores_empty_file_marks_chain_incomplete |
| M13 | index failure swallowed | test_iter_stores_index_failure_blocks |
| M14 | impossible date accepted (month 13) | test_file_pattern_rejects_services_and_foreign_shapes |
| M15 | services (USLUGE) files accepted | test_file_pattern_rejects_services_and_foreign_shapes |
| M16 | registration removed | test_krizevci_registered_everywhere |

M9 note: in the normal parse flow `parse_csv_row` already clears invalid
barcodes before `fix_product_data` sees them, so the flag's own contribution
is pinned by calling `fix_product_data` directly with an invalid-GTIN
barcode (13-digit internal-code shape). The first matrix run showed M9
surviving; the test was added and the mutant re-verified (killed).

## Check results (all green)

- `uv sync --frozen` — OK.
- `uv run pytest -q -o addopts=` — pre-merge: 3445 passed, 471 skipped,
  0 failed (evidence/krizevci-439/pytest-full.log); post-merge gate:
  3478 passed, 471 skipped, 0 failed
  (evidence/krizevci-439/gate-full-postmerge.log; the +33 are jagatic's
  tests arriving with the gh/main merge).
- `uv run ruff check` — All checks passed (pre- and post-merge).
- `uv run ruff format --check` — all files formatted (444 pre-merge,
  447 post-merge).
- `uv run ty check` — All checks passed (pre- and post-merge).

## gh/main merge (fleet convention)

gh/main advanced by one commit after this lane's base: ec55c732 (Ljekarne
Jagatić #434), which touched the same four shared files at the same spots
(end of CRAWLERS, end of EXPECTED). Following the lepes/talan/jagatic
fleet convention, `gh/main` was merged into the lane (merge commit e29e4ea5).
Git auto-resolved with no conflicts; both chains were verified present in
all four shared files after the merge (jagatic imports/registrations
intact, krizevci registrations intact), and the full check suite was
re-run on the merged state (gate-full-postmerge.log: 3478 passed,
471 skipped, 0 failed; ruff, ruff format --check, ty all green).
The merge propagated main's CHANGELOG.md (jagatic entry) without editing
it — the documented orchestrator exception from the lepes lane.

## Measured counts (EXPECTED baseline)

Live full-chain run 2026-12-12 (evidence/krizevci-439/scratch_counts_output.txt):
3 stores (001/002/003), 14,376 price rows after (store_id, product_id)
dedupe, 8,269 distinct product_id. One published 0.00 not-for-sale row in
store 002 (C002028, KOMPRESE STER. 10x10 NETKANE 6 SL A2/50) dropped by
keep_row; 0 failed downloads; blocked flag False. EXPECTED registered as
(3, 8_269, 14_376) with the evidence comment in daily.py.

Live captures preserved under `evidence/krizevci-439/`: index snapshot
(sha256 9182e953…), robots.txt (sha256 297c4734…), store-file heads with
sizes/hashes (live-store-file-heads.txt). Census captures under
`evidence/krizevci/` are byte-exact copies; the census directory was not
modified.

## Data clearance

public price-list data (NN 132/2026), class public, ruling owner Tomi 11.12
(census request).

## Blockers

None. Deferred items are tracked in #464 (store geocoding + staging load),
per the lane brief; nothing in this change depends on them.
