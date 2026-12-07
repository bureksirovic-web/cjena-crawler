# Instar informatika adapter — lane report (cjena-hr#518)

Lane: `adapter-instar`, worktree `/home/tomi/worktrees/cjena-crawler/adapter-instar`,
branch `lane/adapter-instar`. Date: 2026-12-07.

## Verdict

DONE. Adapter written, tests green against two REAL published files, live
crawl verified, scratch-DB import verified (13,932 prices), full project
check green. Not registered in CRAWLERS (registry lane owns
`crawler/crawl.py`); registration + `chain_names` entry pending a registry
lane (follow-up below).

## 1. URL re-verification (task step 1)

All requests with a browser User-Agent, ≥2 s between requests.

| URL | Method | Status |
|---|---|---|
| `https://www.instar-informatika.hr/Cjenik/` | `curl -sIL` | HTTP/2 200, `text/html; charset=utf-8`, IIS/ASP.NET; rate-limit headers (`x-rate-limit-limit: 15m`, 299 remaining) |
| same | range/body GET | HTTP 200, 293,250 bytes; page links the daily CSVs under `/cjenik/<filename>` |
| newest CSV `.../cjenik/64308723629%2CINTERNET_TRGOVINA%2CAndrije_Kacica_Miosica_22C_10410_Velika_Gorica%2C0001%2CROBA%2C21%2C20261207_0730.csv` | `curl -sI` | HTTP/2 200, `content-type: text/csv`, `content-length: 1925643`, `last-modified: Mon, 07 Dec 2026 06:30:05 GMT`, `accept-ranges: bytes` |
| same | range GET `0-2000` | HTTP 206, 2001 bytes |
| older archive day `.../cjenik/...ROBA%2C16%2C20261202_0730.csv` | full GET | HTTP 200, 1,926,005 bytes |

The index did not move. It links 17 files spanning 2026-11-21 .. 2026-12-07
(the ~30-day archive the law requires); only the current day is published
per day (one file per date, sequence number 21 for 2026-12-07).

## 2. File format findings (task step 2)

The research note warned the filename looks comma-separated — confirmed, and
the delimiter had to be checked in the file itself, not assumed:

- **Filename** is comma-separated:
  `<OIB>,<channel>,<address>,<number>,<list>,<sequence>,<YYYYMMDD>_<HHMM>.csv`
  e.g. `64308723629,INTERNET_TRGOVINA,Andrije_Kacica_Miosica_22C_10410_Velika_Gorica,0001,ROBA,21,20261207_0730.csv`.
  The address part uses underscores for spaces. Only the webshop list
  (`INTERNET_TRGOVINA` / `ROBA`) is published — one national store.
- **Delimiter inside the file: semicolon `;`** (NOT comma). Verified from the
  header line of the downloaded bytes.
- **Encoding: UTF-8 with BOM**, CRLF line terminators (two records are broken
  by a bare LF — see below).
- **Header (12 columns, NN 101/2026 fields):**
  `Naziv;Sifra;Marka;JedinicaMjere;CijenaJedinice;MaloprodajnaCijena;PosebniOblikProdaje;NazivPosebnogOblika;SidrenaCijena;DatumSidreneCijene;Barkod;Dostupnost`
- Prices use the **decimal comma** (`6,99`, `1129,00`); no thousands
  separators observed; no currency symbols.
- `CijenaJedinice` (unit price) is **empty on every row** of both files; the
  base `fix_product_data` falls back to the retail price.
- `MaloprodajnaCijena` (price) is never empty; `SidrenaCijena` (anchor price)
  is empty on 1 row of 13,935 in the 2026-12-02 file, never empty otherwise.
- `DatumSidreneCijene` is published **per row** (mostly `10.09.2026`, some
  `09.11.2026`, `27.11.2026`, ...), so `ANCHOR_PRICE_DATE = None` and the
  per-row date wins (base precedence).
- `PosebniOblikProdaje` is a **DA/NE sale flag**; `NazivPosebnogOblika`
  carries the sale name on every DA row (e.g. `BF promo`, `BF pohrana`,
  `MS Xmas SPP`) and is empty on every NE row. On sale rows the published
  price IS the sale price (no separate sale-price column), so like Bipa the
  adapter sets `special_price = price` when the flag is DA. This feeds
  downstream #507 (fake-sale check).
