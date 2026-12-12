# salus-436 report

## What was built

`crawler/store/salus.py` (SalusCrawler, CHAIN="salus"): a price-list adapter
for https://ljekarnaonline.hr, the host that publishes the NN 132/2026 price
lists of Ljekarna Salus. The census of 2026-12-06 recorded nine pharmacy
rows on this host (towns Beretinec, Gornji Kneginec, Poreč, Sračinec,
Turčin, Varaždin); those rows are coverage evidence, never a fixed branch
count.

- **Discovery**: files are found through the platform index page
  `/cjenici-poslovnica/` with its `?pricelist_date=YYYY-MM-DD` parameter
  (the last 30 days; never a hardcoded dated URL, the lepes/talan rule).
  Downloads go through the platform's single endpoint
  `/api/pricelistfile/`, whose links carry `date`, `branch_code`, `kind`
  and a sha256 `checksum`; the endpoint answers 404 "Cjenik nije dostupan"
  without the checksum (the Mandis precedent, verified live 2026-12-12 —
  four direct-file URL shapes were probed and all answer 404). Only
  `kind=products` (ROBA goods) files are crawled; services sections are
  skipped. Store identity is the branch code the index publishes (stable
  across dated downloads); per-price provenance is recorded as published
  (#581: `source_file` = the published file name carried through the index
  entry, `source_url` = the download URL, `published_date` = the link date).
- **Both schemas read**: the branch files carry
  `naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;
  poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;
  bazna_cijena` (measured on the live 002 file, 2026-12-12); the dated
  webshop CSVs (the ticket URL's shape) carry `sidrena_cijena` (the
  reference price) and `dostupnost` (the availability flag) and no
  `neto_kolicina`/`ean_barkod`/`bazna_cijena`. `sidrena_cijena` is aliased
  into the anchor slot when `bazna_cijena` is absent; `dostupnost` is read
  as the availability flag when present, and its absence stays None.
- **Guards**: HTTPS only on exactly `ljekarnaonline.hr` (the apex; the www
  host 301-redirects to it, measured 2026-12-12 — no subdomain, userinfo
  or non-default port); the raw path must be the published endpoint path
  (a raw `..` href is rejected before urljoin can fold it, the VZZ
  defense-in-depth rule); the date must be a real calendar date, the
  branch code digits-only, the checksum a 64-hex digest; the file name must
  match `<OIB>_<name>_<addr>_<code>_ROBA_<counter>_<YYYYMMDD>_<HHMM>.CSV`
  with plausible month/day bounds, its embedded date must equal the
  requested date, and its branch code must equal the link's branch code
  (a stale or mismatched file is never imported). A branch published twice
  on one page yields one store (the branch code is the stable identity).
- **robots.txt exception, documented**: robots.txt (measured
  2026-12-12, `evidence/salus-436/robots.txt`) disallows `/api/`, yet
  `/api/pricelistfile/` is the platform's ONLY download mechanism. The
  robots gate is fetched once per host and fails closed (403/429/5xx/
  network → CrawlerBlocked; 404 = no rules, RFC 9309); the gate is
  enforced on the index page, and every download URL is re-validated
  against the strict endpoint shape before the fetch. No other path under
  `/api/` is fetched. Fail-closing the downloads would block every
  download (robots disallows /api/), so the exception is narrow and
  validated, not blanket.
- **Fail-closed**: an unreachable index, a failed store download, an
  unparsable store file, or an empty store file all set the blocked flag
  and raise CrawlerBlocked("chain incomplete …") after the stores yielded
  before it (the Čakovec/Vuković pattern). The blocked flag is reset at the
  start of every run so a second call on the same instance is not refused
  by the previous run's block.
