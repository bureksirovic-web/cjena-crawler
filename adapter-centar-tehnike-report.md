# Centar tehnike adapter — lane report (cjena-crawler issue #516)

Lane: `adapter-centar-tehnike` (worktree `/home/tomi/worktrees/cjena-crawler/adapter-centar-tehnike`,
branch `lane/adapter-centar-tehnike`). Date: 2026-12-07.

## Verdict

DONE: adapter written, 20 parser/index tests pass against two REAL published
files, scratch-DB import verified, project check green, CI GREEN.

PR: https://github.com/bureksirovic-web/cjena-crawler/pull/62
(`lane/adapter-centar-tehnike` → main, "Fixes bureksirovic-web/cjena-hr#516").
lane-done printed `DONE` with `CI: GREEN` (build 42 s, all steps pass). The
#503 account-wide billing outage had cleared by the time this PR's CI ran; the
first push failed CI only on a `ruff format --check` gap (the local lane-check
omits that step), which was fixed and re-pushed — not a billing failure.

## 1. URL verification (step 1)

Index page `https://www.centar-tehnike.hr/cjenik-proizvoda/`:
- `curl -sIL` with a browser User-Agent: **HTTP/2 200**, `content-type: text/html;charset=utf-8`.
- A full GET (660 KB) returned the index; it links **6** CSV files directly
  (2026-12-02 … 2026-12-07), each in its own hashed directory under
  `/upload_data/digital_pricelists/public/web1/<sha256>/<file>.csv`.
- The research sample file `proizvodi-web-webshop-web1-82-20261207T012205.csv`
  is still linked (for 2026-12-07) and direct-downloads with **200**
  (`content-type: text/csv`, `content-length: 1790472`).
- Range GET `bytes=0-500` → **206** partial content; the site accepts the
  default httpx User-Agent too (no UA override needed, matching the tisak
  convention of not faking a browser UA).
- All 6 linked files share the identical header (verified with range GETs,
  ≥2 s apart). No redirect/move detected; the index did not move.

Requests made to the retailer: index page ×3, CSVs ×6 (2 full + 4 range +
1 crawler run) — all polite, ≥2 s apart; the crawler sets `REQUEST_DELAY = 2.0`.

## 2. File format (derived from the real files, not guessed)

- Encoding: UTF-8 **with BOM** (`utf-8-sig`), delimiter `;` (NN 132/2026 shape).
- Header (11 columns, identical in both downloaded days):
  `naziv;sifra;marka;jedinica_mjere;cijena_za_jedinicu_mjere;maloprodajna_cijena;poseban_oblik_prodaje;naziv_posebnog_oblika_prodaje;sidrena_cijena;barkod;dostupnost`
- Prices use a **dot** decimal separator (`404.00`); no comma decimals occur
  in either file (0 of ~33k price cells), but `parse_price` handles both.
- `cijena_za_jedinicu_mjere` is empty on every row → `unit_price` falls back
  to `price` (base contract).
- `poseban_oblik_prodaje` is `ne` on every row of both files (no sale at
  download time); `dostupnost` is `dostupno`/`nedostupno`.
- `sidrena_cijena` is populated on every row, states **no reference date** in
  the header → `ANCHOR_PRICE_DATE = None` (not guessed; NN 132/2026 fixes
  10.9.2026 for non-food goods but the chain's compliance is unverifiable
  from the file — same reasoning as ktc.py).
- 2822 rows (2026-12-07) have an empty `barkod` → fallback barcode
  `centar_tehnike:<sifra>`; `sifra` can be alphanumeric (`alfCom15Ant`).
- One row in each file has a 37-character `sifra` (the chain publishes the
  product name as its code: "Maska HONOR Choice 200 Pro TPU Bijela") and no
  EAN, so the synthetic fallback barcode would be 54 chars > the importer's
  50-char limit (products.ean VARCHAR(50)), and the importer would drop the
  row. The adapter truncates the synthetic barcode to 50 chars; no other
  sifra in either file shares the truncated prefix (checked).
