# ljzz-430 report — Ljekarne Zagrebačke županije crawler adapter

**Ticket:** bureksirovic-web/necesrazbojnice-crawler#430 — "[S2][pharmacy]
Ljekarne Zagrebačke županije: add a crawler adapter for their published
price lists (22 pharmacies in census)."
**Verdict:** DONE.
**Branch:** `lane/ljzz-430` (worktree `/home/tomi/worktrees/necesrazbojnice-crawler/ljzz-430`, based on `5127d8f`).

## What was built

A new price-list crawler adapter, `crawler/store/ljzz.py` (`LjzzCrawler`),
for the chain's published per-branch price lists on
`https://shop.ljekarne-zz.hr/ljzz-cjenici/` (NN 132/2026). It is
registered in `crawler/crawl.py` (`CRAWLERS`), given a display name in
`service/chain_names.py` ("Ljekarne Zagrebačke županije") and a category
in `service/chain_categories.py` ("pharmacy"), and added to the daily
completeness gate `crawler/cli/daily.py` (`EXPECTED`). CHANGELOG entry
under `[Unreleased]`.

Both published file schemas are parsed with one set of presence-based
column specs:

- **Current "ROBA" schema** (files from 2026-12-02): 11 columns incl.
  `ean_barkod`, `bazna_cijena` (the NN 132/2026 anchor price; no reference
  date is published, so `ANCHOR_PRICE_DATE` stays None).
