# adapter-intersport-543 report — Intersport price-list adapter

Issue: bureksirovic-web/cjena-hr#543. Lane: `adapter-intersport-543`, branch
`lane/adapter-intersport-543`, worktree
`/home/tomi/worktrees/cjena-crawler/adapter-intersport-543`.
Date: 2026-12-07/08 (Europe/Zagreb).

## Verdict

DONE — published file verified, adapter implemented, tests green on 2 real
sample files, scratch-DB import proven with row counts recorded. Not
registered in `crawler/crawl.py` (registry lane owns that file; acceptance
criterion 5 honored — no edit of `crawler/crawl.py`,
`service/chain_names.py` or `service/chain_categories.py`).

## 1. URL verification (step 1)

Pre-verified source (research-retail-verify-20261207, verdicts.md #5):
`https://www.intersport.hr/media/pricelist/hr_hr/<YYYY-MM-DD>/…csv` — FOUND,
files ungated (direct curl 206), the `/cjenici` SPA page is Turnstile-gated
but the files are not.

Re-verified 2026-12-08 00:10–00:15 CET:

- The SPA's own file-list endpoint answers a plain POST with HTTP 200:
  `POST https://www.intersport.hr/api/intersport/shared/Api/fetchPriceLists`
  with body `{}` → 506,655 bytes of JSON: 31 days × 44 files (43 PRODAVAONICA
  + 1 WEBTRGOVINA per day), each entry with `fileName`, `url`,
  `fileSizeBytes`, `isWebshop` and a per-store `label` (e.g.
  "INTERSPORT ARENA ZAGREB, Vice Vukova 6, 10000 Zagreb"). No challenge, no
  parameters required. Evidence:
  `evidence/adapter-intersport-543/api-response-2026-12-07.json`.
- Direct file download (no challenge): the 2026-12-07 webshop file
  `WEBTRGOVINA_11421_WEB_LJUBLJANSKA_AVENIJA_2B_10020_ZAGREB_3183_07122026_0640.csv`
  → HTTP 200, 4,349,654 bytes, `content-type: text/csv; charset=UTF-8`,
  UTF-8 with BOM, ";" delimiter, LF endings, comma decimals. The store file
  `PRODAVAONICA_11373_ZAGREB_4_ARENA_VICE_VUKOVA_6_10000_ZAGREB_3179_07122026_0637.csv`
  → HTTP 200, 4,525,088 bytes.
- URL did not move; the directory path `…/2026-12-08/` 404s until the day's
  files are published (~06:30 daily), as expected.

## 2. CSV structure (derived from the real files, not guessed)

10 columns, NN 101/2026 schema:

| Column | Maps to | Measured (2026-12-07 webshop / store) |
|---|---|---|
| NAZIV PROIZVODA | product | all rows |
| ŠIFRA PROIZVODA | product_id | all rows |
| MARKA PROIZVODA | brand | all rows |
| JEDINICA MJERE | unit | all rows (KOM) |
| CIJENA ZA JEDINICU MJERE | unit_price | empty on 44,827/44,844 and 46,007/46,028 rows → fallback unit_price = price |
| MPC ZA VRIJEME POSEBNOG OBLIKA PRODAJE | price | all rows except 10 webshop rows with no price at all (dropped by keep_row) and 1 store row with price "0" (dropped) |
| NAZIV POSEBNOG OBLIKA | special_sale_type | "Akcija" on 21,445/44,844 and 21,941/46,028 rows; empty elsewhere |
| SIDRENA CIJENA | anchor_price | empty on 10/2 rows; on sale rows it is the pre-sale price (e.g. 8.99 vs 5.39) |
| BARKOD | barcode | all rows, 13 digits |
| DOSTUPNOST | available | "dostupno"/"nedostupno" on every row (webshop: all dostupno; store: 17,330/28,698) |

Semantics decided from the data + repo convention:

- **Price** = the MPC column: on non-sale rows it equals the regular price,
  on sale rows it is the sale price (verified: sale rows carry "Akcija" and
  MPC < SIDRENA CIJENA). One price column plus a free-text sale name, the
  same shape as Centar tehnike since NN 132/2026.
- **Sale flag** = `special_sale_type` ("Akcija"); on sale rows the published
  price is also stored as `special_price` (issue #37 neutral state; #507
  fake-sale check reads the flag).
- **Anchor price** = SIDRENA CIJENA; no column states its date and no row
  carries one → `ANCHOR_PRICE_DATE = None`, never guessed (same as Links/INA).
- **Availability** = DOSTUPNOST via `BOOL_MAP` (dostupno → True,
  nedostupno → False; both values in the base TRUE/FALSE sets) — #507/#509
  get a real availability flag, not None.
- **keep_row** drops rows with no usable price (10 webshop rows with all
  price columns empty; 1 store row with price "0" and no unit price), so
  they are filtered, not parse errors.

## 3. Adapter (`crawler/store/intersport.py`)

`IntersportCrawler(BaseCrawler)`, CHAIN = "intersport", category `sport`
(planned in service/chain_categories.py, issue #511 — registry lane owns
that file). File discovery via the SPA's own ungated JSON API
(`post_json(API_URL, {})`); date filter + ValueError naming the listed dates
when the date is absent; `parse_store` builds the store from the filename
(kind, store id, date cross-check) and the API label (name, street, zipcode,
normalized city); webshop address falls back to the filename tokens.
`iter_stores` is a generator (one store in memory at a time); a failed
download/parse skips one store, not the chain; `CrawlerBlocked` propagates.

## 4. Fixtures (`tests/fixtures/intersport/`)

Two REAL files from 2026-12-07, each a verbatim **leading excerpt**: BOM +
header + the first 10,000 data lines, cut at a verified row boundary (every
kept row parses to exactly 10 fields; last row ends in dostupno/nedostupno).
Full-file sha256 recorded so the excerpts are traceable:

| Fixture | Excerpt bytes | Rows | Full file rows | Full-file sha256 |
|---|---|---|---|---|
| WEBTRGOVINA_11421_…_0640.csv (webshop) | 982,617 | 10,000 | 44,844 | 2e97da37b329a91b8ec0bb36f58b3c2bfd56218d40b0f81fbc59ea47056f9d93 |
| PRODAVAONICA_11373_…_0637.csv (store) | 996,525 | 10,000 | 46,028 | d829b7a8131f42cbe84e108286bede3b57095cf141c96ac4ae045dd0cac5d1c3 |

## 5. Tests (`tests/crawler/store/test_intersport.py`)

18 tests, all passing, all against the two real fixtures (API mocked; no
network): BOM + header pinned, every kept row parses, comma-decimal prices
match the published values, unit-price fallback, anchor price mapped + date
never guessed, sale flag/special_price semantics (#37/#507), availability
mapped with both values present (#507/#509), priceless rows dropped, barcodes
preserved, API date filtering + missing-date ValueError, store parsing
(webshop from filename, store from label, wrong-date and unknown-kind
rejection), and the full mocked pipeline yielding both store types.

Proving command: `uv run --frozen pytest tests/crawler/store/test_intersport.py -q -o addopts= .` → 18 passed.

## 6. Scratch-DB import proof (acceptance 3)

**Never the live cjena DB.** Script:
`evidence/adapter-intersport-543/scratch-import.py`; full output:
`evidence/adapter-intersport-543/scratch-import.txt`.

Steps (same pattern as the links/sportvision proofs):

1. `tests/_db_provision.provision_scratch()`: unique scratch DB + private
   LOGIN role (`cjena_scratch_<pid>_<random>`), random password, no
   cluster-global object ALTERed. Live cjena DB untouched; the importer's
   `DB_DSN` pointed only at the scratch DB (asserted in the script).
2. Schema applied as superuser (documented unaccent/trgm fresh-DB quirk
   tolerated + workaround applied), DML granted to the private role, minimal
   `cjena.fold_runs` stand-in created (production owns it via the ETL repo).
3. **Live crawl limited to 3 of the 44 stores** for politeness (webshop +
   first two stores), HTTP 200 on all three files; archive written with
   `ChainWriter` + `copy_archive_info` + `create_archive` — not registered in
   `CRAWLERS`.
4. Real importer `service.db.import import_directory(...)` against the
   scratch DB → exit 0, **0 failed chains**, 112,808 prices imported.

Row counts verified in the scratch DB (from scratch-import.txt):

| Table | Rows |
|---|---|
| chains (code = intersport) | 1 |
| stores | 3 |
| products | 47,360 (importer dedup; crawler distinct 47,368) |
| prices | 112,808 |
| prices with anchor_price | 112,741 |
| prices with sale flag | 54,347 |
| prices with available | 112,808 (of which unavailable 42,392) |
| cjena.fold_runs | 1 (verdict = folded) |

## 7. Checks

- `uv run ruff check` → All checks passed.
- `uv run ruff format --check` → 185 files already formatted.
- `uv run ty check` → All checks passed.
- `uv run pytest` → full suite green (output in the PR checks).

## 8. Acceptance criteria

1. NEW `crawler/store/intersport.py` on BaseCrawler, CHAIN = "intersport" — done (§3).
2. Tests on 2 real sample files under tests/, pytest green — done (§4, §5).
3. Scratch-DB import proof via tests/_db_provision.py pattern, never live DB, row counts recorded — done (§6).
4. Anchor price, sale flag, availability mapped — done (§2); all three are non-null on every imported row except 67 anchor-less rows (the chain publishes them empty).
5. No edit of crawler/crawl.py, service/chain_names.py, service/chain_categories.py — done (owned glob only).
6. PR "Fixes bureksirovic-web/cjena-hr#543", CI green, separate-lane review, then merge — PR opened by lane-done; merge is the orchestrator's step (merge gate enforced in code; this lane does NOT merge).

## Follow-ups

- Registry lane: add `IntersportCrawler` to `CRAWLERS` in crawler/crawl.py and
  category `sport` in service/chain_categories.py (issue #511) — owned files,
  not touched here.
- The 10 priceless webshop rows (children's goods, e.g. "HLAČE DJ.KR.100053")
  are dropped; if the chain starts pricing them, keep_row passes them through.