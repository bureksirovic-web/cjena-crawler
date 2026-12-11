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
  reconciled against census addresses individually.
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

## Blockers

None. The proving command is green and the chain is registered.

## Not done (out of scope for this lane)

- No push, no PR, no `lane-done` (per the ticket instructions).
- Census↔published branch reconciliation is recorded as a decision above;
  the individual address matching is follow-up work, not part of the
  adapter.