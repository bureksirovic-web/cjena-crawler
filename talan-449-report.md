# Report — issue #449: Talan adapter (lane/talan-449)

**Issue:** bureksirovic-web/necesrazbojnice-crawler#449 — new store adapter for
ljekarnatalan.hr (chain "Ljekarne Talan", census: 3 pharmacies, Varaždin + Zagreb).

**Branch:** `lane/talan-449` (base main @ `5127d8fee3cdbd6f0bf6b3a0da2f7b5e3e658e27`).

## What was built

`crawler/store/talan.py` — `TalanCrawler(BaseCrawler)`, `CHAIN = "talan"`,
`BASE_URL = "https://ljekarnatalan.hr"`, `INDEX_URL = "https://ljekarnatalan.hr/Cjenik"`,
`REQUEST_DELAY = 2.0`, `USE_CHAIN_ID_FOR_INVALID_GTIN = True`.

Methods: `get_index(date)`, `get_index_page(html, date)`, `iter_stores(date)`,
`get_all_products(date)`, `keep_row`, `fix_product_data`, plus
`_parse_file_name`, `_is_chain_url`, `_ensure_robots`, `_robots_allow`,
`fetch_text` override (robots gate).

### Price-list parsing

The published CSV header (note the spellings differ from Čakovec's):

```
naziv;sifra;marka;neto_kolicina;mjerna_jedinica;maloprodajna_cijena;poseban_oblik_prodaje;jedinicna_cijena;barkod;ean_barkod;bazna_cijena
```

Maps follow the Čakovec model (cakovec.py:79–159,167–243,285–404 per the guide):
`maloprodajna_cijena` → price, `jedinicna_cijena` → unit_price (row-optional;
base fallback sets unit_price = price), `bazna_cijena` → anchor_price,
`poseban_oblik_prodaje` → on_special (da/ne; "ne" on every captured row; on
sale the price is stored as both regular and special, Čakovec semantics #973/#37/#507).
`barkod`/`ean_barkod` are presence-based fallbacks; both empty on every captured
row, so the synthesized chain code `talan:<sifra>` applies (#416). Rows without a
valid price (zero, empty, malformed — including the capture's truncated final
line) are rejected in `keep_row` before parsing, same rule as Čakovec.
`REQUIRED_COLUMNS`/`OPTIONAL_COLUMNS` mirror the Čakovec pattern.

### Branch identity from the file name

Published file names carry the branch identity:

```
<oib>_<outlet>_<street>_Hr-<zipcode>_<city>_<branch>_ROBA_<seq>_<date>_<time>.csv
22020665555_prodavaonica_Cvjetna_cesta_9_Hr-10000_Zagreb_P-6_ROBA_16_20261211_0745.csv
```

`FILE_PATTERN` parses oib/outlet/street/zipcode/city/branch/seq/date/time; only
`ROBA` (goods) files match, `USLUGE` (services) are skipped. Street and city
underscores join with spaces ("Cvjetna cesta 9"). `store_id` = branch token
("P-6"); city/zipcode/street come from the name. The file name carries no
pharmacy name, so `Store.name` is the chain name "Ljekarne Talan" for every
store (nothing invented per store; the census's Varaždin records have empty
names). Coordinates are never invented (#93): lat/lon stay None.

### Index handling

The captured index page reached only its `<head>`, so the page structure is
unknown. The parser is structure-independent: it scans every `a[href]`, resolves
against the index URL, and requires HTTPS on EXACTLY `ljekarnatalan.hr`
(Čakovec Luna findings, PR #213: foreign hosts, plain HTTP, and subdomains are
rejected — no subdomain verified in real data). Duplicate links collapse.
Per branch the newest file published on or before the requested date wins;
future-dated files are skipped (istarske.py:159–214 pattern). Stores sharing
one address are deduplicated, keeping the newest file — the census records the
Varaždin HQ and the Varaždin pharmacy both at Trg slobode 1 (3 census records,
2 distinct addresses). No recognized link for the date → `ValueError` →
`CrawlerBlocked` (format break, not an empty crawl); a failed branch download
or parse → `CrawlerBlocked` with `blocked` set, stores yielded before it kept
(Čakovec pattern).

### robots.txt + politeness

`fetch_text` is overridden to fetch and cache each host's robots.txt once
before the first request (locator.py:235–293 pattern, adapted to the base
retry machinery): 404/4xx-except-429 → no rules, allow all (logged);
429/5xx/network failure → fail closed (disallow all). A 403 is an upstream
refusal: the base block rule (BLOCKED_STATUS) converts it to
`CrawlerBlocked` before it can surface as an HTTPStatusError in the
robots path, so the explicit 403/429 check there is defence in depth;
either path fails closed. A Disallow rule for the URL stops the chain with
`CrawlerBlocked` + `blocked`. Throttling: `REQUEST_DELAY = 2.0` (≥ 1s as
the issue asks) enforced per host by the base `_throttle`.

### Registrations (additive, minimal)

- `crawler/crawl.py`: one import line + one `CRAWLERS` entry (with comment).
- `crawler/cli/daily.py`: one `EXPECTED["talan"]` entry = `(0, 0, 0)` with a
  comment: the rig cannot resolve the host (no DNS), so no full-chain counts
  could be measured; 0 = not documented, ungated until the first full run
  (#23 convention). `set(EXPECTED) == set(get_chains())` holds (test_daily.py:89).
- `service/chain_names.py`: `"talan": "Ljekarne Talan"`.
- `service/chain_categories.py`: `"talan": "pharmacy"`.

## Data and fixture

- Fixture: `evidence/talan/sample.csv` — byte-for-byte the real capture from
  `/home/tomi/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/verify/samples/ljekarnatalan.hr.txt`
  with the two leading `# index:` / `# file:` comment lines removed (the base
  `read_csv` uses `splitlines()`, which would parse them as data). BOM, CRLF
  endings and the truncated final line are preserved; 2048 bytes, 21 lines
  (header + 20 rows, last row truncated mid-value). Nothing was invented.
- Verified against the capture: 19 priced rows; first row C021757 "A-Derma
  CUTALGAN osvježavajući sprej" price 17.54 = anchor 17.54, flag "ne";
  C003129 repriced 8.69 → 8.81 (anchor/price differ).

## Tests

`tests/test_talan.py` — 22 tests, all network mocked at the adapter boundary
(repo pattern: `monkeypatch.setattr(crawler, "fetch_text", ...)`, cakovec tests):
parse expectations pinned to the real capture; barcode synthesis vs. preserved
valid GTIN; keep_row price rules; file-name parsing (real name + multi-word
street/city); malformed-name skip; newest-on-or-before-date selection; address
deduplication; USLUGE exclusion; HTTPS/exact-host link acceptance (incl.
subdomain rejection); relative-link resolution; iter_stores partial-failure
semantics (blocked flag + CrawlerBlocked + utf-8-sig fetch); robots
disallow/missing/allow plus the two fail-closed guards review flagged
(5xx and 403 on robots.txt both raise CrawlerBlocked); registration
completeness (CRAWLERS, EXPECTED, display names, categories).

RED evidence: `evidence/talan-449/red.log` (HEAD `5127d8f...`,
`ModuleNotFoundError: No module named 'crawler.store.talan'`).
GREEN evidence: `evidence/talan-449/green.log` — rerun 2026-12-12 from this
PR's checkout (exact head + run details in that log): 22/22 talan tests pass;
ruff check, ruff format --check, ty check all pass; full suite
`3237 passed, 471 skipped, 0 failed` (exit 0), after merging gh/main (PR #468,
Zadar adapter). The only environment-dependent
test in the suite (`tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`,
which reads a register outside the repo) passes here and self-skips where that
register is absent — 0 failed either way. History: the first green run (head
`5127d8f`) reported `1 failed, 2897 passed, 470 skipped` with 20 talan tests —
the single failure was that towns test against a since-updated register, not a
Talan failure; the two review-pinned fail-closed guards
(`test_robots_5xx_fails_closed`, `test_robots_403_blocks_the_chain`) and the
403 fix brought the adapter to 22 tests (suite measured 3217 passed / 0 failed
before the merge; 3237 passed / 0 failed after, per the log above).

## Deferred / not done

- `enrichment/stores.csv` append: NOT owned by this lane — DEFERRED (guide).
- Staging load: deferred (no DNS for ljekarnatalan.hr on this rig).
- `EXPECTED["talan"]` counts: ungated `(0, 0, 0)` until a full run can measure
  them (comment in daily.py states why).
- robots.txt handling is implemented in the adapter (base has no robots
  support); a shared base mechanism could be extracted later.

## Blockers

None for the code. Live verification against ljekarnatalan.hr is impossible on
this rig (no DNS); the index page body beyond its `<head>` was never captured,
so `get_index_page`'s anchor scan is a best-effort structure-independent
implementation — the first live run must confirm it finds the branch links.