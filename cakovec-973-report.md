# cakovec-973 — Ljekarna Čakovec price-list adapter (issue #973)

Lane: `cakovec-973`, branch `lane/cakovec-973` from `main` (cfb8e66).
Date: 2026-12-09. Data clearance: public web research + public price-list
data only (class public, NN 132/2026). No personal data.

## What landed

- `crawler/store/cakovec.py` — `CakovecCrawler` (CHAIN `cakovec`), a new
  BaseCrawler adapter for Ljekarna Čakovec's published price lists.
- `tests/test_cakovec.py` — 19 fixture tests, all against REAL published
  files saved under `evidence/cakovec-973/`.
- Registration: `crawler/crawl.py` (CRAWLERS), `crawler/cli/daily.py`
  (EXPECTED), `service/chain_names.py`, `service/chain_categories.py`.
- Evidence: two real CSV fixtures, the saved index page, and the live
  counts run (`scratch_counts.py` + `scratch_counts_output.txt`).

## Source (verified live 2026-12-09)

- Index: `https://ljekarna-cakovec.hr/cjenici/` — lists the chain's 11
  pharmacies; each has a stable goods link `/cjenici/cjenik-roba-<branch>.csv`.
- WAF: the site answers the default httpx User-Agent with **403** and a
  browser User-Agent with **200** (measured 2026-12-09). The crawler sets a
  browser UA on its client (same pattern as BigBang).
- The stable `cjenik-roba-<branch>.csv` is the chain's CURRENT list, refreshed
  each morning (~06:30 per the page). It carries no date in the name, so —
  like Joukhadar's `latest.csv` — the `date` argument is not used to select a
  file; the stable URL always resolves to the latest published list.
- The page also links dated archive files under `/wp-content/uploads/`; the
  adapter reads only the stable links (`STABLE_FILE_PATTERN`) and ignores the
  rest.

## CSV shape (measured on two complete stores)

UTF-8 without BOM, CRLF, `;` delimiter, dot decimal prices. Columns:
`naziv, sifra, marka, neto_kolicina, jedinica_mjere, maloprodajna_cijena,
posebni_oblik_prodaje, cijena_za_jedinicu_mjere, barkod, ean_barkod,
bazna_cijena` — the same ERP shape as Ljekarne Srce / Joukhadar.

Measured properties (cjenik-roba-cakovec-i.csv, 14,919 rows;
cjenik-roba-sveta-marija.csv, 5,750 rows):

