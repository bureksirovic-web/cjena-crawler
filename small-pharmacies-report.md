# Small pharmacies batch — issue #453 (lane report)

Lane: `lane/small-pharmacies`, worktree
`/home/tomi/worktrees/necesrazbojnice-crawler/small-pharmacies`, base HEAD
`4752ea25`. Parent issue #416; issue #453 (S2, batch of nine single/two-site
pharmacies). Data clearance: public price-list data (NN 132/2026), class
public, ruling owner Tomi 11.12 (census request).

## Verdict

All nine adapters ship in ONE shared module
`crawler/store/small_pharmacies.py` (`SmallPharmacyCrawler` base + one
configured subclass per pharmacy), per the issue's guide. Red-first Natura
test kept (`ModuleNotFoundError` evidence:
`evidence/small-pharmacies/red-first.txt`); the test file now carries 44
offline tests (7 of them failed mid-session during test authoring — the
failures were the tests finding real behavior gaps, documented below). All
four registration files updated; the issue's proving command passes:
`uv run --frozen pytest -o addopts= -q tests/test_{cakovec,istarske,small_pharmacies}.py`
→ 106 passed. `ruff check`, `ruff format --check`, `ty check` green on all
owned files. Full suite `uv run --frozen pytest -q`: 0 failed. No staging /
live-DB work (operator-only); geocoding and the staging load deferred to
#464 per the issue.

## What shipped (per chain)

| chain | store (census) | published shape | rows kept |
|---|---|---|---|
| biofarm | Biofarm, Lučko | XML NN schema | 610 |
| dajkovic | Ljekarna Nikola Dajković, Ribarska 22, Ližnjan | CSV, dated headers | 1451 (1452 − 1 unnamed 0.00) |
| plantak | Ljekarna Plantak, Bana Jelačića 8, Slatina | XML NN schema | 7001 (7011 − 10 empty price) |
| galesic | Ljekarna Branka Galešić, Zagrebačka 104, Vrbovec | fixed dated CSV URL | 5615 |
| kemig4u | Kemig4U, Ulica Antuna Bauera 5, Zagreb | index-discovered CSV | 1113 |
| elbi_medikal | Elbi Medikal, Dugo Selo | XML NN schema | 778 → 775 distinct ids |
| natura | Natura, Zagreb | CSV, BOM + CRLF | 51 |
| gradjevinska_apoteka | Građevinska apoteka, 4. gardijske brigade 81e, Zadar | XML, `id` identity | 289 (292 − 3 empty price) |
| karlovac_svarca | Karlovačka ljekarna Švarča, Ulica Andrije Štampara 2b, Karlovac | fixed dated CSV URL | 2816 |

