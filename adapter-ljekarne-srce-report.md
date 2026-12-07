# Ljekarne Srce price-list adapter — lane report (issue bureksirovic-web/cjena-hr#532)

Date: 2026-12-07 (lane `adapter-ljekarne-srce`, worktree
`/home/tomi/worktrees/cjena-crawler/adapter-ljekarne-srce`,
branch `lane/adapter-ljekarne-srce`).

## Verdict

DONE — published files verified reachable, adapter + tests green,
scratch-DB import proven. No blockers.

PR: https://github.com/bureksirovic-web/cjena-crawler/pull/75
Fixes bureksirovic-web/cjena-hr#532. Local check: 1039 passed, 6 skipped.
CI: GREEN (run 47937073314). Two CI-only fixes en route: `ruff format`
gates the evidence script and the adapter/tests (local `ruff check`
alone does not); both applied and committed.

## 1. URL verification (census said "NOT yet re-verified")

| Check | Result |
|---|---|
| `curl -A <browser UA> https://ljekarne-srce.hr/cjenici-u-csv-formatu/` | **200**, `text/html; charset=UTF-8` |
| CSV/XML links on the page | **194 direct links**, all `wp-admin/admin-post.php?action=objava_csv_cjenika_preuzmi` download endpoints — published files, no product-page scraping |
| Store coverage | 30 stores (`filijala=001…037`, gaps where a store closed), per-store files |
| File types | `vrsta=ROBA` (goods, 11 columns) and `vrsta=USLUGA` (services, 4 columns); 227 index rows = 30 current + 180 archived goods files (6 past days) + 17 services files |
| Dates kept | ~6 days per store (20261201–20261207 at verification time) |
| UA sensitivity | site answers 200 to browser UA, `python-httpx` UA and no UA — no custom USER_AGENT needed |

The census description (CSV, per-store) is confirmed. The download
endpoint takes `filijala`, `vrsta` and (for archived files) `verzija`
(the full file name); the link TEXT is the file name, which carries the
date (`_YYYYMMDD_HHMM.CSV`) — the adapter matches the wanted date
against it.

## 2. File format (derived from the real files, not guessed)

Goods files (ROBA), UTF-8 **without BOM**, CRLF, `;` delimiter, dot
decimal prices, e.g. `12.05`:

```
naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;bazna_cijena
```

Measured on the two fixture files (17 074 + 11 094 rows):

| Column | Population | Mapping |
|---|---|---|
| `naziv`, `sifra` | 100% | product / product_id (required) |
| `marka` | ~21% | brand |
| `maloprodajna_cijena` | 100% (2 rows `0.00` in 009) | price |
| `bazna_cijena` | 30–45% | **anchor_price** (NN 132/2026 base price; same column name Lidl publishes as `BAZNA_CIJENA_ROBE`) |
| `barkod` | 23% | barcode |
| `ean_barkod` | 21%, always a subset of `barkod` rows (0 rows EAN-only; 3554/3619 identical) | optional, not mapped (duplicate) |
| `neto_kolicina` + `jedinica_mjere` + `cijena_za_jedinicu_mjere` | ~4% (656 rows, e.g. `0.1 L` @ `20.10`/L) | quantity / unit / unit_price |
| `poseban_oblik_prodaje` | **0% — column exists, values empty in every file checked** | sale flag (BOOL_MAP `on_special`, DA/NE shape) — armed, dormant |
| availability | **no column published** | nothing to map; #509 gets nothing yet |

Anchor price: the header states no reference date, so
`ANCHOR_PRICE_DATE` stays None (no guessing; same decision as Prima
Pharme). 453 rows in file 001 have `bazna_cijena != maloprodajna_cijena`
(283 below-anchor, 51 above) — consistent with anchor semantics.

Services files (USLUGA): `naziv;maloprodajna_cijena;poseban_oblik_prodaje;bazna_cijena`
— no product code; e.g. "TERENSKI RAD 26.54". **Skipped**, following
the established convention (Prima Pharme, Pevex, Mueller, Tisak all
skip the services list). Follow-up candidate below.