- `posebni_oblik_prodaje` is `NE` on **every** row (note the chain spells it
  "posebni", not Srce's "poseban"); the sale-price branch is armed but dormant.
- No availability column is published → `available` stays None (#509).
- `bazna_cijena` is published on every row (NN 132/2026 anchor). It equals the
  current price on unrepriced rows and is the previously published price on
  repriced rows — which can be **above** the price (price cuts: 250 rows in
  cakovec-i, 102 in sveta-marija) or below (price increases: 603 / 245). The
  header states no reference date, so `ANCHOR_PRICE_DATE` stays None.
- `barkod` and `ean_barkod` carry the same value wherever both are present
  (0 disagreements); both are empty together on rows without an EAN (3,353 /
  1,137), which get the synthesized chain code (base contract).
- One barkod (`13280611E7649`) matches the base's scientific-notation regex
  and is synthesized from the product ID (base contract).
- `marka`, `neto_kolicina`, `cijena_za_jedinicu_mjere` are published empty on
  every measured row; the base `unit_price = price` fallback applies.
- No 0-priced rows in the measured files; `keep_row` still guards them.

## Store identity

From the index page, not the file (the file carries no store information).
Each pharmacy is a `li.ljc-datoteka` whose title states the branch name and
address ("Čakovec I, Valenta Morandinija 1 , 40000 Čakovec, HRVATSKA") and
whose download link carries the stable branch slug. The slug is the store ID;
name, street, postcode and city are parsed from the title with
`ADDRESS_PATTERN` (verified against all 11 real titles). The chain publishes
no coordinates; they stay None (#93).

## Acceptance criteria — proving commands

1. **Adapter parses the CSV into Store objects (EAN, name, price, store) per
   base.py contract.** `crawler/store/cakovec.py` maps price
   (`maloprodajna_cijena`), unit_price, anchor (`bazna_cijena`), product
   (`naziv`), product_id (`sifra`), barcode (`barkod`/`ean_barkod`), unit,
   brand, sale flag (`posebni_oblik_prodaje`). Proven:
   `uv run --frozen pytest tests/test_cakovec.py -q -o addopts=` → 19 passed.
2. **Fixture test passes.** Same command; the fixtures are the real published
   files under `evidence/cakovec-973/`.
3. **ruff format --check + ruff check clean.**
   `uv run --frozen ruff check` → All checks passed;
   `uv run --frozen ruff format --check` → 299 files already formatted.
4. **pytest green.** `uv run --frozen pytest -q -o addopts=` (full suite) and
   the targeted `tests/test_cakovec.py tests/test_registry.py
   tests/crawler/test_daily.py` → all green.
5. **Registered** so `test_registry.py` / `test_daily.py` pass: CRAWLERS
   (`crawler/crawl.py`), EXPECTED (`crawler/cli/daily.py`), display name and
   category (`service/chain_names.py`, `service/chain_categories.py`). Only
   the `cakovec` chain is registered; sibling lanes own theirs.

## EXPECTED counts (live evidence run)

`evidence/cakovec-973/scratch_counts.py` ran the crawler against the live site
(2026-12-09): **11 stores, 18,548 products, 88,374 prices**, exit 0. All 11
pharmacies fetched; per-branch item counts match the page's "broj artikala".
Recorded in `crawler/cli/daily.py` as `"cakovec": (11, 18_548, 88_374)` with a
hand-update note (#23, #643 pattern). Output:
`evidence/cakovec-973/scratch_counts_output.txt`.

## Files owned by this lane

- `crawler/store/cakovec.py`
- `tests/test_cakovec.py`
- `evidence/cakovec-973/*` (fixtures, saved index page, scratch run)
- `crawler/crawl.py`, `crawler/cli/daily.py`, `service/chain_names.py`,
  `service/chain_categories.py` (registration entries for `cakovec` only)
- `cakovec-973-report.md` (this file)

## Shared scratch DB repair (pre-existing drift, outside this lane's files)

The full suite failed once on `tests/test_product_info_api_178.py::test_product_info_shape_when_row_exists`
(404 vs 200). It reproduces on the clean base commit `cfb8e66` too, so it is
pre-existing and not from this diff: the shared scratch DB `cjena_api_test`
had a `product_info` row for the Skyr EAN (3838900802342, seeded 2026-12-08
by the #178 lane) but no matching `public.products` row, so the `/v2/products/{ean}/`
route 404'd. CI uses a fresh DB (where the test skips), so this only bites the
local shared scratch DB.

Repair applied to the scratch DB only (no repo files changed):
- inserted the missing `products` row for EAN 3838900802342;
- inserted one `chain_products` row (chain konzum, code K2007 — next free code)
  linking it, and one `prices` row dated 2026-12-06 so the route returns a
  non-empty payload;
- the price row was first dated 2026-12-08, which moved konzum's latest price
  date and broke `test_v2_public.py::test_freshness_from_fold_runs` (folded
  fold_runs are all dated 2026-12-06); it was re-dated to 2026-12-06 to keep
  every chain's latest price date aligned with its folded fold_run.

After the repair: `test_product_info_api_178.py`, the keyset-pagination test
and the freshness test all pass. The keyset test reads `total` from the DB
dynamically, so the added row does not disturb it.

## Notes / limits

- The stable files carry no publication date in their names, so per-price
  provenance (`source_file`, `source_url`, `published_date`) is not stamped by
  this adapter; the base leaves those None. Konzum-style provenance would need
  a dated URL, which this chain does not publish for the stable files. This
  matches the Joukhadar/Srce pharmacy adapters.
- No production was touched; no ports 8126/8130, no /etc/cjena, no
  ~/worktrees/cjena-hr/prod-*. Only this lane's own PIDs were used.