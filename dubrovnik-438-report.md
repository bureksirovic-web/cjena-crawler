# dubrovnik-438 report

## What was built

`crawler/store/dubrovnik.py` (DubrovnikCrawler, CHAIN="dubrovnik"): a
price-list adapter for https://ljekarna-dubrovnik.hr, the host that
publishes the NN 132/2026 price lists of Ljekarna Dubrovnik.

- **Discovery**: files are found through the public index page
  `/cjenici/` ("Cjenici – Ljekarna Dubrovnik", live 2026-12-12), never a
  hardcoded dated URL (the lepes/talan rule). File names match
  `<OIB>_<store-name>_<NN>_ROBA_001_<YYYYMMDD>_<HHMM>.CSV`; only ROBA
  (goods) files are price lists (the index also publishes USLUGA services
  lists, skipped); the newest file published on or before the wanted date
  wins per store (the file-name time breaks same-day ties); date and time
  come from the file name and are recorded per price (#581 provenance:
  `source_file`, `source_url`, `published_date`).
- **Guards**: HTTPS only on exactly `ljekarna-dubrovnik.hr` (no subdomain,
  no userinfo, no non-default port); path must sit under `/ftp/` with no
  `..` (raw-href traversal rejected before urljoin can fold it); invalid
  calendar dates in file names are skipped with a warning.
- **Store keying**: stores are keyed by the 3-digit STORE TOKEN, not by
  (OIB, token). The archive carries store 012 under a FORMER OIB
  (000000012, 2026-11-17..25; the chain changed OIB to 76696926779 around
  2026-11-26, same store name token on both) — keying by token keeps one
  entry per store and lets a date before the OIB change still find store
  012's list (pinned by test_get_index_page_former_oib_file_loses_to_current_oib_same_store).
- **Fail-closed**: robots.txt checked before every fetch (RFC 9309);
  Disallow → CrawlerBlocked; 404 robots.txt = no rules (the live site's
  actual answer, probed 2026-12-12, captured in
  evidence/dubrovnik-438/live-robots-404.txt); 403/429/5xx/network fail
  closed. An unreachable index, a failed store download, an unparsable
  store file, or an empty store file all set the blocked flag and raise
  CrawlerBlocked("chain incomplete") after the stores yielded before it
  (the Čakovec/Vuković pattern).