- **Legacy schema** (files up to 2026-12-01, e.g. the ticket's sample):
  10 columns incl. `dostupnost` (NN 101/2026 availability) and
  `sidrena_cijena_datum` (the anchor reference date, per row).

The presence-based specs pick the anchor column per file
(`bazna_cijena` or `sidrena_cijena`); a file with neither fails the column
check.

## Binding implementation decisions

- **Branch identity uses the stable `Pxx` branch codes** published in the
  file names (`P01`–`P23`, `P17` absent), as the store IDs. The census
  count (22) alone cannot establish branch identity: the census holds the
  Zagreb headquarters (no published branch) and a "Zagrebačka 9" address
  that matches no published file, while the published set holds P23 Križ
  which the census rows do not cover. Published branches must be
  reconciled against census addresses individually — done below.
- **Store names use the town the chain publishes in its tab labels**
  ("p04 - Mraclin", "p10 - Strmec", "p15 - Zelina", "p19 - Rude"), which
  differ from the address city for some branches; the address city is
  kept as the `city` field.
- **Barcode preference follows the Istarske rule:** `ean_barkod` over
  `barkod` when the former carries a value (measured 2026-12-11 on the P01
  ROBA file: of the rows carrying both, 11 disagree and the `ean` is the
  valid EAN-13 while the `barkod` is not). Rows with no barcode get the
  synthesized `ljzz:<sifra>` code.
- **`USE_CHAIN_ID_FOR_INVALID_GTIN` is on:** a barcode that is not a valid
  GTIN is replaced by the chain product ID (#416 pattern, as Farmacia and
  Ljekarne SMŽ).
- **Non-pharmacy locations are excluded** from fixed-pharmacy coverage by
  the `Pxx` requirement: the central warehouse (CENTRALNO-SKLADISTE, 033),
  the mobile pharmacy (MOBILNA-LJEKARNA-1, 060) and Bioteka Zaprešić (101)
  carry no branch code. The `_USLUGA_` services lists (a four-column list
  without `sifra`) are skipped, the Istarske convention.
- **Coordinates are never invented** (#93): `Store.lat`/`lon` stay None.
- **Date selection:** the requested date selects the file published on it
  (latest timestamp wins when several exist for one date). A day the chain
  published nothing is a **normal empty gap** — no stores yielded, chain
  not marked blocked — surfaced by the daily completeness gate, not
  papered over by fetching another day's list. A branch file that fails to
  download or to parse marks the chain incomplete (blocked flag +
  `CrawlerBlocked`); stores yielded before it are kept.
- **Rows without a valid price are rejected** (logged) in `keep_row`, so no
  product is emitted without a valid price (PR #213, the Čakovec rule).
- **Politeness:** `REQUEST_DELAY = 1.0` s; robots.txt (verified 2026-12-11)
  disallows only `wp-content/uploads/*`, `wp-admin/*` and the add-to-cart
  query — the crawler requests only `/ljzz-cjenici/` and `/cjenici/*.CSV`,
  all allowed. Only links resolving to exactly `shop.ljekarne-zz.hr` over
  HTTPS are accepted. The default httpx User-Agent is served HTTP 200, so
  no browser UA is needed.

## Census ↔ published branch reconciliation (binding decision)

The census (`pharmacies-20261211/pharmacies.csv`, owner "Ljekarne
Zagrebačke županije", 22 rows) was reconciled against the 22 published
branches **individually**, by address, as the implementation decision
requires. The adapter crawls the published branches (stable `Pxx`
identifiers); census rows that match no published file are recorded, not
fabricated into stores.

**Published branches matching a census row (street + number):** P01, P02,
P03, P05, P06, P07, P08, P09, P10, P11, P12, P14, P16, P18, P19, P20, P21
(17 branches).

**Published branches whose census match differs in detail (4):**

- **P04** — published "Braće Radića 89, Mraclin 10410 Velika Gorica";
  census row "Mraclin, Braće Radića 89, 10419 Vukovina". Street + number
  match; the census place is Vukovina (10419), the published town Mraclin
  (10410, City of Velika Gorica) — adjacent settlements.
- **P13** — published "Školska 2, 10412 Donja Lomnica"; census row
  "Školska 24 2, 10412 Donja Lomnica" (ljek. depo). Street matches; the
  house number differs (published 2 vs census "24 2", which reads as
  building 24 unit 2 or a data-entry error).
- **P15** — published "Zagrebačka ulica 62, 10380 Sveti Ivan Zelina";
  census row "Zagrebačka 62, 10382 Donja Zelina". Street + number match;
  place/postcode differ (published Sveti Ivan Zelina 10380 vs census
  Donja Zelina 10382).
- **P22** — published "Donjozelinska 109, 10382 Donja Zelina"; the census
  place + postcode match that row but its street is "Zagrebačka 62"
  (which matches P15's street). The two rows' street/place details are
  evidently crossed in the census.

**Published branch with no census row (1):** P23 Križ ("Ulica Zdenka
Tomićeka 9, 10314 Križ") — Križ is not in the census town list.

**Census rows with no published file (2):**

- sjedište: "Ul. Grada Vukovara 72/5, 10000 Zagreb" — the headquarters,
  which publishes no price list.
- "Zagrebačka 9, 10380 Sv.Ivan Zelina" — matches neither P15 (Zagrebačka
  ulica 62) nor P22 (Donjozelinska 109).

Conclusion: 21 of 22 census rows map to a published branch (17 exactly,
4 with the detail differences above); the headquarters and "Zagrebačka 9"
have no published file; P23 Križ is published but not in the census. All
22 published branches are crawled under their stable `Pxx` IDs.

## Red-pin discipline

`tests/test_ljzz.py::test_real_csv_preserves_prices_availability_and_sku`
was written first and confirmed RED (`ModuleNotFoundError: No module named
'crawler.store.ljzz'`) before any adapter code existed. It pins the
ticket's exact seven-row legacy sample: 7 products, all `available=False`,
`C004276` → barcode `5021791988761` / price `34.34`, `C048662` → barcode
`ljzz:C048662` / price `19.17`, `C040420` → unit `1 KG` / unit_price
`78.05` / price `9.99` / no anchor.

## Proving command

```
uv run --offline --frozen --no-sync python -B -m pytest -p no:cacheprovider -q \
  tests/test_cakovec.py tests/test_istarske.py tests/test_ljzz.py
```

Result: **76 passed** (test_cakovec + test_istarske + test_ljzz; 14 of the
76 are the ljzz tests).

## Evidence

- `evidence/ljzz/` — the saved index page (`index-20261211.html`), the
  BIOTEKA legacy file and the P01 Velika Gorica ROBA file, all fetched
  2026-12-11 from the published index (byte-identical to the live files).
- `evidence/ljzz-430/scratch_counts.py` + `scratch_counts_output.txt` — a
  read-only live run of the adapter against the chain's published lists
  (newest published date, 2026-12-10): **22 stores, 23,505 unique
  product_ids, 110,002 price rows**, 0 failed downloads. These are the
  counts pinned in `daily.py` `EXPECTED["ljzz"]`.

## Staging geo / price check (deferred, documented)

The guide's edge case asks to "verify staging prices and coordinates per
branch through `ops/geo_backfill.py:301`". That is a staging-database
operation (`_run_backfill` reads the pending stores from the staging DB
and geocodes them), and this lane has no database access (no psql /
createdb, reserved ports off-limits), so the staging load was skipped, as
the Codex guide run also recorded. What is verified here instead:

- **Coordinates:** the chain publishes none, so `Store.lat`/`lon` stay
  `None` for all 22 branches and a test pins it (`lat is None`,
  `lon is None`). No coordinate is invented (#93,
  `crawler/store/models.py:65–71`). When the staging load does run,
  `ops/geo_backfill.py` will geocode the branches from their published
  addresses; until then their coordinates are absent by design, not by
  omission.
- **Prices:** the live evidence run (`evidence/ljzz-430/`) parsed all 22
  branch files with 0 failed downloads and 110,002 price rows, every row
  carrying a valid positive retail price (rows without one are rejected in
  `keep_row`). The per-branch price counts are in the evidence transcript.

## Towns-117 fixture refresh (pre-existing blocker, fixed in this lane)

`tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`
failed on `main` before this lane (verified failing identically on base
`5127d8f` in a throwaway worktree): the live cjena-hr register
(`data/towns.csv`) gained a `status` column beyond the whitelisted
additive `non_spatial`, and one name value drifted. This is rig-only (the
absolute job-checkout path is absent on CI runners, so the test skips
there and CI is unaffected) and was already tracked by crawler#413 /
#427.

The lead approved widening this lane's ownership to fix it (commit
`de1a81b`): the fixture `evidence/towns-117/towns-117-fix.csv` was
regenerated from the current register (pure reorder, 6789 rows unchanged)
and the tolerated additive-column set widened to
`{'non_spatial','status'}`. `status` was measured to be genuinely additive
(6788/6789 rows empty, marks 1 retired town, no existing column changed),
so the widening is safe and local and keeps the pure-reorder invariant at
full strength for the original 8 columns. This diff is **not** part of the
ljzz adapter itself; it only unblocks the lane project check.

## Blockers

None. The proving command is green, the chain is registered, and the
pre-existing towns-117 blocker is fixed in-lane (above).

## Out of scope for this lane

- Staging DB load + `ops/geo_backfill.py` coordinate check (no DB access
  in this lane; documented above, deferred to the staging operator).
- No merge: the lead runs the Luna review loop and the merge loop.