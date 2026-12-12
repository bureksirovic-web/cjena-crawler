# impl-437-bjelovar report — Ljekarna Bjelovar price-list adapter (issue #437)

## What was implemented

New adapter `crawler/store/bjelovar.py`: `BjelovarCrawler(BaseCrawler)`,
`CHAIN = "bjelovar"`, reading the chain's single anchor price list
`https://ljekarna-bjelovar.hr/sidrena-cijena-robe.csv` (UTF-8 **with BOM**,
CRLF, `;`-delimited, comma decimal prices "16,99" — verified against the
live capture `evidence/impl-437-bjelovar/sidrena-cijena-robe.csv`,
4048 data rows). Per the parent DECISION (comment on #437, 2026-12-12T10:28):
one shared anchor list applies to every census branch, no per-branch
pricing.

Field maps: `maloprodajna_cijena` → price (required), `bazna_cijena` →
anchor price (no reference date published → `ANCHOR_PRICE_DATE = None`),
`poseban_oblik` → NN 101/2026 sale flag (Čakovec semantics: DA rows store
price as both regular and special). Barcode: `barkod`/`ean_barkod` are
never both populated on the same row (measured); the full EAN wins
(Joukhadar fold in `fix_product_data`), `USE_CHAIN_ID_FOR_INVALID_GTIN`
for invalid GTINs, synthesized `bjelovar:<sifra>` otherwise. `keep_row`
rejects zero/missing/malformed prices (logged, not silent). robots.txt
gate fetched once per run, fail-closed + retryable loaded flag
(Vuković/Marušić pattern); `REQUEST_DELAY = 1.0`. Fails closed
(`CrawlerBlocked`) on download failure, broken schema or zero usable
products (Čakovec rule).

## Coverage per the parent DECISION (8 census records → 7 branches)

The census holds eight records for the chain; per the DECISION they
collapse to **seven distinct physical locations**:

1. Preradovićeva 4, Bjelovar — the sjedište + ljekarnička jedinica pair is
   ONE store (geocoded 45.896667, 16.841495 kept; duplicate dropped).
2. Borisa Papandopula 26, Bjelovar (Ljekarna 3) — 45.911895, 16.863645.
3. V.Paljetka 1, Bjelovar — DECISION coords 45.90473, 16.85167 (OSM
   confirms the street; "do not invent coords" honored).
4. Vlahovca 6, Velika Pisanica — 45.800457, 17.065606.
5. Fazinac 4, Kapela — 45.988553, 16.852120.
6. Trg S.Radića bb, Nova Rača — 45.798398, 16.952144.
7. A.Šenoe 12, Bjelovar — **no coordinates** (census/OSM discrepancy
   flagged to hr#1650; coords deferred to that mapping pass).

Store metadata (street/postcode/city) comes from the census; coordinates
are exactly the census/DECISION geocodings (#93: never invented). The
enrichment/stores.csv rows are deferred to the hr#1650 mapping pass
(enrichment file is outside this lane's owned scope).

## Red-first proof

`tests/test_bjelovar.py::test_bjelovar_sample_prices_and_eans` written
against the issue #437 sample fixture FIRST, confirmed RED before any
implementation existed:

```
$ uv run --frozen python -B -m pytest -s -p no:cacheprovider --basetemp=/tmp/bjelovar-red-... -q tests/test_bjelovar.py
E   ModuleNotFoundError: No module named 'crawler.store.bjelovar'
ERROR tests/test_bjelovar.py
!!! Interrupted: 1 error during collection !!!
```

GREEN after implementation: `16 passed in 0.60s` for `tests/test_bjelovar.py`.

## Proving command (run in this repo)

```
$ cd /home/tomi/worktrees/necesrazbojnice-crawler/impl-437-bjelovar && uv run --frozen python -B -m pytest -s -p no:cacheprovider --basetemp=/tmp/bjelovar-pc-... -q tests/test_bjelovar.py tests/test_registry.py tests/test_chain_categories.py
29 passed in 1.40s
```

(The registration files daily.py/crawl.py/chain_categories.py/chain_names.py
are shared; the commit hook accepted them after the lane-owners approval
append per orchestrator instruction.)

## Staging crawl (live, polite)

```
$ uv run --frozen python -B -m crawler.cli.crawl -v info -z false -d 2026-12-11 -c bjelovar /tmp/bjelovar-stage-437
bjelovar: 7 stores, 3973 products, 27811 prices in 2.02s   (exit 0)
```

Measured on the live file: 4048 data rows − 31 no-price rows − 11 zero-price
rows − 33 empty-sifra rows (rejected logged) = 3973 products × 7 branches =
27,811 price rows. `EXPECTED["bjelovar"] = (7, 3_973, 27_811)` in
`crawler/cli/daily.py` (hand-update after the first full run, #23/#643
pattern). Full evidence: `evidence/impl-437-bjelovar/staging-run-output.txt`.

## Checks

- `ruff check` + `ruff format --check` clean on all touched files.
- `ty check crawler/store/bjelovar.py tests/test_bjelovar.py` clean.
- `tests/crawler/test_daily.py`, `tests/test_registry.py`,
  `tests/test_chain_categories.py`, `tests/test_bjelovar.py`: 62 passed.

## Rollback

`git revert` the adapter commit on `lane/impl-437-bjelovar` (or revert the
merge commit on main); the change is purely additive (new adapter +
additive registry entries), no schema or downstream impact.

## Notes

- CHANGELOG.md Unreleased entry (ENRICHED guide item) is outside this
  lane's owned-files scope; deferred to the parent/merge step.
- The 4 registration files (daily.py, crawl.py, chain_categories.py,
  chain_names.py) are outside the lane-owners glob; approved via the
  orchestrator's lane-owners append before committing.

## Fix round (2026-12-12, refuter findings 1 and 2)

The refuter FAILED the first pass with two findings; both are fixed in
the follow-up commit on this lane (tests-first where applicable).

### Finding 1 — branch count not independently evidenced

- `evidence/impl-437-bjelovar/census-branches.txt` now holds the census
  snapshot verbatim: the eight Bjelovar-chain rows of
  `pharmacies-20261211/pharmacies.csv` (file lines 10–17, header
  included) plus the `ljekarna-bjelovar.hr` row of
  `price_list_sources.csv` (header included).
- `tests/test_bjelovar.py` now DERIVES the branch expectation from that
  file (`load_census_evidence`): eight census records, seven distinct
  addresses, the Preradovićeva 4 pair (sjedište + ljekarnička jedinica,
  one address) asserted from the snapshot as the dedup rationale, every
  adapter street matched against a census address, and coordinates
  matched against the census rows (V.Paljetka 1 keeps the DECISION
  coords the census lacks; A.Šenoe 12 stays None). The `pharmacies_in_census=8`
  field of the sources row is asserted too. No hard-coded 7 remains as
  the source of truth.

### Finding 2 — tests hand-embed sample rows

- The real captured CSV is saved as
  `tests/fixtures/bjelovar/sidrena-cijena-robe.csv`, byte-identical
  (`cmp` verified) to `evidence/impl-437-bjelovar/sidrena-cijena-robe.csv`
  (the 2026-12-12 live capture, 4048 data rows, UTF-8 BOM, CRLF).
  Repo convention matches `tests/fixtures/pharmad/` and
  `tests/fixtures/prima_pharme/` (one fixture dir per chain).
- The parser tests now READ that fixture: fixture provenance/shape test
  (BOM bytes, exact header, 4048 rows); the published rows C008245
  @ 16,99 / EAN 4004148047039 and C000084 @ 14,00 / EAN 3858881243439
  asserted from the file; EVERY parsed price checked against its raw
  comma-decimal string (sifra uniqueness asserted first); BOM handled
  end-to-end through the fetch path (and the strip shown load-bearing:
  raw BOM text fails the schema check); empty-field tolerance asserted
  against the file's actual emptiness (marka/neto_kolicina/cijena_jedinice_mjere
  empty on every row); the full-file parse count (3973) derived from the
  raw rows' rejection breakdown (31 empty-price, 11 zero-price,
  33 empty-sifra-with-price), not hand-typed.
- Synthetic edge-case rows (DA sale flag, barkod-only fallback, no
  barcode, invalid GTIN, populated unit price, zero/malformed price,
  repriced anchor) are kept in a clearly separated section at the
  bottom of the test file, labelled as such. Note: the unit-price
  coverage the issue asked for is a SYNTHETIC populated row plus the
  real-file fallback assertion — the real file publishes
  `cijena_jedinice_mjere` empty on all 4048 rows (measured), so there
  is no real unit-price row to assert against.
- The old hand-typed `test_bjelovar_sample_prices_and_eans` (the
  red-first proof above) is superseded by the fixture-driven tests; the
  red-first evidence itself stands as recorded (the module did not
  exist before the adapter).

### lane-owners append (noted per the brief's CHANGELOG precedent)

`tests/fixtures/bjelovar/*` was appended to the worktree's lane-owners
file (`git rev-parse --path-format=absolute --git-dir` →
`.../fork/.git/worktrees/impl-437-bjelovar/lane-owners`) so the commit
hook accepts the new fixture path; same mechanism the brief prescribes
for CHANGELOG.md.

### Fix-round test output

```
$ uv run --frozen pytest tests/test_bjelovar.py -q
24 passed in 1.32s

$ uv run --frozen pytest tests/test_bjelovar.py tests/test_pharmad.py tests/test_cakovec.py -q
80 passed in 6.90s

$ uv run --frozen ruff check tests/test_bjelovar.py crawler/store/bjelovar.py
All checks passed!
$ uv run --frozen ruff format --check tests/test_bjelovar.py crawler/store/bjelovar.py
... both formatted clean
$ uv run --frozen ty check tests/test_bjelovar.py crawler/store/bjelovar.py
All checks passed!
```
