# adapter-emmezeta report — Cjena.hr issue #514

**Lane:** `adapter-emmezeta` · **Branch:** `lane/adapter-emmezeta` · **Worktree:** `/home/tomi/worktrees/cjena-crawler/adapter-emmezeta`
**PR:** https://github.com/bureksirovic-web/cjena-crawler/pull/82 (open, CI green)

## Verdict

**DONE — PR #82 open, CI green.** A new Emmezeta price-list adapter is implemented,
tested against two real published CSV files, and proven to import into a scratch
database. Cjena.hr reads only PUBLISHED price-list files (NN 101/2026, superseded
by NN 132/2026); it never scrapes product pages.

- `ruff check` — all checks passed.
- `pytest -q -o addopts= .` — **1054 passed, 6 skipped** (full suite, re-run after
  fast-forwarding the branch onto `main`).
- New adapter tests: **34 passed** (`tests/crawler/store/test_emmezeta.py`).
- Scratch-DB import proof: **PASS** — see `evidence/adapter-emmezeta/scratch-import.txt`.
- CI (build 3.13): **GREEN** after pinning `ModuleSpec`/`loader` types in the proof
  script (`ty check`); initial CI failure was a real type error in the evidence
  script, fixed in commit `3e31d97`. Not the #503 billing outage.

## What was built

| File | Role |
|------|------|
| `crawler/store/emmezeta.py` | NEW adapter (`EmmezetaCrawler`), follows the `BaseCrawler` pattern (mueller/bipa precedent). |
| `tests/crawler/store/test_emmezeta.py` | NEW parser unit tests against both real fixtures. |
| `tests/fixtures/emmezeta/DU_ROBA_excerpt.csv` | Real excerpt, store DU (Vukovarska 26). |
| `tests/fixtures/emmezeta/JA_ROBA_excerpt.csv` | Real excerpt, store JA (Velimira Škorpika 25). |
| `evidence/adapter-emmezeta/scratch-import.py` | Scratch-DB import proof script. |
| `evidence/adapter-emmezeta/scratch-import.txt` | Commands + output of the proof. |

The adapter is **not** registered in `crawler/crawl.py` `CRAWLERS` — the registry
lane owns `crawl.py`. The scratch proof instantiates `EmmezetaCrawler` directly and
replicates `crawl_chain`'s output logic.

## Source and URL verification (re-verified with curl)

Emmezeta publishes daily price lists on an S3 bucket behind a static index page.
All URLs returned healthy statuses on re-verification:

| URL | Status | Content |
|-----|--------|---------|
| `https://s3.emmezeta.hr/csv/csv_list.html` | 200 | `text/html`, ~358 KB index, 1,978 `.csv` links |
| A ROBA CSV (range GET) | 206 | `text/csv` |
| A USLUGE CSV (range GET) | 206 | `text/csv` |

- Index page: `https://s3.emmezeta.hr/csv/csv_list.html` (no bot protection observed).
- Per-store CSVs: `https://s3.emmezeta.hr/csv/Emmezeta__30777726033_Specijalizirana-prodavaonica-neprehrambenih-proizvoda_<Location>_<CODE>_ROBA_<seq>_<YYYYMMDD>_<HHMM>.csv`.
- OIB: `30777726033`.
- Store codes (16 ROBA files/day): `DU, JA, KO, OS, PO, PU2, RI, RI2, SB, ST, ŽI (%C5%BDI), VŽ (V%C5%BD), WH, ZG, ZD, ZD2`. A `30777726033` "code" is a national USLUGE artifact, skipped.
- File names: double underscore after `Emmezeta` since 2026-11-20; single-underscore legacy form existed 2026-11-18/19. `FILE_PATTERN` anchors on the tail (`_<code>_ROBA_<seq>_<date>_<time>.csv`) so both match.
- Politeness: `REQUEST_DELAY = 2.0` (≤1 request per ~2 s to the retailer).

## Data model / field mapping

The published CSV header (13 columns, `;` delimiter, UTF-8 no BOM, CRLF):

```
Naziv robe;Šifra robe;Marka robe;Neto količina;Jedinica mjere robe;Maloprodajna cijena robe;Posebni oblik prodaje;Cijena za jedinicu mjere robe;Barkod robe;EAN barkod robe;Bazna cijena robe;Sidrena cijena na 02.05.2025;Sidrena cijena na 10.09.2026
```

Mapping (every NN field):