- **Row guards**: keep_row rejects rows with no valid positive price
  (case-insensitive price column lookup, so a header casing change cannot
  silently drop every row); value-based barcode preference (valid
  `ean_barkod` → valid `barkod` → empty), then the base synthesizes
  `dubrovnik:<sifra>` via USE_CHAIN_ID_FOR_INVALID_GTIN (#416 mechanism) —
  an invalid GTIN is never exported.
- **Honest empty fields**: empty `bazna_cijena` stays None (no reference
  date in the header → ANCHOR_PRICE_DATE=None); empty optional fields stay
  empty strings/None; the NN 101/2026 sale flag (`poseban_oblik_prodaje`)
  is armed but dormant (published empty on every captured row); no
  availability column → `available=None`.
- **Politeness**: REQUEST_DELAY = 2.0 s (ticket asks >= 1 s/request; the
  lane brief asks for 2.0).

Registration (additive, minimal, exactly four shared files):
`crawler/crawl.py` (import + CRAWLERS entry), `crawler/cli/daily.py`
(EXPECTED `"dubrovnik": (7, 11_903, 39_003)` with measured-evidence
comment), `service/chain_names.py` (`"dubrovnik": "Ljekarna Dubrovnik"`,
alphabetical), `service/chain_categories.py` (`"dubrovnik": "pharmacy"`).
CHANGELOG.md untouched per lane brief.

## Chain-key decision (evidence-based, nothing invented)

ONE chain key **"dubrovnik"** for the whole ljekarna-dubrovnik.hr host.

- Census `price_list_sources.csv` records ONE host row:
  `ljekarna-dubrovnik.hr`, owner "Ljekarna Dubrovnik", 7 pharmacies, csv.
- All 7 census pharmacy rows point at that same host (towns Dubrovnik and
  Trpanj, plus the Mljet depot).
- The site self-titles "Ljekarna Dubrovnik" (live <title>, 2026-12-12),
  which is also the census owner name and the issue title; no second
  chain name exists on the host, so no chain name is invented.

Store identity: the census lists 7 pharmacy rows, but the census↔store
identity map is not 1:1 verifiable (the census has no Čilipi row and
repeats one Gruška obala address), so no census↔store mapping is
invented. The index publishes exactly SEVEN current store files (store
tokens 002, 004, 007, 009, 010, 011, 012) — one per pharmacy with a
published list — and exactly those are crawled (the Krizevci rule: the
census count is not a download target). File names carry machine-readable
name tokens, not display names, so every store carries the fallback name
"Ljekarna Dubrovnik <token>"; lat/lon stay None (never fabricated, #93).

## Acceptance criteria status (issue #438)

| Criterion | Status |
|---|---|
| New adapter per crawler/store/base.py following istarske.py / cakovec.py | DONE — `crawler/store/dubrovnik.py` |
| Fixture test from the sample | DONE — `tests/test_dubrovnik.py` (39 tests); fixtures are byte-exact copies of the census captures under `tests/fixtures/dubrovnik/` (sample-issue-body.csv sha256 23210825…5052bd; census-verify-head.txt sha256 ee6b8089…890a60); the census directory was not modified |
| Stores geocoded | DEFERRED to #464 (enrichment/stores.csv append; no dubrovnik rows exist and the file is not lane-owned; coordinates never invented per #93) |
| Staging load shows the branches with prices | DEFERRED to #464 (same reason: staging append not lane-owned) |
| Polite (>=1 s/request, robots.txt respected) | DONE — REQUEST_DELAY=2.0, robots gate fail-closed |

## Red → green evidence

- Red (written first, before the adapter existed):
  `evidence/dubrovnik-438/red.log` — `ModuleNotFoundError: No module named
  'crawler.store.dubrovnik'`, "1 error in 0.71s".
- Green (adapter + registration): `evidence/dubrovnik-438/green.log` —
  39 passed.
- Full suite: `evidence/dubrovnik-438/pytest-full.log` (see Check results).

## Mutation matrix (21 mutants, all killed)

Each mutant was applied to the adapter/registration, the targeted test(s)
confirmed to FAIL, then the original bytes restored and the baseline
re-confirmed GREEN. Full log: `evidence/dubrovnik-438/mutation-matrix.txt`
(runner kept beside it: `run_mutation_matrix.py`). Three consecutive runs
all reported 21/21 killed.

| # | Mutant | Caught by |
|---|---|---|
| M1 | keep_row price guard disabled (missing price accepted) | test_keep_row_guard_directly_pins_the_price_gate |
| M1b | keep_row zero-price branch disabled | test_keep_row_guard_directly_pins_the_price_gate |
| M2 | unit_price mapped to another column (bazna_cijena) | test_unit_price_column_is_read_not_fallen_back |
| M3 | host rejection disabled | test_get_index_page_rejects_foreign_hosts_and_traversal |
| M4 | date filter disabled (post-date files accepted) | test_get_index_page_skips_files_published_after_the_date |
| M5 | robots 5xx/429 fail-open | test_robots_5xx_fails_closed |
| M6 | robots 403 dropped from the fail-closed status set | test_robots_403_blocks_the_chain |
| M6b | robots 403 (CrawlerBlocked from base) fail-open | test_robots_base_crawler_blocked_fails_closed |
| M7 | robots network error fail-open | test_robots_network_error_fails_closed |
| M8 | barcode preference: invalid ean exported as-is | test_invalid_ean_barkod_falls_back_to_valid_barkod |
| M9 | USE_CHAIN_ID_FOR_INVALID_GTIN disabled | test_invalid_gtin_replaced_by_chain_code_in_fix |
| M10 | raw traversal check disabled | test_raw_traversal_href_rejected_before_folding |
| M11 | branch download failure swallowed | test_iter_stores_keeps_stores_yielded_before_a_failed_branch |
| M12 | empty store file accepted | test_iter_stores_empty_file_marks_chain_incomplete |
| M13 | index failure swallowed | test_iter_stores_index_failure_blocks |
| M14 | impossible date accepted (month 13) | test_file_pattern_rejects_services_and_foreign_shapes |
| M15 | services (USLUGA) files accepted | test_file_pattern_rejects_services_and_foreign_shapes |
| M16 | registration removed (CRAWLERS entry) | test_dubrovnik_registered_everywhere |
| M17 | same-day time tie-break disabled | test_get_index_page_time_breaks_same_day_tie |
| M18 | store keyed by (OIB, token) instead of token | test_get_index_page_former_oib_file_loses_to_current_oib_same_store |
| M19 | case-insensitive price lookup disabled | test_keep_row_case_insensitive_price_lookup |

First matrix run showed four survivors (M4, M6, M10, M15); the tests were
strengthened (dedicated raw-traversal test, base-CrawlerBlocked robots
test, real USLUGA shape from the live index) and M6's mutant redefined to
the 403-in-status-set guard; all re-verified killed. M4 additionally
flaked once from a stale-`__pycache__` collision between equal-size
mutants; the runner now sets PYTHONDONTWRITEBYTECODE=1 and the M4 mutant
text differs in size — three consecutive runs then reported 21/21.

## Check results (all green)

- `uv run pytest -q -o addopts=` — see evidence/dubrovnik-438/pytest-full.log
  (counts in the Final answer; skips are pre-existing DB-DSN-dependent
  tests, none dubrovnik-related).
- `uv run ruff check` — All checks passed.
- `uv run ruff format --check` — 452 files already formatted.
- `uv run ty check` — All checks passed.

## Measured counts (EXPECTED baseline)

Live full-chain run 2026-12-12 (evidence/dubrovnik-438/scratch_counts_output.txt,
two polite passes through the real adapter — robots gate active, the live
site answers 404 on robots.txt = no rules; REQUEST_DELAY = 2.0 s honoured;
no mocks): 7 stores (002/004/007/009/010/011/012), 39,003 price rows after
(store_id, product_id) dedupe, 11,903 distinct product_id. 4 zero/missing
price rows in stores 007/009/011 dropped by keep_row (39,007 raw data
rows); 0 failed downloads; blocked flag False. EXPECTED registered as
(7, 11_903, 39_003) with the evidence comment in daily.py.

Live captures preserved under `evidence/dubrovnik-438/`: index snapshot
(live-index-snapshot.html, sha256 6015556f…), robots.txt 404 body
(live-robots-404.txt, sha256 45000ca8…). Census captures under
`tests/fixtures/dubrovnik/` are byte-exact copies; the census directory
was not modified.

## Data clearance

public price-list data (NN 132/2026), class public, ruling owner Tomi 11.12
(census request).

## Deferred items

- Store geocoding + staging load: #464 (enrichment/stores.csv append;
  coordinates never invented per #93).
- No other blockers.
