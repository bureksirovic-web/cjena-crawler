# Farmacia / Atlantic price-list evidence (cjena-hr#965)

Verified live on 2026-12-09 against https://farmacia.hr/cjenik. Public price
list only (NN 132/2026); no personal data.

## Index page

- `https://farmacia.hr/cjenik` returns HTTP 200 for a browser User-Agent and
  HTTP 403 (Cloudflare) for httpx's default one. The adapter sets a browser
  UA on the whole client (same pattern as BigBang, `crawler/store/bigbang.py`).
- The saved index snapshot has the site's public New Relic browser-agent
  telemetry key (`licenseKey":"NRJS-...`) replaced with
  `NRJS-REDACTED-PUBLIC-BROWSER-TELEMETRY`; the gitleaks full-history scan
  flags it as a generic API key (same public-client-telemetry category as the
  accepted Hoću knjigu false positive). Everything else is verbatim.
- The page renders one `div.block.pricelist-section` per store: 117 blocks
  total — 66 regular pharmacies, 50 specialty ("Spec") stores inside shopping
  centres/supermarkets, and 1 webshop (`FARMACIA-SPEC 938`).
- Each block carries the store name (`<strong>`), an address subtitle
  (`<span>&middot; ...</span>`), a `latest.csv` link, and a dated archive of
  ~10 recent files whose names carry the publication date
  (`..._<dir>_<n>_<YYYY-MM-DD>_<HHMMSS>.csv`, ~30-day window).
- The webshop block's current file is the root `https://farmacia.hr/cjenik/latest.csv`
  (no directory); `https://farmacia.hr/cjenik/938/latest.csv` is a 404. The
  adapter parses the links rather than constructing directory URLs.

## CSV shapes

Two shapes are published and both are read (see `crawler/store/farmacia.py`):

- Branch/specialty (`branch001-latest.csv` here): semicolon-delimited, UTF-8
  (no BOM), CRLF. Header:
  `sifra;naziv;vrsta;maloprodajna_cijena;jedinica_mjere;cijena_za_jedinicu_mjere;sidrena_cijena;sidrena_cijena_datum;barkod;dostupnost`.
  `vrsta` is `proizvod` or `usluga` (service rows skipped); `dostupnost` is
  `dostupno`/`nedostupno`; `sidrena_cijena_datum` is an ISO date; `barkod` is
  often empty (~79%), so the barcode is synthesized from the chain product ID.
  Row counts observed: dir 001 = 9,677; dir 250 = 24,423; dir 901 = 5,152.
- Webshop (`webshop-latest.csv` here): comma-delimited, UTF-8, LF, quoted
  fields. Header:
  `naziv,sifra,brend,mjerna_jedinica,cijena_po_mjernoj_jedinici,maloprodajna_cijena,poseban_oblik_prodaje,naziv_posebnog_oblika_prodaje,sidrena_cijena,barkod,dostupnost`.
  Non-Rx only; carries a sale flag (`poseban_oblik_prodaje`, DA/NE) and a sale
  form name; no anchor-date column. Some rows carry price 0.00 (`nedostupno`)
  and are skipped as not-for-sale.

Census correction: the census claimed a "," delimiter "on Farmacia"; that is
true only of the webshop file. The branch files use ";". Recorded here and in
`farmacia-965-report.md`.

## Full-crawl counts (basis for EXPECTED)

A full 117-store crawl on 2026-12-09 (date 2026-12-09, branch archives fall
back to `latest.csv` where no dated file exists) produced:

- stores = 117
- distinct products = 76,908
- price rows = 1,271,634 (no intra-store duplicate (store_id, product_id))

These are the lower bounds registered in `crawler/cli/daily.py` EXPECTED.