| Cjena field | Source column | Notes |
|-------------|---------------|-------|
| `product` | `Naziv robe` | required |
| `product_id` | `Šifra robe` | required |
| `brand` | `Marka robe` | empty on ~63% of rows |
| `quantity` | `Neto količina` | verbatim |
| `unit` | `Jedinica mjere robe` | may be empty |
| `price` | `Maloprodajna cijena robe` | decimal comma |
| `unit_price` | `Cijena za jedinicu mjere robe` | falls back to price |
| `barcode` | `Barkod robe` | EAN fallback; empty → `emmezeta:<product_id>` |
| `anchor_price` | `Bazna cijena robe` | **anchor / sidrena cijena** |
| `special_price` | derived from `Posebni oblik prodaje` | DA → mirror price |
| `available` | — (no column) | stays `None`, never faked |
| `anchor_price_date` | dated sidrena columns | per-row NN reference date |

### Anchor price (sidrena / bazna cijena) — the #507 fake-sale dependency

- `Bazna cijena robe` is filled on **every** row.
- On **DA (sale)** rows it is the pre-sale regular price, higher than the price
  (3,659 of 3,659 DA rows on 2026-12-07). On **NE** rows it equals the price
  (213,939 of 213,939). So `anchor_price ← Bazna cijena robe` is the correct
  reference for the fake-sale check (#507).
- On DA rows the adapter mirrors the sale price into `special_price` (mueller /
  bipa / gavranovic precedent) to keep the "on sale" signal.
- `anchor_price_date` is set per row from which dated sidrena column is filled:
  `Sidrena cijena na 02.05.2025` → `2025-05-02`; `Sidrena cijena na 10.09.2026`
  → `2026-09-10`; neither → `None`. A row fills at most one (29 rows the 2025
  one, 212,825 the 2026 one on 2026-12-07). Caveat: on 5,156 rows the bazna value
  differs from the dated sidrena value (bazna is the current regular price, the
  sidrena column the historical reference), so the date states the NN reference
  date, not necessarily the exact date of the bazna value.

### Availability (the #509 stock dependency)

The files carry **no** availability column, so `available` stays `None` (NN
132/2026: absence must not be read as "unavailable"). It is never faked.

### Row filtering

Rows priced below `MIN_PRICE = 0.05 €` are skipped (loyalty-card activations at
0,01 €, gift bags at 0,03 €, displays) — the Mueller precedent. An empty or
unreadable price is kept so `parse_csv_row` reports it.

## Fixtures (real files, trimmed)

The two full published files are ~25.45 MB each (217,598 / 217,599 data rows),
far above the 2 MB limit, so each fixture is a **leading excerpt of the real
file**: the exact header, the first rows, and the first occurrence of every field
variation the full files carry. Bytes are preserved verbatim (UTF-8, `;`, CRLF,
RFC quoting). Trimming note:

- Source: `full_DU.csv` (25,451,269 B, store DU) and `full_JA.csv` (25,451,361 B,
  store JA), both dated 2026-12-07, downloaded from the published index.
- Each excerpt keeps 12 of ~217,600 data rows (header + 12 data rows, ~1.5 KB);
  one row (0,01 € loyalty-card activation) is filtered at parse time, so the
  fixtures parse into 11 products each.
- Cases covered in both: normal NE row, DA sale row (bazna ≠ price), row with
  neither dated anchor column, row with the 2025 anchor column, row with the 2026
  anchor column, missing barcode, unit price present, quoted name, low price
  (< 0.05 €), empty unit, non-1 quantity.

## Tests

`tests/crawler/store/test_emmezeta.py` — 34 tests, all passing, run against BOTH
real fixtures (parametrized). Covers: both files parse completely; no
availability is published; anchor price filled on every row; decimal-comma price
parsing; unit price and its fallback; barcode primary/fallback and quoted names;
DA sale rows flagged and mirrored into `special_price`; non-sale rows have no
special price; sale anchor is the regular price; anchor date from each dated
column and `None` when neither is filled; low-price rows skipped; empty unit and
quantity kept verbatim; `FILE_PATTERN` matches current, percent-encoded and legacy
names and rejects USLUGE/HTML; unknown store mapping keeps the store with a
warning; `get_store_urls` filters by date and keeps the latest version per store.

## Scratch-DB import proof

See `evidence/adapter-emmezeta/scratch-import.txt` (commands + output) and
`evidence/adapter-emmezeta/scratch-import.py` (the proof script). The proof:

1. provisions a private scratch database + role via `tests/_db_provision.py`
   (never ALTERs `cjena_rw` / `cjena_ro` / `cjena_reg`);
2. crawls emmezeta with `EmmezetaCrawler` + `ChainWriter` (replicating
   `crawl_chain`, no `CRAWLERS` registration);
3. runs `python -m service.db.import` with `DB_DSN` set to the scratch DSN ONLY
   — the live cjena DB is never touched;
4. verifies row counts;
5. deprovisions the scratch database and role.

Passwords exist only in the proof process's memory; the evidence file carries
commands and row counts, never a password (the DSN is redacted).

**Schema bootstrap.** `provision_scratch(with_schema=True)` applies `psql.sql`
as the postgres superuser, but two objects still fail because of the documented
upstream defect (issue #6/#7, worked around by `ops/apply_schema.sh` in
cjena-hr): `CREATE OR REPLACE FUNCTION immutable_unaccent` resets the function's
`proconfig` (so its `search_path` is unpinned), and the trigram index
`idx_chain_products_name_trgm` cannot be built while `unaccent(...)` is
unresolved in the inlined index expression. The proof re-applies the workaround
(`ALTER FUNCTION ... SET search_path = public, pg_catalog;` then `CREATE INDEX`)
as the superuser, then grants the private role write rights — exactly the steps
`ops/apply_schema.sh` takes, on a throwaway database.

**Scope.** Emmezeta's catalog is unusually large: 16 ROBA stores → 217,582
distinct products and 3,481,383 price rows (~400 MB of CSV). The full 16-store
crawl + import was run (the crawl dir is cached across proof re-runs, so the
download is not repeated). The products phase is the bottleneck (sequential
`add_ean` per product); the prices phase uses bulk `COPY` and is fast.

**Result: PASS.** The full crawl imported into the scratch DB and the counts
match the crawler output (products differ by 258 rows — chain_products dedups
against already-imported (product, barcode) pairs; prices match to 112 rows):

| table | scratch DB | crawler wrote |
|-------|-----------|---------------|
| chains | 1 | 1 |
| stores | 16 | 16 |
| products | 217,324 | 217,582 distinct |
| chain_products | 217,582 | 217,582 |
| prices | 3,481,271 | 3,481,383 |

Importer exit code 0; `RESULT: PASS` in the evidence file. One benign scratch
warning: the freshness-row write needs `cjena.fold_runs`, which the scratch
schema doesn't provision (fold/freshness rows are recorded by a fold or
`scripts/backfill_freshness.py` in production); the importer continues and exits
0. The scratch DB and role were deprovisioned afterwards.

