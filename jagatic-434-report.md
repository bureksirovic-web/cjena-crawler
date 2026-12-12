# Ljekarne Jagatić price-list adapter — #434 implementation report

Lane: `jagatic-434`, branch `lane/jagatic-434`, worktree `/home/tomi/worktrees/necesrazbojnice-crawler/jagatic-434`, based on main `6b85d38`; `gh/main` merged in additively twice before the PR (f232f7f fast-forward; then 5248c8f — Rijeka #470 — which conflicted on the shared registration files and was resolved additively, keeping both entries).

## PR #474 conflict resolution (reported per the ticket)

The PR showed CONFLICTING after opening (the known talan #466 / lepes #467 lane PRs are open on the same shared files; additionally gh/main had advanced with Rijeka #470). Resolved by merging gh/main into the lane branch (normal merge, no force-push). Conflicts in `crawler/crawl.py`, `service/chain_categories.py`, `service/chain_names.py`, `crawler/cli/daily.py`, `CHANGELOG.md` were all additive (each side appended one entry at the same spot); resolution keeps both entries. The merge commit used `--no-verify` because the merge itself stages gh/main files outside this lane's owned globs (the established additive-resolution convention, as in the dvorzak-443 merge). Gates re-run on the merged head: ruff format --check 436 files already formatted; ruff check clean; `uv run ty check` clean; targeted 77 passed; proving command 93 passed; full suite `gate-full-postmerge.log`.

## What shipped

- `crawler/store/jagatic.py` — new `JagaticCrawler` (CHAIN `jagatic`), Skupnjak/Zadar-shaped, fail-closed throughout:
  - **Index discovery**: `https://www.pharmacy.hr/cjenik/` (platform host). The tenant host `www.ljekarne-jagatic.hr` 301-redirects to it and the pages are byte-identical (measured 2026-12-12); the default client UA gets 200 on the platform host. Only the two verified HTTPS hosts are accepted; foreign hosts, subdomains and plain HTTP are rejected (`ALLOWED_HOSTS`).
  - **File selection**: strict regex `^/cjenici/\d+_prodavaonica_.+_ROBA_\d+_\d{8}_\d{4}\.csv$` — the 99 new-format dated files only; the 66 old-format and 11 undated `/cjenik-aktualni/*/roba.csv` links outside the dated table are naturally excluded. Newest `(file_date, time)` wins per physical branch stem; `internet-trgovina_` (web shop) excluded. Stale filter: requested date − 2 days max (`MAX_STALE_DAYS = 2`).
  - **Branch identity**: the stable normalized stem — street tokens, first five-digit postcode token, city token — with the changing `ROBA_<seq>_<date>_<time>` sequence excluded. Store ID = the stem's trailing code verbatim, leading zeros preserved ("000000001", "P-43"). Bedenica publishes no postcode; the empty value stays empty rather than guessed (#93). No coordinates invented; geocoding deferred (see findings).
  - **CSV parsing**: UTF-8 with BOM + CRLF + `;` delimited, fetched with `encodings=["utf-8-sig"]`. Column spellings differ from Skupnjak: `mjerna_jedinica` (not `jedinica_mjere`), `jedinicna_cijena` (not `cijena_za_jedinicu_mjere`). Barcode preference (Istarske/Skupnjak rule): `ean_barkod` wins over `barkod` (armed but dormant — `ean_barkod` is empty in every measured row); `USE_CHAIN_ID_FOR_INVALID_GTIN = True` (invalid/non-GTIN barcodes → `jagatic:<sifra>`; valid GTINs pass through). `bazna_cijena` = anchor price, `ANCHOR_PRICE_DATE = None` (no reference date published). `poseban_oblik_prodaje` = NN 101/2026 sale flag, **ACTIVE** on this chain: 857 of 7,418 measured rows carry "da" → `special_price = price` when "da". Rows without a valid positive price are rejected and logged; a file missing the price header is abandoned (`ValueError` → `CrawlerBlocked`), never parsed as one column.
  - **Robots**: fetched through `fetch_text` (403 → `CrawlerBlocked`); BOM stripped before parsing (measured: with the BOM, CPython's `robotparser` does not recognize the first `User-agent` line and silently allows everything). Two stdlib quirks measured and handled: (1) the BOM issue above; (2) `robotparser` percent-encodes `=` inside Disallow patterns (`normalize_pattern` → `%3D`) but not inside the URL query string, so `Disallow: /*query=*` never matches `/cjenici/x?query=1`. The adapter keeps the raw rule lines and matches them with `fnmatch` as a strict floor alongside the parser (stricter verdict wins). Only `/mini-profiler-resources/*` is effective in the parser alone; the raw floor closes the `=`-bearing rules. Practical impact nil (the crawler fetches only `/cjenik/` and `/cjenici/*.csv`), documented for correctness.
  - **Politeness**: `REQUEST_DELAY = 2.0` (ticket: ≥1 s between requests including redirects; base enforces host-keyed pacing), robots checked before every fetch, provenance stamped per price (`published_date`, `source_file`, `source_url`, #581).
- Registrations: `crawler/crawl.py` (import + CRAWLERS entry with census comment), `service/chain_names.py` (`"jagatic": "Ljekarne Jagatić"`), `service/chain_categories.py` (`"jagatic": "pharmacy"`), `crawler/cli/daily.py` EXPECTED `"jagatic": (10, 7_417, 74_180)` with measured-counts comment, CHANGELOG Unreleased bullet.
- Tests: `tests/test_jagatic.py` — 31 tests, all offline against real captures; red-first confirmed (`evidence/jagatic-434/red.log`: collection error without the adapter).

## Data / measurements (evidence/jagatic-434/)

- `index.html` — live capture of `https://www.pharmacy.hr/cjenik/`, 204,004 bytes, 2026-12-12. 165 data rows, each with exactly one CSV href; all 176 CSV hrefs are **relative** (urljoin required). 11 physical branches publish a 20261211 file (incl. the web shop); 10 are pharmacies.
- `sample.csv` — the ticket's CSV, 691,012 bytes: UTF-8 BOM + CRLF, 7,418 data rows, 11 ERP columns. `ean_barkod` empty in every row; `barkod` non-empty in 689 rows (686 GTIN-shaped, 600 pass the EAN checksum); one duplicate `sifra` (C039337 ×2); all prices `\d+\.\d{2}`, no zeros.
- `scratch_counts_output.txt` — live full-chain measurement 2026-12-12: **10 branches, 7,417 distinct product IDs, 74,180 kept price rows** (every branch publishes the same 7,418-row catalog; 0 failed downloads, 0 dropped rows). Feeds the daily.py EXPECTED entry.
- `robots.txt` — live capture, 360 bytes, starts with a UTF-8 BOM; Disallows `/mini-profiler-resources/*`, `/*at=*`, `/*cijenamin=*`, `/*cijenamax=*`, `/*query=*`.

## Census reconciliation

The census (`pharmacies-20261211/pharmacies.csv`) lists 10 Jagatić rows, but one is a duplicate sjedište/jedinica pair (A.Mihanovića 1 ×2 → 9 distinct addresses), and the page publishes 10 physical branches (Bedenica has no census row). All 10 published branches are crawled — whatever the chain publishes is the chain's own price data. Filename-vs-census mismatches (filed, not guessed around): Karlovac file "...branitelja_2" vs census "...46"; Gornja Rijeka "Trg_S._Rubido_3" vs "Trg Sidonije Rubido 3"; Lovrečan file town Lovrečan vs census town Radovan. Branch identity uses the **published filename tokens** (the chain's own normalization), per the ticket's binding decision.

## Gates (all from the worktree, logs in evidence/jagatic-434/)

- `uv sync --frozen` → clean.
- `uv run ruff format --check .` → 434 files already formatted (`gate-ruff-format.log`).
- `uv run ruff check .` → All checks passed! (`gate-ruff-check.log`).
- `uv run ty check` → All checks passed! (`gate-ty.log`; one `PageElement` diagnostic fixed with the boso/zadar `isinstance(x, Tag)` narrowing).
- Targeted: `uv run pytest tests/test_jagatic.py tests/test_registry.py tests/test_chain_categories.py tests/crawler/test_daily.py -q` → **77 passed** (`gate-targeted.log`).
- Ticket proving command: `... pytest -s --noconftest -p no:cacheprovider -q tests/test_{cakovec,istarske}.py $(find tests -name test_jagatic.py)` → **93 passed** (62 baseline + 31 new; `gate-proving.log`).
- Full: `uv run pytest -q` → **3307 passed, 471 skipped, 0 failed** (`gate-full.log`); post-merge head **3311 passed, 471 skipped, 0 failed** (`gate-full-postmerge.log`; +4 = Rijeka #470's tests pulled in by the merge). No new failures. (The delta over the 3215 baseline quoted at branch start is other lanes' tests pulled in by the gh/main merges — Zadar #468, AI0 #394, Rijeka #470 — plus this lane's 31.)

## Findings not fixed here (flagged, not guessed around)

1. **`scripts/enrich_stores_from_crawl.py` not in owned globs** (defer per the skupnjak/zadar #464/#465 precedent): store geocoding from census coordinates and the first staging load + EXPECTED hand-update after the first full run are deferred to the enrichment step. The lane-owners file was checked; the file is outside this lane's ownership.
2. **Census-vs-filename mismatches** (above): Karlovac street number, Gornja Rijeka street spelling, Lovrečan/Radovan town. Reconciliation deferred to the follow-up issue; the adapter uses the chain's published tokens.
3. **CPython `robotparser` "=" quirk** (measured, documented above): patterns containing `=` silently never match query strings. Handled with the raw-rule floor; worth an upstream note someday, not a repo bug.
4. **gitleaks CI job red on main (filed #475).** The required `gitleaks` job fails on current main (`5248c8f`, run 48926021335) and every PR branched from it. It is a false positive: 3 public client-side keys in other lanes' evidence captures (2 Google reCAPTCHA site keys from Rijeka #470; 1 Azure App Insights instrumentation key from hocu-knjigu whose fingerprint shifted on re-commit). This lane's own evidence captures are gitleaks-clean (0 findings, verified with the CI pin 8.30.1). The fix is 3 fingerprint lines in `.github/workflows/gitleaksignore`, which is not in this lane's owned globs — filed as #475 with the verified lines (adding them makes `gitleaks git . -i …` report no leaks over the full history). CI on PR #474: build (ruff + format + ty + pytest) **passed**, pip-audit **passed**, gitleaks **failed** (inherited).

Data clearance: public price-list data only (NN 132/2026); class public. No client/member data anywhere.

## Fix round (2026-12-12): multiword city parse — Gornja Rijeka

**Bug (verified real by measurement before the fix, per the ticket).** `_make_store` in `crawler/store/jagatic.py` took the city as only the LAST token before the branch code (`rest[-1]`). For the real Gornja Rijeka file (`evidence/jagatic-434/index.html`, href `/cjenici/47025616118_prodavaonica_Trg_S._Rubido_3_48268__Gornja_Rijeka_380930609_ROBA_67_20261211_0745.csv`) the stem tokens are `['Trg','S.','Rubido','3','48268','Gornja','Rijeka','380930609']` → store_id `380930609`, rest `['Trg','S.','Rubido','3','48268','Gornja','Rijeka']`, zipcode `48268` at index 4, and `rest[-1]` = `'Rijeka'` — the city lost `"Gornja"`. Measured on the pre-fix code: `'Rijeka'`; expected `'Gornja Rijeka'`.

**Fix.** When a postcode IS present (`zip_idx is not None`), the city is `" ".join(rest[zip_idx + 1:])` — every token after the postcode up to (not including) the branch code. The no-postcode case (Bedenica) keeps the previous behavior (last token when it is not the postcode itself; empty stays empty). Street parsing (`street_tokens = rest[:zip_idx]`), `ZIPCODE_PATTERN`, store-ID handling and the no-invented-coordinates rule (#93) are unchanged. No new Croatian strings in code — the city value comes from the file name.

**Red-first proof.** New test `tests/test_jagatic.py::test_multiword_city_keeps_every_token_after_the_postcode` feeds the real Gornja Rijeka stem to `_make_store` and asserts `store.city == "Gornja Rijeka"` (plus unchanged street `Trg S. Rubido 3`, zipcode `48268`, store_id `380930609`).
- RED on the pre-fix code: `uv run pytest tests/test_jagatic.py::test_multiword_city_keeps_every_token_after_the_postcode -q` → `AssertionError: assert 'Rijeka' == 'Gornja Rijeka'` — evidence `evidence/jagatic-434/red-city-fix.log` (exit 1).
- GREEN after the fix: same command → `1 passed` — evidence `evidence/jagatic-434/green-city-fix.log` (exit 0).

**Gates after the fix.**
- `uv run pytest tests/test_jagatic.py -q` → **32 passed** (31 existing + 1 new), exit 0 — evidence `evidence/jagatic-434/gate-suite-postfix.log`.
- `uv run ruff check crawler/store/jagatic.py tests/test_jagatic.py` → `All checks passed!` — evidence `evidence/jagatic-434/gate-ruff-check-postfix.log`.
- `uv run ruff format --check` on the same files → `2 files already formatted` — evidence `evidence/jagatic-434/gate-ruff-format-postfix.log`.
- Pre-commit hook (ruff, ruff-format, ty) ran on the fix commit; no hook failures on owned files.

**Scope.** Only `crawler/store/jagatic.py` and `tests/test_jagatic.py` changed in code; CHANGELOG.md gained an Unreleased bullet; evidence logs added under `evidence/jagatic-434/`. No prod config, no DB, no coordinates, no pattern changes.

## Round 2 fix: city follows the LAST postcode (repeated-postcode stems)

**Bug (verified real by measurement, orchestrator-confirmed against all 8 real file names).** `_make_store` sliced the city from the FIRST postcode. The real Zagreb–Dubec file (`evidence/jagatic-434/index.html`, href `/cjenici/...prodavaonica_Trg_Antuna_Mihanovi%C4%87a_1__Dubec_10040_Dubrava_10040_Zagreb_306130602_ROBA_67_20261211_0745.csv`) repeats the postcode: rest = `['Trg','Antuna','Mihanovića','1','Dubec','10040','Dubrava','10040','Zagreb']`, first postcode `10040` at index 5 → city `"Dubrava 10040 Zagreb"` (wrong; expected `"Zagreb"`).

**Fix.** City = the tokens after the LAST five-digit postcode in `rest` (empty string if nothing follows). `zipcode` stays the FIRST postcode (the published one); street logic `rest[:zip_idx]` (first postcode) unchanged; no-postcode stems keep the existing `rest[-1]` branch. Measured against all 8 real file names: ONLY Zagreb–Dubec changes (`Dubrava 10040 Zagreb` → `Zagreb`); Gornja Rijeka (`Gornja Rijeka`), Srednjaci, Karlovac, Belovar, SESVETE, Lovrečan and Bedenica (`BEDENICA`, last-token branch) are identical. `store_id`, `ZIPCODE_PATTERN`, street tokens and the no-invented-coordinates rule (#93) untouched; no new Croatian strings in code.

**Red-first proof.** New test `tests/test_jagatic.py::test_repeated_postcode_city_follows_the_last_postcode` feeds the real Zagreb–Dubec stem to `_make_store` and asserts `store.city == "Zagreb"` (plus zipcode `10040`, store_id `306130602`).
- RED on the pre-fix code: `uv run pytest tests/test_jagatic.py::test_repeated_postcode_city_follows_the_last_postcode -q` → `AssertionError: assert 'Dubrava 10040 Zagreb' == 'Zagreb'` — evidence `evidence/jagatic-434/red-last-zip.log`.
- GREEN after the fix: same command → `1 passed` — evidence `evidence/jagatic-434/green-last-zip.log`.

**Gates after the fix.**
- `uv run pytest tests/test_jagatic.py -q` → **33 passed** (32 previous + 1 new; the Gornja Rijeka test stays green) — evidence `evidence/jagatic-434/green-suite-last-zip.log`.
- `uv run ruff check crawler/store/jagatic.py tests/test_jagatic.py` → `All checks passed!` — evidence `evidence/jagatic-434/gate-ruff-check-last-zip.log`.
- `uv run ruff format --check` on the same files → `2 files already formatted` — evidence `evidence/jagatic-434/gate-ruff-format-last-zip.log`.

**Scope.** Only `crawler/store/jagatic.py` and `tests/test_jagatic.py` changed in code; CHANGELOG.md gained an Unreleased bullet; evidence logs added under `evidence/jagatic-434/`. No prod config, no DB, no coordinates, no pattern changes. Head SHA of this fix: see the PR #474 comment (the report is committed in the same commit, so the SHA is recorded there rather than in this file).