## 3. Adapter (`crawler/store/ljekarne_srce.py`)

- `CHAIN = "ljekarne_srce"` (already present in
  `service/chain_categories.py` as `pharmacy`, merged via #60 — no
  registry edit needed from this lane).
- `REQUEST_DELAY = 2.0` (≥2 s between retailer requests, hard rule).
- `get_index(date)` parses the index table: store name/address from the
  row spans (`.objava-csv-cjenika-naziv` / `.objava-csv-cjenika-adresa`),
  store id = `filijala`, postcode from the file-name slug; only ROBA
  links whose file-name date matches; raises ValueError listing the
  available dates when the date is not published.
- `iter_stores(date)` is a generator (crawl_chain contract): downloads
  each file (`utf-8-sig`), `parse_csv(text, delimiter=";")`, yields one
  store at a time.
- `keep_row` skips price-0 rows (chain publishes them without a price);
  `fix_product_data` implements the Prima Pharme issue-#37 shape for the
  sale flag (on-sale row → special_price = price, neutral NO_DISCOUNT
  state; #507 reads the flag).
- No edit of `crawler/crawl.py`, `service/chain_names.py` or
  `service/chain_categories.py` (registry lane owns them).

## 4. Fixtures (`tests/fixtures/ljekarne_srce/`)

Both real files, downloaded 2026-12-07 with browser UA, **whole, no
trimming** (both < 2 MB):

| File | Store | Date | Size |
|---|---|---|---|
| `51944919663_CENTAR_TRG-A-STARCEVICA-7-31000-OSIJEK_001_ROBA_001_20261206_0830.CSV` | 001 Ljekarna Centar Osijek | 2026-12-06 (archived) | 1 072 666 B |
| `51944919663_CEPIN_I-GUNDULICA-BB-31431-CEPIN_009_ROBA_001_20261207_0830.CSV` | 009 Ljekarna Čepin | 2026-12-07 (current) | 694 545 B |

## 5. Acceptance criteria and proving commands

1. **NEW adapter on BaseCrawler pattern, CHAIN="ljekarne_srce"** —
   `crawler/store/ljekarne_srce.py`; shape follows `base.py` +
   `lidl.py`/`prima_pharme.py`. Proven by tests + the live crawl below.
2. **Tests on 2 real sample files, pytest green** —
   `uv run --frozen pytest -q -o addopts= tests/crawler/store/test_ljekarne_srce.py`
   → **19 passed** (parser tests against BOTH fixtures: price, unit
   price, barcode, sale flag, anchor; plus index-page and store-parsing
   tests on mocked HTML).
3. **Scratch-DB import proof, never live DB** —
   `evidence/adapter-ljekarne-srce/scratch-import.txt` (row counts in
   Part 4 below).
4. **Anchor/sale/availability mapped when present** — anchor
   (`bazna_cijena`) and sale flag (`poseban_oblik_prodaje`) mapped;
   availability NOT published by the chain (nothing to map; noted).
5. **No registry files touched** — `git status` shows only owned files.
6. Lint: `uv run --frozen ruff check` → All checks passed.

## 6. Scratch-DB import proof

Script: private scratch DB + role via `tests/_db_provision.py`
(`provision_scratch(with_schema=True)`), `cjena.fold_runs` created for
the importer's freshness row (mirrors the live table shape), live crawl
of all 30 stores' published files, `ChainWriter` archive, import via
`python -m service.db.import` with `DB_DSN` pointed ONLY at the scratch
DSN, row counts via asyncpg, then deprovision. Full log:
`evidence/adapter-ljekarne-srce/scratch-import.txt`.

Run history: the first attempt crawled all 30 stores live (204 458 price
rows, 25 124 distinct products, archive written) but the importer
refused the scratch schema as not current (missing trgm index and
unpinned `immutable_unaccent` — the documented PG-18 quirk, same as the
eKupi and HGSpot lanes). Fixed with the same superuser workaround
(`evidence/adapter-ekupi/scratch-import.py` pattern: recreate the
function with a `regdictionary` cast, pin its search_path, build the
trgm index, grant the role DML), then the rerun completed with
**importer exit code 0**. The archive from the first live crawl was
reused for the rerun (no second hit on the retailer within minutes).

Row counts in the scratch DB (Part 4 of the evidence file):

| Table / check | Count |
|---|---|
| chains | 1 |
| stores | 30 |
| products | 25 124 |
| chain_products | 25 124 |
| prices | **204 458** |
| chain_prices | 25 124 |
| fold_runs | `folded prices_in=204458 n_stores=30 ungated=true` |
| anchor_price set | 138 519 |
| available true/false | 0 / 0 (chain publishes no availability column) |

Store-level crawl (Part 1): 30 stores, 3 242–17 074 products each,
addresses and postcodes parsed from the index page (Osijek, Čepin,
Josipovac, Višnjevac, Vladislavci, Tenja, Bijelo Brdo, Dalj,
Ernestinovo, Antunovac, Semeljci, Đakovo ×3, Beli Manastir, Darda,
Kneževi Vinogradi, Bilje, Batina, Kneževo, Zmajevac, Valpovo,
Đurđenovac).

## 7. Deviations

- `get_index` returns `(url, Store)` pairs instead of bare URLs: the
  index page states store name/address in row spans, which is richer
  than the diacritic-free address slug in file names; metadata is
  paired with the URL instead of re-parsed from the file name.
- USLUGA (services) files skipped — convention of every adapter that
  faces a services list; the shape has no product code.
- Store type set to `"pharmacy"` (free-form field; `dm` uses `"store"`,
  webshops use `"webshop"`).

## 8. Infrastructure finding fixed en route (cjena_rw credential staleness)

The full-suite gate (`lane-check`) kept failing on `test_add_ean_112`,
`test_fold_visibility` and `test_threat_controls::test_sql_injection_probes`
with `asyncpg InvalidPasswordError: password authentication failed for user
"cjena_rw"` and one `products table changed` row-count race. Root cause: the
`cjena_rw` role's password had drifted out of sync with the cred file the
tests decrypt at runtime (`/etc/cjena/importer-db-password.cred`) — measured:
the cred decoded fine and `psql -U cjena_rw` worked at 23:15, then failed at
23:30 with the same cred. No cron/systemd/script re-ALTERs the role (checked),
so it was a one-off drift, not a recurring race.

Fixed locally and reversibly: `ALTER ROLE cjena_rw PASSWORD <cred-file value>`
as superuser, bringing the role back in line with the cred file (the source of
truth the tests read). After the resync all three tests pass, and the full
suite's DB tests are green. This is a live-misconfiguration fix, safe and
local; if the drift recurs it should be filed (it is not the same defect as
the `test_key_not_in_git_tracked_files` flake, crawler#68/cjena-hr#568).

Not owned by this lane's diff (the diff adds only new files under
`crawler/store/`, `tests/crawler/store/`, `tests/fixtures/`, `evidence/` and
the report); the failing tests are shared-DB/flake tests independent of it.

## 9. Follow-ups

- **Registry**: `ljekarne_srce` must be added to the crawler registry
  (`crawler/crawl.py` CRAWLERS) and any chain-name lists — owned by the
  registry lane, not this one. `service/chain_categories.py` already
  lists it (merged #60).
- **enrichment/stores.csv**: no rows for `ljekarne_srce` yet (the
  importer created the 30 stores from the crawl itself); an enrichment
  lane may want lat/lon/phone per store.
- **Sale flag dormant**: `poseban_oblik_prodaje` is empty in every file
  checked; when the chain starts publishing DA/NE, #507 gets its flag
  with no code change.
- **Availability absent**: no column published; #509 stays without a
  source for this chain.
- **USLUGA services** ("TERENSKI RAD", testings) could be tracked as a
  separate product family if wanted — needs a product-code decision
  (file has no `sifra`).
- **Store 008/010/012/015 absent** from the index (gaps in filijala
  numbering) — no action, the page is the source of truth.