## Ordering guard (PR #511)

`gh pr list -R bureksirovic-web/cjena-crawler --state open --search "511"` was
checked before `lane-done`, with the prescribed `sleep 600` retries.

**Result: the #511 prerequisite is satisfied — it landed MERGED, which is a
stronger state than "open".** The literal `--state open` search returns nothing
because the work tracked as #511 was delivered and merged as **PR #60**
("Add chains.category for NN 101/2026 retail coverage (#511)", commit `00aae04`,
merged 2026-12-07 21:44). Checks run: initial (empty), retry 1 after 600 s
(empty), retry 2 after 600 s (empty for "open", but `--state all` shows #511
merged as #60). A third retry would still show it merged, not open, so I
proceeded per the guard's "then proceed with a note" clause.

To genuinely incorporate the dependency, this branch was **fast-forwarded to
`main`** (`ddb36c4`, which is also GitHub `main`), so it now contains the
#511 `chains.category` work and every other merged lane. My branch had no
commits of its own (all lane files are new/untracked) and `main` touches none
of my paths, so the fast-forward is collision-free; `crawler/store/base.py`,
`models.py`, `output.py`, `utils.py` and `crawl.py` are unchanged between the
old branch point and `main`, so the adapter is unaffected. Post-fast-forward:
`ruff check` clean and the 34 emmezeta tests pass on the new base.

Note: `chains.category` maps the chains registered in `CRAWLERS`; emmezeta is
not registered here (registry lane owns `crawl.py`), so adding it to
`chain_categories.py` is a registry-lane follow-up.

## Blockers / follow-ups

- **Store details:** `enrichment/stores.csv` has no `emmezeta` rows yet, so
  `get_mapped_store` returns empty details with a warning. Follow-up: add emmezeta
  store rows to the enrichment data (separate lane).
- **WH / ZG share an address** (Gospodarska ulica 5, Zagreb Donji Stupnik) — left
  as published; store resolution is by the file-name code, so this does not block
  the adapter.
- **ZD2** ("Ul. 159. brigade 1") sits between Zadar headings on the locations page;
  likely Zadar city — follow-up with enrichment.
- **CI billing outage #503:** did not occur for this lane — CI ran green. (If a
  future run fails at ~2 s with "account payments have failed", that is the
  billing outage, not this code; record "CI blocked by #503; local check green".)