- ~16.5k rows/day; no duplicate `sifra`; all units `kom`; no zero/invalid prices.

NN 101/2026 field mapping (all fields the file carries are mapped):

| file column | product field |
|---|---|
| `naziv` | `product` (required) |
| `sifra` | `product_id` (required) |
| `marka` | `brand` |
| `jedinica_mjere` | `unit` |
| `maloprodajna_cijena` | `price` |
| `cijena_za_jedinicu_mjere` | `unit_price` |
| `sidrena_cijena` | `anchor_price` (**anchor price**, no date) |
| `barkod` | `barcode` |
| `dostupnost` | `available` (BOOL_MAP; #509 stock depends on it) |
| `poseban_oblik_prodaje` | `on_special` → sale flag (#507 fake-sale check) |
| `naziv_posebnog_oblika_prodaje` | `special_sale_type` |

Not published by this chain: category, quantity, `best_price_30`, separate
sale price. On-sale rows carry the published price as both regular and
special price (Konzum/Pet centar shape since NN 132/2026), handled in
`fix_product_data`.

## 3. Fixtures (step 3)

Two REAL files downloaded whole (both < 2 MB, **no trimming**):
- `tests/fixtures/centar_tehnike/proizvodi-web-webshop-web1-82-20261207T012205.csv`
  (1,790,472 bytes, 16,523 rows, 2026-12-07)
- `tests/fixtures/centar_tehnike/proizvodi-web-webshop-web1-79-20261206T012205.csv`
  (1,790,890 bytes, 16,527 rows, 2026-12-06)

Both preserve the UTF-8 BOM and `;` delimiter byte-for-byte (verified with
`od`/`diff` against the downloads). Two days were reachable, so the
30-day-archive limitation does not apply.

## 4. Adapter (step 2)

`crawler/store/centar_tehnike.py`, `CHAIN = "centar_tehnike"`, on the
BaseCrawler pattern (studenedac/lidl/kaufland structure):
- `get_index(date)` parses the index page for `.csv` links, matches the date
  in the file name (`-(\d{8})T(\d{6})\.csv$`), picks the latest export for
  the date; raises ValueError when none (caught in `get_all_products` →
  empty result, a normal gap, not a format break).
- Single national webshop store: `store_id="webshop"`, name "Centar tehnike
  webshop", type "webshop", address Županijska 31, 31000 Osijek (company
  registered seat from the site footer, OIB 95735819993). Not registered in
  `enrichment/stores.csv` (that file is owned by other lanes); the address is
  hardcoded in the adapter like petcentar's WEBSHOP_NAME.
- `parse_csv(text, delimiter=";")` via the standard maps; `REQUIRED_COLUMNS`
  = the 8 NN-required columns; sale flag/name and availability are
  `OPTIONAL_COLUMNS` (warning not abandonment, same convention as bure/
  jadranka_trgovina).

## 5. Tests (step 4)

`tests/crawler/store/test_centar_tehnike.py` — 20 tests, **all pass**:
- both real fixtures parse 100% of rows (no row dropped);
- prices equal the published values (dot decimal);
- unit-price fallback, barcode from file, empty-barcode fallback to
  `centar_tehnike:<sifra>`;
- availability mapping (`dostupno`→True, `nedostupno`→False);
- sale flag: `ne`→no special price; `da`→price stored as special too;
  named sale type propagated;
- anchor price parsed, `anchor_price_date` None, 0-anchor → None;
- required-column violation raises;
- index picking (latest export for the date; missing date raises);
- end-to-end `get_all_products` over mocked index + real fixture (16,523 items).

Proving command: `uv run --frozen pytest -q -o addopts= tests/crawler/store/test_centar_tehnike.py`
→ `20 passed`.

## 6. Scratch-DB import proof (step 5)

Full commands + output: `evidence/adapter-centar-tehnike/scratch-import.txt`.
- Archive for 2026-12-07 produced by instantiating `CentarTehnikeCrawler`
  directly and following `crawl_chain`'s output logic (ChainWriter); **not**
  registered in CRAWLERS. Result: 1 store, 16,523 products, 16,523 prices;
  `stores.csv`/`products.csv`/`prices.csv` per `archive-info.txt`.
- Scratch DB + private role via `tests/_db_provision.provision_scratch`
  (per-run unique names, #193 pattern). Schema completed as superuser with
  the documented `immutable_unaccent` workaround (explicit
  `'unaccent'::regdictionary` cast + pinned `search_path`, then the trigram
  index) and `cjena.fold_runs` created; role made DML-only so the importer's
  `create_tables()` takes the privilege-refused, schema-verified path (the
  real cjena_rw shape).
- Importer run with `DB_DSN` pointing ONLY at the scratch DB:
  **exit 0**, no failed chains.
- Row counts in the scratch DB: chains 1, stores 1, products 16,452 distinct
  EANs, chain_products 16,523, prices 16,523 (all `centar_tehnike`),
  chain_prices 10,511 (the available rows), fold_runs 1. Of the prices:
  3,012 carry a synthetic `centar_tehnike:` fallback barcode (rows with no
  EAN or a short/non-numeric one), 1 is the truncated 50-char barcode,
  6,012 are `available = false`, and all 16,523 have a non-null anchor price.
- Scratch DB + role deprovisioned afterwards. The live cjena DB was never
  touched.

Deviation note: `provision_scratch(with_schema=True)` alone is not enough on
a fresh DB — psql.sql trips the documented unaccent quirk and never creates
the trigram index (tests/_db_provision.py tolerates that error but does not
complete the schema); the proof script completes it as superuser, mirroring
`ops/apply_schema.sh`'s documented role.

## 7. Project check (step 6)

`uv run --frozen ruff check && uv run --frozen pytest -q -o addopts= .`
— see final verdict below; run at commit time.

## 8. Ordering guard (step 7)

`gh pr list -R bureksirovic-web/cjena-crawler --state open --search "511"`
→ PR **#60** "Add chains.category for NN 101/2026 retail coverage (#511)"
(`lane/chain-category`) is **open**. Guard satisfied before lane-done; no
sleep needed.

## 9. Deviations and follow-ups

- **Registration in CRAWLERS/chain_names pending a registry lane**: this lane
  does not own `crawler/crawl.py`. The chain must be added to `CRAWLERS`
  (`"centar_tehnike": CentarTehnikeCrawler`) and to any chain-name list
  before the nightly crawl picks it up.
- `enrichment/stores.csv` has no `centar_tehnike` row; the webshop store's
  details are hardcoded in the adapter (petcentar pattern). If the registry
  lane prefers the store-map, move them there.
- The index page links only ~6 days, though NN 101/2026 requires a 30-day
  archive; older days are not directly reachable (no archive URL found on the
  page). The crawler only needs the current day, so this is a retailer-side
  compliance note, not a blocker.
- CI: GitHub Actions has an account-wide billing outage (#503); jobs fail at
  ~2 s with "account payments have failed". If `lane-done --wait` shows that
  failure, the lane is DONE-by-local-checks.

## Acceptance criteria → proof

1. Published URL reachable, file format derived from real files → §1–2 above
   (curl statuses recorded; header quoted from the real download).
2. Adapter on the existing pattern, all NN fields mapped incl. anchor/sale/
   availability → `crawler/store/centar_tehnike.py`; tests §5.
3. Two real sample files under tests/fixtures/centar_tehnike/ → §3 (whole
   files, < 2 MB, no trimming).
4. Parser tests pass against both fixtures → `uv run --frozen pytest -q -o
   addopts= tests/crawler/store/test_centar_tehnike.py` → 19 passed.
5. Scratch-DB import proof → `evidence/adapter-centar-tehnike/scratch-import.txt`
   (importer exit 0; row counts §6).
6. Project check green → §7 / final message.
7. #511 PR open before adapter PR → §8 (PR #60 open).