- `Dostupnost` is `Dostupno` (10,832) / `Nedostupno` (3,098) in the
  2026-12-07 file — mapped to `available` via `parse_bool` (#509 stock).
- `Barkod` is empty on many rows (e.g. Zebra, HP, Corel items); base fills
  `instar:<Sifra>` as fallback barcode.
- **Quirk — broken records:** the export breaks 2 records per file in two
  with a bare LF (no CR); the continuation line starts with `;`. The adapter
  overrides `read_csv` to rejoin such continuations before parsing; without
  it those rows would parse as garbage or be dropped.
- **Quirk — extra fields:** rows longer than the header put the extras under
  the `None` restkey, which `parse_csv_row` cannot lowercase; `keep_row`
  drops the extras (logged once) instead of losing the row.
- No quoting issues: `"` appears inside product names (monitor sizes like
  `24"`), never as a CSV quote character around fields; the csv module's
  default quoting handles the raw text correctly (1,766 rows contain a `"`
  inside an unquoted field — verified they parse as-is).

## 3. Adapter (task step 2)

`crawler/store/instar.py`, `InstarCrawler(BaseCrawler)`, `CHAIN = "instar"`,
follows the studenac/lidl/bipa structure exactly: `PRICE_MAP`, `FIELD_MAP`,
`BOOL_MAP`, `REQUIRED_COLUMNS`, `OPTIONAL_COLUMNS`, `keep_row`,
`fix_product_data`, `iter_stores`/`get_all_products`, index parsing via
BeautifulSoup with the same `quote(unquote(...))` normalization as Lidl,
`REQUEST_DELAY = 2.0` (politeness), delimiter auto-detection like Lidl,
`utf-8-sig` then `windows-1250` decode fallback.

Store parsed from the filename: OIB as `store_id`, type `webshop`, city and
street/ZIP from the address part (`Instar Velika Gorica`,
`Andrije Kacica Miosica 22C`, `10410`).

NN 101/2026 field coverage: name ✓, code ✓ (`Sifra`), brand ✓, unit ✓
(`JedinicaMjere`), unit price ✓ (column mapped; empty in practice → price
fallback), price ✓, sale flag ✓ (`PosebniOblikProdaje` → `special_price` +
`special_sale_type`), anchor price ✓ (`SidrenaCijena` + per-row
`DatumSidreneCijene`), barcode ✓, availability ✓ (`Dostupnost`).

## 4. Fixtures (task step 3)

Two REAL files downloaded whole (both < 2 MB — **no trimming needed**):

- `tests/fixtures/instar/instar-20261207.csv` — 1,925,643 bytes, 13,934 raw
  records (2026-12-07, the day's file, sequence 21)
- `tests/fixtures/instar/instar-20261202.csv` — 1,926,005 bytes, 13,935 raw
  records (2026-12-02, from the 30-day archive on the index page)

Encoding (UTF-8 BOM), delimiter (`;`), CRLF and the two broken records are
preserved byte-for-byte.

## 5. Tests (task step 4)

`tests/crawler/store/test_instar.py` — 18 tests, all run against BOTH real
fixtures (parametrized): complete parse (>13,000 products each), decimal
comma price parsing, unit-price fallback, barcode kept/synthesized,
availability mapping (Dostupno/Nedostupno), sale flag + sale name +
special_price, anchor price + per-row anchor date, `keep_row` filtering,
split-record rejoining (mini file with the real break shape), filename
store parsing, filename date parsing.

Proving command: `uv run --frozen pytest tests/crawler/store/test_instar.py -q -o addopts=`
→ `18 passed`.

## 6. Scratch-DB import proof (task step 5)

Commands + full output: `evidence/adapter-instar/scratch-import.txt`.

- Archive produced by instantiating `InstarCrawler` directly and following
  `crawl_chain`'s output logic (`ChainWriter`) — NOT registered in CRAWLERS.
  Live crawl 2026-12-07: index 200, CSV 200, **1 store, 13,932 products,
  13,932 prices** (13,934 raw records − 2 broken-record continuations,
  correctly rejoined).
- Scratch DB + private role via `tests/_db_provision.py`
  (`provision_scratch(with_schema=True)`); the two `ops/apply_schema.sh`
  workaround steps (pin `search_path` on `immutable_unaccent`, create the
  trigram index) applied as the postgres superuser, then DML grants to the
  private role. First attempt failed with `SchemaNotCurrent` (documented
  fresh-DB quirk); the retry with the workaround passed.
- Importer run: `DB_DSN=<scratch> python -m service.db.import
  /tmp/instar-scratch-archive/2026-12-07` → **exit 0**,
  "Imported 13932 new prices for instar", stats computed.
- Row counts verified in the scratch DB:
  - `stores`: 1
  - `products`: 13,897 (deduplicated by EAN; 35 rows share barcodes)
  - `chain_products`: 13,932
  - `prices`: 13,932
  - `prices` with `anchor_price`: 13,932
  - `prices` with `available`: 13,932
  - `prices` on sale (`special_price` or `special_sale_type`): 1,543
  - `chains`: 1
- The `cjena.fold_runs` freshness row logged "relation does not exist"
  (best-effort by design, importer exit 0); the scratch DB has no `cjena`
  schema — same on any fresh scratch DB, not an adapter issue.
- Scratch DB + role deprovisioned afterwards. Live cjena DB never touched.

## 7. Project check (task step 6)

`uv run --frozen ruff check && uv run --frozen pytest -q -o addopts=`
→ `All checks passed!` + `835 passed, 6 skipped, 17 warnings in 61.00s`.
No pre-existing failures; no unrelated tests fixed. (Check re-run after the
rebase onto current `gh/main` — see below.)

## 8. Ordering guard (task step 7)

`gh pr list -R bureksirovic-web/cjena-crawler --state open --search "511"`
returned no open PR, but the category-field work is already **merged**:
PR #60 "Add chains.category for NN 101/2026 retail coverage (#511)" merged
2026-12-07T20:44:46Z; issue cjena-hr#511 CLOSED/COMPLETED. The ordering
requirement (category field before adapter) is satisfied a fortiori. The
lane branch was behind `gh/main`; rebased cleanly onto it (no commits of
mine lost — the branch had none before this lane's commit).

## 9. Commit + lane-done (task step 8)

Committed only the owned files: `crawler/store/instar.py`,
`tests/crawler/store/test_instar.py`, `tests/fixtures/instar/*`,
`adapter-instar-report.md`, `evidence/adapter-instar/*`. Pre-commit hook
accepted all of them. Then `lane-done /home/tomi/worktrees/cjena-crawler/adapter-instar --wait`.

Final result: **PR https://github.com/bureksirovic-web/cjena-crawler/pull/61,
CI: GREEN, lane-done printed DONE.** The #503 billing outage did not bite
this run (the build job passed in 37 s).

Two CI-only checks caught issues the local check (`ruff check` + `pytest`)
does not run; both fixed in this lane's owned files:

1. CI `ruff format --check` failed on line length / missing trailing newline
   → reformatted (commit "style: ruff format instar adapter and tests").
2. CI `ty check` failed on `row.pop(None)` against `dict[str, str]`
   (csv restkey) → moved the extras-drop into a `parse_csv_row` override
   that rebuilds the dict without the None key (commit "fix: drop csv
   restkey extras in parse_csv_row; type-check clean (ty)"). `ty check`
   passes locally on the adapter after the fix.

## 10. Deviations

- None material. The first scratch-import attempt failed on the documented
  fresh-DB schema quirk (`SchemaNotCurrent`); fixed by applying the two
  `ops/apply_schema.sh` workaround steps as superuser before the importer
  run (recorded in the evidence file).
- The `cjena.fold_runs` freshness row is skipped on scratch DBs (no `cjena`
  schema there); the importer treats it as best-effort and exits 0.

## 11. Follow-ups

- **Registration pending a registry lane:** `crawler/crawl.py` CRAWLERS entry
  (`InstarCrawler.CHAIN: InstarCrawler`) + import, and the `chain_names`
  entry, are NOT in this lane's owned files. A registry lane must add them.
- Instar publishes one national webshop file; if per-store lists ever appear
  on the index, `get_file_url` already filters by date and takes the highest
  sequence number — extend then.
- CI note (task step 9): the #503 billing outage did NOT affect this run —
  CI ran and passed (build job 37 s). Had it failed at ~2 s with "account
  payments have failed", the lane would be DONE-by-local-checks; the local
  check is green either way.