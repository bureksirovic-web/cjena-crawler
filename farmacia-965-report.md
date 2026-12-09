# Farmacia / Atlantic adapter — cjena-hr#965

Lane: `adapter-farmacia` (branch `lane/farmacia-965`). Date: 2026-12-09.

## Verdict

DONE. One crawler adapter (`crawler/store/farmacia.py`, `CHAIN = "farmacia"`),
registered in all four registry points, with fixture tests. `ruff format
--check`, `ruff check` and the full pytest suite are green. No production
touched.

## What Farmacia publishes (verified live 2026-12-09)

Index: `https://farmacia.hr/cjenik` (HTTP 200 with a browser User-Agent, 403
Cloudflare for httpx's default — the adapter sets a browser UA on the whole
client, same pattern as BigBang). The page renders one
`div.block.pricelist-section` per store: **117 blocks** — 66 regular
pharmacies, 50 specialty ("Spec") stores inside shopping centres/supermarkets,
and 1 webshop (`FARMACIA-SPEC 938`).

Two CSV shapes, both read by the adapter:

- **Branch / specialty** (`.../<dir>/latest.csv`): semicolon-delimited, UTF-8
  (no BOM), CRLF. Columns `sifra;naziv;vrsta;maloprodajna_cijena;
  jedinica_mjere;cijena_za_jedinicu_mjere;sidrena_cijena;sidrena_cijena_datum;
  barkod;dostupnost`. `vrsta` is `proizvod`/`usluga` (service rows skipped);
  `dostupnost` is `dostupno`/`nedostupno`; `sidrena_cijena_datum` is an ISO
  date; `barkod` is often empty, so the barcode is synthesized from the chain
  product ID.
- **Webshop** (`https://farmacia.hr/cjenik/latest.csv`, root — the webshop has
  no directory; `/cjenik/938/latest.csv` is a 404): comma-delimited, UTF-8,
  LF, quoted fields. Different column set (`brend`,
  `cijena_po_mjernoj_jedinici`, `poseban_oblik_prodaje`,
  `naziv_posebnog_oblika_prodaje`), no `vrsta`, no anchor-date column. Carries
  a DA/NE sale flag; some rows are price 0.00 (`nedostupno`) and are skipped.

Each block links its current `latest.csv` plus a ~10-file dated archive whose
names carry the publication date. The adapter matches the wanted date against
the archive and falls back to `latest.csv` when the branch archive has no file
for that date (the branch archives lag: newest was 2026-11-25 on 2026-12-09
while the webshop published daily).

## Census corrections (recorded for the merge gate)

- The census claimed a "," delimiter "on Farmacia". That is true **only of the
  webshop file**; the branch/specialty files use ";". Corrected here and in
  `evidence/farmacia-965/notes.md`.
- The census said "~66 pharmacies" and "69 branch dirs + specialty stores".
  Verified: 66 regular + 50 specialty directories + 1 webshop = 117 blocks.

## Adapter design notes

- `keep_row` skips `vrsta != "proizvod"` (service rows) and price-0 rows
  (webshop `nedostupno` items), matching the Ljekarne Srce / Prima Pharme /
  Instar precedent.
- `fix_product_data` treats the webshop DA/NE flag and `special_sale_type` as
  a sale signal and stores the price as both regular and special (issue #37
  convention; the fake-sale check #507 reads the flag). Dormant on branches,
  which publish no sale flag.
- `available` is mapped from `dostupnost` (both shapes publish it).
- `anchor_price` from `sidrena_cijena`; the branch shape states the reference
  date per row (`sidrena_cijena_datum`), the webshop states none, so
  `ANCHOR_PRICE_DATE` stays None rather than guessing.
- Store metadata: `store_type` is `pharmacy` for branches/specialty and
  `webshop` for the webshop; street/city/zipcode are parsed from the block
  subtitle (five-digit postcode splits street from city).

## EXPECTED counts (basis)

Full 117-store crawl on 2026-12-09: **117 stores, 76,908 distinct products,
1,271,634 price rows** (no intra-store duplicate `(store_id, product_id)`).
Registered in `crawler/cli/daily.py` as lower bounds; hand-update after the
first production run (#23, #643 pattern).

## Registration

- `crawler/crawl.py`: `FarmaciaCrawler` import + `CRAWLERS` entry.
- `crawler/cli/daily.py`: `EXPECTED["farmacia"] = (117, 76_908, 1_271_634)`.
- `service/chain_categories.py`: `"farmacia": "pharmacy"`.
- `service/chain_names.py`: `"farmacia": "Farmacia"`.

Only the farmacia entries were added; sibling lanes own their own chains.

## Tests

`tests/test_farmacia.py` (9 tests) covers index parsing (branch + webshop
blocks), address parsing, both CSV shapes, the sale-flag fixup, and the full
`iter_stores` path offline (fake `fetch_text`), including the dated-archive
vs `latest.csv` selection. Fixtures are inline real rows (the lane owns only
the adapter and its test file, the same constraint the iNovine/Tisak lanes
worked under), quoted from the files saved under `evidence/farmacia-965/`.

## Evidence

`evidence/farmacia-965/`: `notes.md` (findings + counts),
`cjenik-index.html` (the real index page), `branch001-latest.csv` and
`webshop-latest.csv` (real CSV samples of the two shapes). The saved index
snapshot has the site's public New Relic browser telemetry key redacted
(`NRJS-REDACTED-PUBLIC-BROWSER-TELEMETRY`) so the gitleaks full-history scan
passes; it is public client-side telemetry, the same category as the accepted
Hoću knjigu false positive. Everything else is verbatim.

## Blockers / caveats

- None blocking. The branch archives lag the webshop (newest branch file
  2026-11-25 on 2026-12-09); the adapter's `latest.csv` fallback keeps the
  chain complete on days the branches have not republished, and logs the
  fallback count once per run.
- Data clearance: public web research + public price-list data only (class
  public, NN 132/2026). No personal data.