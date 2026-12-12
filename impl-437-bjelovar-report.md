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