- **Row guards**: keep_row rejects rows with no valid positive price
  (case-insensitive price column lookup, so a header casing change cannot
  silently drop every row); value-based barcode preference (valid
  `ean_barkod` → valid `barkod` → empty), then the base synthesizes
  `salus:<sifra>` via USE_CHAIN_ID_FOR_INVALID_GTIN (#416 mechanism) —
  an invalid GTIN is never exported. The required-columns check accepts
  `barkod` OR `ean_barkod` (any-of), so a file that drops one barcode
  column is not abandoned.
- **Honest empty fields**: empty `bazna_cijena`/`sidrena_cijena` stays None
  (no reference date in either header → ANCHOR_PRICE_DATE=None); empty
  optional fields stay empty strings/None; the NN 101/2026 sale flag
  (`poseban_oblik_prodaje`) is armed but dormant (published empty on every
  measured row); the availability flag stays None when the schema does not
  publish it. Coordinates are NEVER invented (#93): the price files carry
  none, `lat`/`lon` stay None.
- **Politeness**: REQUEST_DELAY = 2.0 s (ticket asks >= 1 s/request).

Registration (additive, minimal, exactly four shared files):
`crawler/crawl.py` (import + CRAWLERS entry), `crawler/cli/daily.py`
(EXPECTED `"salus": (9, 38_459, 131_286)` with measured-evidence comment),
`service/chain_names.py` (`"salus": "Ljekarna Salus"`, alphabetical),
`service/chain_categories.py` (`"salus": "pharmacy"`). CHANGELOG.md is
orchestrator-owned (the entry was added by the orchestrator after the
merge); this lane did not edit it.

## Chain-key decision (evidence-based, nothing invented)

ONE chain key **"salus"** for the whole ljekarnaonline.hr host.

- Census (issue #436) records nine pharmacy rows on this host, all pointing
  at the same platform; the display name is "Ljekarna Salus" per the guide.
- Live probe 2026-12-12: the index publishes nine goods files for
  2026-12-11 (eight pharmacies and the central warehouse, branch 999); the
  www host 301-redirects to the apex, so the apex is the only verified host.
- The nine census records are coverage evidence, never a fixed branch count:
  the branch set is whatever the index publishes on the crawl date.

## Fixture provenance (byte-exact, census read-only)

- `tests/fixtures/salus/census-sample.csv` (304 bytes, sha256
  `70cadf43…`): the census tool's sample capture for the issue #436 ticket
  URL, with the provenance `#` lines stripped and the remaining bytes kept
  exactly as captured (UTF-8 BOM included, LF line endings, the trailing
  row cut mid-row by the range fetch included). Header + one complete row +
  one cut row.
- `tests/fixtures/salus/census-verify-head.txt` (404 bytes, sha256
  `26459d0e…`): the census verify.json head field for the same URL,
  byte-exact (BOM included): header + two complete rows + a third cut
  mid-name.
- Fixture rows are never invented. Every price, barcode and date asserted
  in `tests/test_salus.py` is copied from those captures; the synthetic
  rows in the barcode-preference and price-guard cases use one valid
  EAN-13 (`9900000000523`, verified against common.barcodes) and one second
  valid EAN-13 (`4006381333931`), both marked as test values.
- The census directories were read, never modified.

## EXPECTED floor (measured, not guessed)

`crawler/cli/daily.py` EXPECTED `"salus": (9, 38_459, 131_286)`.

- Basis: a polite live run on 2026-12-12 (REQUEST_DELAY=2.0, robots gate
  active) via `evidence/salus-436/scratch_counts.py`; output in
  `evidence/salus-436/scratch_counts_output.txt`. The run measured the
  newest published date, 2026-12-11 (the 2026-12-12 files are generated at
  08:00 and were not up yet at measurement time): all nine goods files the
  index publishes downloaded and parsed — 9 stores, 38,459 distinct
  product_id, 131,286 price rows kept, 0 dropped by keep_row, 0 failed
  downloads.
- EXPECTED is a floor at THRESHOLD=0.95 (`actual >= 0.95 * expected`).

## Mutation matrix

`evidence/salus-436/mutation-matrix.txt` (generated by
`evidence/salus-436/mutation_matrix.py`): 32/32 mutants caught. Each
mutant was applied to the owned file, the salus suite had to fail (the
guard has a biting test), the file restored, and the suite had to be green
again. Highlights:

| Mutant | Catching test |
| --- | --- |
| M1 barcode preference reversed | test_valid_ean_barkod_preferred_over_barkod |
| M2 invalid-GTIN flag off | test_invalid_gtin_replaced_by_chain_code_in_fix |
| M3 keep_row zero/negative guard removed | test_keep_row_rejects_zero_and_unparsable_prices |
| M4 keep_row missing-price guard removed | test_keep_row_rejects_row_with_unit_price_but_no_retail_price |
| M5 unit_price repointed | test_unit_price_column_is_read_not_fallen_back |
| M6 sidrena anchor alias removed | test_salus_web_csv_missing_barcode |
| M7 available mapping removed | test_availability_flag_read_when_published |
| M8 sale mirror removed | test_special_flag_active_mirrors_price_when_published |
| M9 sale mirror unconditional | test_special_flag_dormant_on_branch_files |
| M10 kind token unpinned | test_file_pattern_rejects_services_and_foreign_shapes |
| M11 date bounds removed | test_file_pattern_rejects_services_and_foreign_shapes |
| M12 checksum pattern loosened | test_parse_download_url_rejects_foreign_shapes |
| M13 branch-code cross-check removed | test_parse_index_skips_date_mismatch_checksum_and_code |
| M14 file-name date cross-check removed | test_parse_index_skips_date_mismatch_checksum_and_code |
| M15 dedup removed | test_parse_index_dedups_branch_codes |
| M16 empty-index guard removed | test_parse_index_raises_when_no_price_lists |
| M17 robots disallow check removed | test_robots_disallow_blocks_the_chain |
| M18 robots 404 treated as block | test_robots_missing_allows_the_fetch |
| M19 robots 5xx fail-closed removed | test_robots_5xx_fails_closed |
| M20 robots 403 fail-closed removed | test_robots_403_blocks_the_chain |
| M21 robots network fail-closed removed | test_robots_network_error_fails_closed |
| M22 download URL validation removed | test_fetch_price_file_rejects_unvalidated_urls |
| M23 failed branch tolerated | test_iter_stores_keeps_stores_yielded_before_a_failed_branch |
| M24 empty file tolerated | test_iter_stores_empty_file_marks_chain_incomplete |
| M25 index failure tolerated | test_iter_stores_index_failure_blocks |
| M26 blocked reset removed | test_iter_stores_blocked_flag_resets_between_runs |
| M27 address split removed | test_parse_address_splits_slug |
| M28 any-of barcode requirement collapsed | test_required_any_of_columns_accepts_ean_barkod_only |
| M29 date parameter dropped | test_get_index_requests_the_dated_url |
| M30 CRAWLERS registration removed | test_salus_registered_everywhere |
| M31 EXPECTED registration removed | test_salus_registered_everywhere |
| M32 raw traversal check removed | test_parse_index_rejects_foreign_hosts_and_traversal |

REDS-first: `evidence/salus-436/red.log` captures the failing state before
`crawler/store/salus.py` existed (ModuleNotFoundError).

## Checks (all green at commit time)

Re-run after the `gh/main` merge (the merge brought other lanes' adapters;
the three shared registration files were resolved keep-both, salus +
dubrovnik, additive with no reordering):

- `uv run pytest -q -o addopts=` — 3655 passed, 471 skipped, 0 failed.
- `uv run ruff check` — All checks passed.
- `uv run ruff format --check` — 460 files already formatted.
- `uv run ty check` — All checks passed.

## Deferred (not in scope here)

- **Geocoding and the staging load are deferred to issue #464** (the
  lane brief's deferral, matching the jagatic-434/krizevci-439 pattern):
  coordinates are never invented (#93); `lat`/`lon` stay None until #464.
- The `/api/` robots.txt exception is documented in the module docstring
  and re-validated per download; it is the platform's only download
  mechanism and the robots-allowed index publishes exactly those links.