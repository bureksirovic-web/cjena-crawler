# Report — issue #451: Ljekarne Sv. Kuzma i Damjan (Aromatica) adapter (lane/aromatica)

**Issue:** bureksirovic-web/necesrazbojnice-crawler#451 — new pharmacy store
adapter for aromatica.hr (chain "Ljekarne Sv. Kuzma i Damjan"; the live site
publishes its price lists as "Aromatica" web-shop files).

**Branch:** `lane/aromatica` (created from main @ `afda07a9`; rebased onto
gh/main @ `24a58916` — Ljekarna Dubrovnik #438 and Ljekarna Marušić #447
merged mid-lane, touching the same registration files; the 5 conflicts were
resolved keeping both sides' entries, the krapina #441 precedent. Main
advanced once more mid-lane to `961c583c` — Ljekarna Šibenik #435/#493 — so
the branch was merged with gh/main (merge commit `f85324f9`; only CHANGELOG.md
conflicted, resolved keeping both sides' entries newest-first; the Šibenik
files came in byte-identical to main, verified by `git diff gh/main` showing
only this lane's 11 owned files). Main advanced twice more mid-lane:
`4844099f` — Ljekarna Salus #436/#499 — merged as `7487d3d9` (only
CHANGELOG.md conflicted, resolved keeping both sides' entries), then
`4752ea25` — a Salus gitleaks CI re-pin — merged as `83c78ab` with no
conflicts. Head after the final merge: `83c78ab`. The branch merges cleanly;
fast-forward pushes, no force; PR opened from this branch with
"Fixes bureksirovic-web/necesrazbojnice-crawler#451").

## What was built

`crawler/store/aromatica.py` — `AromaticaCrawler(BaseCrawler)`,
`CHAIN = "aromatica"`, `BASE_URL = "https://www.aromatica.hr"`,
`INDEX_URL = "https://www.aromatica.hr/objava-cjenika/"`,
`REQUEST_DELAY = 2.0` (ticket asks >= 1.0 s),
`USE_CHAIN_ID_FOR_INVALID_GTIN = True`, descriptive User-Agent
(`cjena-hr-crawler/1.0 (+https://github.com/bureksirovic-web/necesrazbojnice-crawler; pharmacy price-list research, issue #451)`).

Methods: `get_index(date)`, `get_index_page(html, date)`, `iter_stores(date)`,
`keep_row`, `parse_csv_row`, plus `_is_chain_url`, `_ensure_robots`,
`_robots_allow`, `fetch_text` override (robots gate), following the
established pattern of `crawler/store/krapina.py` (closest precedent:
semicolon-CSV pharmacy adapter with the same fail-closed robots gate) and
`crawler/store/istarske.py` (dated-link selection); helpers from
`crawler/store/base.py`.

### Price-list parsing

The published CSV header (measured byte-for-byte on the census capture and
re-verified against the live file 2026-12-12; UTF-8 WITH BOM, CRLF, `;`
delimited, comma decimal prices):

```
id;vrsta;naziv;sku;marka;url;jedinica_mjere;cijena_jedinice_mjere;
maloprodajna_cijena;naziv_posebnog_oblika;sidrena_cijena;sidrena_datum;
barkod;dostupnost
```

`maloprodajna_cijena` → price; `cijena_jedinice_mjere` → unit_price (empty
on every measured row; the base falls it back to the retail price — no value
invented); `sidrena_cijena` → anchor_price (NN 132/2026 anchor, published on
every measured row) with its reference date in `sidrena_datum` (all rows
"2.5.2025." → normalized to "2025-05-02" by the base `parse_anchor_date`).
The header states no date of its own, so `ANCHOR_PRICE_DATE = None` and the
per-row date wins. `dostupnost` → available (dostupno/nedostupno; feeds
#509; unknown token → None, absence never read as "unavailable").
`naziv_posebnog_oblika` → special_sale_type (NN 101/2026 sale name; empty on
every measured row → stays None: no promotion; sale semantics armed but
dormant). `sku` → product_id (binding decision); `barkod` → barcode,
published empty on every measured row, so rows synthesize `aromatica:<sku>`
through `USE_CHAIN_ID_FOR_INVALID_GTIN` (#416 mechanism; a valid GTIN that
ever appears in `barkod` is preserved as-is). `id`/`vrsta`/`url` are
metadata the schema does not need; `marka`, `jedinica_mjere` published empty.

Rows with a price of 0 or below are skipped in `keep_row` (not for sale; the
Skupnjak pattern — none appear in the measured file, but the guard keeps a
future 0 from logging a warning per row). A missing or malformed price is
rejected there too (the Talan pattern; the price value is logged with
quotes), so no product is ever emitted without a valid price. Rows with an
empty `sku` are rejected by the base (required FIELD_MAP →
"Missing required field: product_id"): 11 of the 299 measured rows publish
no sku (gift-set rows) and are dropped, leaving 288 products (all skus
distinct). A file missing a required column is abandoned (ValueError from
`check_columns`).

### Index discovery (never the hardcoded dated sample)

Files are discovered through the `objava-cjenika` index page: every link
points at the site root with the file name percent-encoded in the
`sidrena_cijena_arhiva_name` query parameter
(`parse_qs` decodes %20 and "+"). File names must match
`webshop_<address>_<NN>_<seq>_<DD.MM.YYYY>_<HH:MM>.csv`; per publication
identity (branch token + unit number, the daily sequence number excluded so
a republication does not create a second store) the newest file published on
or before the wanted date wins; future-dated files are skipped; duplicate
links are deduplicated. A link whose date digits are not a real calendar
date (month 13) is skipped with a warning (the Lepes Luna finding, PR #467):
one bad link does not mark the chain incomplete while valid files remain.
The date and time come from the file name and are recorded per price (#581),
never guessed (`published_date`, `source_file`, `source_url` per item).

### Link validation (fail closed)

Only HTTPS on EXACTLY `www.aromatica.hr`, no userinfo, no non-default port
(`:443` is the default HTTPS port and stays accepted), and no path traversal
(a `..` segment in the raw href, percent-decoding included, and defence in
depth inside the decoded file name) is fetched; everything else is skipped
(the Čakovec/Talan rule, PR #213/#466 findings).

### robots.txt + politeness

`fetch_text` checks the host's robots.txt once before the first request
(RFC 9309): a disallowed URL raises `CrawlerBlocked`; a 404 robots.txt means
"no rules" (allow all, logged); 403, 429, 5xx and network errors fail closed
(disallow all for the run); a BOM on robots.txt is stripped (the Jagatić
lesson). `REQUEST_DELAY = 2.0` s between requests to the host. The live
robots.txt (probed once, 2026-12-12, descriptive UA) is a Yoast block with
an empty Disallow plus four Disallow rules (wc-logs, transient files,
woocommerce uploads, wp-admin) — verified to allow the index and the file
URLs.

### Fail-closed conventions

An index with no recognized price lists, a file that fails to download, or a
file that fails to parse marks the chain incomplete: the blocked flag plus
`CrawlerBlocked`, the Čakovec/Skupnjak pattern. Stores yielded before a
failure are kept by `crawl_chain`. `CrawlerBlocked` is propagated, never
swallowed per store.

## Coverage decision (parent ruling, 2026-12-12)

Physical-branch coverage is PRIMARY; webshop-only coverage is acceptable AS
A FALLBACK, marked as webshop coverage (not a fabricated physical branch).
The live index (probed 2026-12-12) publishes exactly ONE price list per day
— the webshop file
`webshop_Samoborska cesta 145 10000 Zagreb_001_<NN>_<seq>_<date>_00:05.csv`
(newest seq 39 dated 12.12.2026; 30 links, all the same branch) — and no
physical-branch files. The fallback therefore applies: the store is marked
`store_type="webshop"` (the Bauhaus/Centar tehnike/Auto Hrvatska pattern) so
census and UI can distinguish it from a physical branch. The Samoborska
cesta address in the file name is the webshop's registered address, NOT a
census-confirmed pharmacy: no Samoborska-cesta physical branch is invented,
no coordinate is invented (#93: lat/lon stay None), and geocoding is deferred
to #464 (only census-confirmed physical addresses are ever geocoded).
Luna FIX (PR #501): the registered address itself IS recorded — street,
postal code and city are parsed from the file name as published
("Samoborska cesta 145", "10000", "Zagreb") so the webshop prices carry a
usable location; `store_type="webshop"` keeps it from being presented as a
physical pharmacy.

## Census discrepancy (recorded, not resolved)

The issue body and `price_list_sources.csv` (line 24) say "3" pharmacies,
but `pharmacies-20261211/pharmacies.csv` (lines 954–957) carries 4 rows for
owner "Ljekarne Sv. Kuzma i Damjan": Kaptol 10 (sjedište/HQ, 10001 Zagreb),
Vlaška 31 (10000 Zagreb, name "Aromatica", OIB n12588128396), Obala kneza
Branimira 2d (23000 Zadar), Trnjanska cesta 63 (10000 Zagreb, name
"Farmacia", OIB n2486051487, crawler_module=farmacia,
price_list_status=crawler_module_no_prices). The parent ruling lists the
same 4 addresses. None of the four is among the published file names.
Reported, not guessed: the adapter does not map the census rows onto the
webshop store.

## Acceptance criteria status (issue #451)

1. **New adapter per crawler/store/base.py following the established
   pharmacy pattern** — DONE. `crawler/store/aromatica.py`, red→green tests.
2. **Fixture test from the sample** — DONE. `tests/test_aromatica.py` parses
   the REAL census capture rows (`evidence/aromatica/sample.csv`: BOM +
   header + first three data rows verbatim, 14 columns). Fixture rows are
   never invented: every price, date and availability asserted in the tests
   is an immutable copy of a captured sample row (10,90 / 9,80 / 9,80;
   anchors 10,90 / 9,80 / 9,60; dostupno / nedostupno / dostupno; all
   anchor dates "2.5.2025."). Synthetic guard rows (clearly marked in the
   test file) exist only to pin the guards; they are schema-level
   scaffolding, not published data.
3. **Stores geocoded** — DEFERRED to tracker issue #464 (sibling precedent:
   krizevci #439/#487 and krapina #441/#488 merged with the same deferral).
   The published file name carries no census-confirmed address; lat/lon stay
   None and no coordinate is ever invented (#93). The registered address from
   the file name (street/postal code/city) is recorded as published (Luna FIX,
   PR #501), which is not a coordinate. Address mapping belongs to
   enrichment/stores.csv via `get_mapped_store`, which is where #464 will
   add the rows.
4. **Staging load shows the branches with prices** — DEFERRED to #464 (same
   reason; no live staging-DB work in this lane).
5. **Polite (>= 1 s/request, robots.txt respected)** — DONE.
   `REQUEST_DELAY = 2.0`; robots.txt gate fail-closed (403/429/5xx/network →
   `CrawlerBlocked` via the base-class contract; 404 = no rules); descriptive
   User-Agent; minimal live probing (one robots.txt, one index page, one
   file — all 2026-12-12).
6. **EXPECTED floor in crawler/cli/daily.py** — DONE as a documented LOWER
   BOUND: `"aromatica": (1, 288, 288)` (1 store, 288 products, 288 prices),
   measured on the live file of 2026-12-12 (299 rows, every row priced; 11
   rows publish no sku and are dropped by the required product_id). Hand-
   update after the first full run (#23, #643 pattern); the comment in
   daily.py records the derivation.

## Red→green evidence

- Red (before the adapter existed): `evidence/aromatica/red-first.txt` —
  `ModuleNotFoundError: No module named 'crawler.store.aromatica'`
  (collection error; exit 1).
- Green: proving command `uv run --frozen pytest -q tests/test_aromatica.py
  tests/test_pharmacy_barcodes_416.py` → **37 passed** (35 aromatica + 2
  pharmacy_barcodes_416); output captured in `evidence/aromatica/green.txt`.
  The first post-implementation run had 5 failures (2 missing
  `USE_CHAIN_ID_FOR_INVALID_GTIN`, 3 registration KeyErrors) — all fixed
  before the captured green run; the proving command was re-run after
  `ruff format` (whitespace-only) and stayed green.
- Full suite: `uv run --frozen pytest -q` → **3643 passed, 471 skipped,
  0 failed** (335 s) on the rebased tree; the reconciliation is exact: the
  pre-rebase baseline on `afda07a9` was 3542 passed, main added dubrovnik
  (39 tests, #438) and marusic (27 tests, #447) mid-lane, and this lane
  adds 35 — 3542 + 39 + 27 + 35 = 3643. The pre-rebase run on the same tree
  (before the rebase) was 3577 passed, 471 skipped — the same 3542 + 35
  reconciliation. After the second main sync (Šibenik merge `f85324f9`) the
  full suite was re-run: **3677 passed, 471 skipped, 0 failed** (339 s) =
  3643 + Šibenik's 34 tests (#435). After the third sync (Salus merge
  `7487d3d9` + gitleaks re-pin `83c78ab`) the full suite was re-run again:
  **3724 passed, 471 skipped, 0 failed** (355 s) = 3677 + Salus's 47 tests
  (#436). Unrelated failures: none.

## Checks (all green before commit)

- `uv sync --frozen` — OK.
- Full suite — 3577 passed, 471 skipped, 0 failed (re-run on the final
  formatted tree; the first run on the pre-format tree gave the same count).
- `uv run ruff check` (owned files) — All checks passed.
- `uv run ruff format --check` (owned files) — already formatted (the two
  new files were reformatted by `ruff format` and re-verified; whitespace-
  only).
- `uv run ty check` (owned files) — All checks passed.

## Registration (additive, minimal)

- `crawler/crawl.py` — import + `CRAWLERS` entry (appended after Krizevci).
- `crawler/cli/daily.py` — `EXPECTED["aromatica"]` (appended after
  krizevci) as a documented lower bound.
- `service/chain_names.py` — `"aromatica": "Ljekarne Sv. Kuzma i Damjan"`
  (Croatian display name; the only Croatian text besides fixture data).
- `service/chain_categories.py` — `"aromatica": "pharmacy"`.
- `CHANGELOG.md` — Unreleased entry (English), noting the #464 deferral.

No existing lines reformatted or reordered (diff is additions only).

## Data clearance

Public price-list data (NN 132/2026), class public. No client/member/
price-sensitive numbers beyond the publicly published price lists. The
census directory (~/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/)
was read only, never modified; the fixture rows are copied verbatim to
`evidence/aromatica/sample.csv`. No secrets, no staging DSN printed.

## Blockers / notes

- None for the adapter itself. The two deferred acceptance criteria
  ("stores geocoded", "staging load") are #464's, per the issue
  instructions; they are NOT implemented here.
- The census lists 4 pharmacy rows while the issue body says "3"; recorded
  above, not resolved.
- The live index publishes no physical-branch files; the store is marked
  webshop coverage per the parent ruling, not a fabricated physical branch.
- `gh issue close` NOT run; the PR is opened from this branch (Fixes
  bureksirovic-web/necesrazbojnice-crawler#451).