EXPECTED entries in `crawler/cli/daily.py` are lower bounds from the
2026-12-12 evidence captures, hand-updated after the first full run (#23,
#643 pattern).

## Design decisions (and the precedents they follow)

1. **One shared module, one base class.** The issue's guide requires a
   `SmallPharmacyCrawler` subclass of `BaseCrawler` following istarske.py /
   cakovec.py; each pharmacy is a configured subclass with class attributes
   (FORMAT, FILE_URL, ALLOWED_HOSTS, column maps), not nine copy-pasted
   modules.
2. **Robots.txt gate, fail-closed (salus pattern).** robots.txt is fetched
   per host before the first request and cached; 403/429/≥500/HTTPError fail
   closed (CrawlerBlocked), other 4xx → no rules (RFC 9309), Disallow →
   block. All nine real robots.txt files are captured under
   `evidence/small-pharmacies/robots/` and verified to allow their download
   URLs (test `test_real_robots_allow_the_download_urls`).
3. **Identity (`product_id`)**: the chain's published code (sifra/id/SKU).
   Where empty, fallback order: (a) a valid EAN from the barcode columns,
   (b) a content hash of the row's identifying columns. The content hash
   (sha256 of `|`-joined HASH_FIELDS values, first 16 hex chars) is a NEW
   pattern — no existing adapter had a content-hash fallback; it is
   documented here because it needs reviewer attention. It excludes all
   price columns, so a price change never mints a new product_id; the
   16-char length keeps `<chain>:<hash>` within the 50-char barcode limit
   (#719). Karlovac measures 141 rows without sifra: 118 covered by the EAN
   fallback, 23 by the hash.
4. **Barcode preference (value-based, istarske pattern).** A non-empty,
   valid `ean_barkod` wins over `barkod`; invalid barcodes (Karlovac
   publishes "Đ", "tot") are cleared and the synthesized
   `<chain>:<product_id>` takes their place
   (`USE_CHAIN_ID_FOR_INVALID_GTIN`).
5. **Dated headers (Dajković).** The price column header carries the
   publication date ("Cijena za jedinicu mjere na dan 11. 12. 2026.") and the
   anchor column a reference date ("Bazna cijena na dan 10. 9. 2026."); both
   are matched by regex (the dates change between publications), renamed to
   stable NN names, and the dates are taken from the groups — `parse_anchor_date`
   does not accept the chain's spaced format ("12. 12. 2026."), so the header
   regex groups build the dates directly (tested for both the issue's date
   variant and the capture's). The anchor date lands as `anchor_price_date`;
   the price-header date lands as `published_date` (#581, taken, never
   guessed).
6. **Kemig4U index discovery.** The chain publishes dated .csv/.xlsx pairs;
   the adapter fetches `/cjenik/` (verified live, 20 links), picks the
   latest `.csv` on the chain's own host (`_is_chain_url`: https, ALLOWED_HOSTS,
   no userinfo, default port only), and reads the publication date from the
   file name. An index without a .csv link blocks the chain (no stale file).
   Availability vocabulary "Na zalihi"/"Nema na zalihi" extends the base's
   TRUE/FALSE sets.
7. **Fixed dated URLs.** ljekarne.hr (Galešić) and karlovackaljekarna.hr
   answer their index with 403 (Cloudflare), so the adapters pin the exact
   dated download URLs captured 2026-12-12; publication dates are parsed
   from the URL (Galešić `_17_20261204_`; Karlovac `27_11.12.2026`). The
   first full run will show whether the sites rotate these URLs; the daily
   EXPECTED check will flag it.
8. **XML `generated` attribute → `published_date`** (#581) for all four XML
   chains; `parse_xml_content` skips rows without a price and drops
   unparsable ones, logging each skip.
9. **BOM stripping.** Three captures carry a UTF-8 BOM; the base `read_csv`
   leaves it on the first column name and fails the column check, so the
   adapter strips it (test `test_read_csv_strips_the_bom`).
10. **Sale flags** (istarske/vukovic convention): Galešić `posebni_oblik_prodaje`
    DA rows (423, all `naziv_posebnog_oblika` "akcija") and Građevinska
    "akcija" rows (21) get `special_sale_type`; when the chain flags a sale
    but publishes no special price, `special_price` = the published price
    (`fix_product_data` override).
11. **Karlovac anchor date**: the dated anchor column header
    ("Cijena na 10.9.2026.") is taken as `ANCHOR_PRICE_DATE` class attr
    (#581, taken, not guessed); measured rows confirm anchor_date 2026-09-10.
12. **Politeness**: `REQUEST_DELAY = 1.0` (the ticket's floor, ≥1 s/request;
    the base's per-IP 120/min public limit untouched), browser User-Agent,
    robots honored (see 2). All nine robots files + all nine price lists
    captured and verified (evidence `capture-log.txt`).

## Accepted losses (documented, not bugs)

- **Elbi**: 778 published rows → 775 distinct product_ids. Three
  duplicate-name pairs collapse: Đumbir u prahu (true duplicate, identical
  prices — loss is exact), Jastučić (8.50 vs 6.84) and Stolica (47.50 vs
  56.00) differ in price; the feed carries no sifra and no barcodes, so the
  content hash gives them shared identities and ChainWriter keeps the first
  row (#65). The differing prices are the data's own ambiguity, not an
  adapter bug; the issue's own census row shows Elbi publishes no identity
  columns at all.
- **Plantak**: 2920 rows without sifra; the EAN fallback covers part, the
  rest falls to the content hash. The 10 empty-price rows (measured: none
  carries a unit price) are dropped by keep_row — no price, no record.
- **Dajković**: the unnamed row with price 0.00 is dropped by keep_row
  (price must be > 0, the cakovec rule).
- **Građevinska**: 3 empty-price rows dropped by keep_row.

## Census vs published sites (note for the operator)

The census (2026-12-11) lists Plantak with 4 pharmacy rows (2 in Slatina +
Čađavica + Voćin) and Biofarm twice (same address, two OSM nodes). The issue
says one store per chain, and every published site serves one site-wide list
with no branch metadata; the adapters therefore yield exactly one store per
chain, store_id = chain code. Biofarm store_id is pinned "biofarm" per the
dedupe ruling (`evidence/small-pharmacies/biofarm-dedupe.txt`). Census rows
with no published list (Plantak Čađavica/Voćin) add no branch — same
treatment as marusic (#447). If the operator wants per-branch stores, the
published files carry no branch token to split on; that is a census-side
decision, not an adapter one.

## Census store metadata used (from pharmacies-20261211/pharmacies.csv)

- Biofarm — Lučko (census town_id 3207 "Lučko"; store city "Lučko"), no
  street/postcode; two census rows, same OSM node family.
- Dajković — census name typo "Lljekarna Nikola Dajković"; owner form
  "Ljekarna Nikola Dajković, mr.pharm." adopted (owner ruling per the
  census); Ribarska ulica 22, 52203 Ližnjan.
- Plantak — Ljekarna Plantak, Bana Jelačića 8, 33520 Slatina (sjedište row).
- Galešić — Ljekarna Branka Galešić, mr.pharm., Zagrebačka 104, 10340 Vrbovec.
- Kemig4U — Ulica Antuna Bauera 5, Zagreb (census gives no postcode for this
  row; left empty rather than guessing 10000).
- Elbi Medikal — Dugo Selo, no street/postcode.
- Natura — Zagreb, no street/postcode.
- Građevinska apoteka — 4. gardijske brigade 81e, 23000 Zadar.
- Karlovačka ljekarna Švarča — Ulica Andrije Štampara 2b, 47000 Karlovac.

All `lat`/`lon` = None (#93 precedent: coordinates are never invented;
geocoding deferred to #464). `store_type` = "pharmacy".

## Do-not-change compliance

Public per-IP 120/min untouched; cjena_ro SELECT-only (no DB work in the
lane); no DB_DSN fallback; golden search ids/order untouched;
availability/freshness contracts untouched; `service/basket_opt.py`
untouched; prod units/ports/`/etc/cjena` untouched; `demo-frozen-20261207`
untouched. No new Croatian prose strings in code (Croatian store names are
census data, allowed). Staging/live-DB work operator-only.

## Evidence

`evidence/small-pharmacies/`: nine price-list captures + nine robots.txt
(`robots/`), `capture.py`, `capture-log.txt`, `red-first.txt`,
`smoke-parse.py` (offline parse harness; its output is the source of the
EXPECTED lower bounds), `biofarm-dedupe.txt`, `galesic-coords-verification.txt`,
`gradjevinska-sku-audit.txt`, `vocab-check.py`, `census-sample/` (truncated
census .txt files kept for provenance).

## Tests

`tests/test_small_pharmacies.py` — 44 tests, all offline (no network), run
against the real captures and mocked HTTP (httpx.Response + monkeypatch, the
salus pattern). Coverage: per-chain parse counts and field contracts (Dajković
dated headers + anchor date; Galešić sale rows; Kemig4U availability
vocabulary + per-row anchor dates; Karlovac retail/unit prices, invalid
barcodes, sifra-missing rows; Građevinska id identity; Elbi hash collapse;
Plantak empty-price drops); product-id fallback chain (EAN over hash, hash
stability across price changes, barcode-length limit); robots (allow/disallow/
403/429/5xx/404, fail-closed); politeness floor; Kemig4U index discovery
(latest .csv picked, no-links blocks); iter_stores (one store per chain,
metadata, lat/lon None; download failure / empty parse / robots disallow all
mark the chain incomplete); provenance (#581: source_url, source_file,
published_date); BOM stripping.