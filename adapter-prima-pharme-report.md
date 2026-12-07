# Prima Pharme price-list adapter — lane report (issue bureksirovic-web/cjena-hr#530)

**Verdict: DONE.** Adapter implemented, parser tests green against two real
published files, scratch-DB import proven (exit 0), ruff clean.

## 1. URL verification (step 1)

- `https://ljekarne-prima-farmacia.hr/cjenik-proizvoda/` — **HTTP 200** (browser UA,
  2026-12-07). Census research confirmed: the page links per-store daily CSVs.
- The page is a Nuxt app; CSV links are plain `<a href>` anchors (6 per page,
  "Preuzmi CSV" text). Older dates are behind `?archive_page=N` pagination
  (page 2 verified: HTTP 200, 6 more files, same store).
- Each export publishes two files: `proizvodi-…csv` (products) and
  `usluge-…csv` (services). Only the products files are read.
- Store info: the file name encodes the chain's registered seat —
  `…-hrvatskih-velikana-19-21276-vrgorac-web-…csv`. The site footer confirms:
  Hrvatskih velikana 19, 21276 Vrgorac, OIB 55199637900. One location; the
  webshop serves the whole country (phone +385 21 674 358, Split-Dalmatia).
- Census claim "~6.7k SKUs" re-verified: 6743 data rows in the 2026-12-07 file.
- All requests used a browser UA with ≥2 s delays (`REQUEST_DELAY = 2.0`).

## 2. File format (derived from the real files, not guessed)

UTF-8 **with BOM**, `;` delimiter, header row, 11 columns:

```
naziv;sifra;marka;jedinica_mjere;cijena_za_jedinicu_mjere;maloprodajna_cijena;poseban_oblik_prodaje;naziv_posebnog_oblika_prodaje;sidrena_cijena;barkod;dostupnost
```

This is the same NN 132/2026 shape as Centar tehnike (same CMS plugin family):
one price column (`maloprodajna_cijena`, dot decimals), DA/NE sale flag
(`poseban_oblik_prodaje`), sale name (`naziv_posebnog_oblika_prodaje` =
"Snižena cijena"), no separate sale-price column, anchor price
(`sidrena_cijena`) with **no reference date in the header** →
`ANCHOR_PRICE_DATE = None` (not guessed), availability
(`dostupnost` = dostupno/nedostupno).

Data quirks found in the fixtures (2026-12-02 and 2026-12-07):

- 4 rows per file have price 0.00 — free items bundled with a purchase
  ("GRATIS", "poklon pri kupnji"). Skipped via `keep_row` (Bipa precedent).
- 1300/1297 rows have empty `barkod` → fallback `prima_pharme:<sifra>`
  (base contract). Max real barcode length 13, max sifra length 7, so no
  truncation needed (unlike Centar tehnike).
- 7 rows have non-numeric "barcodes" (e.g. `UZTD64`, `)01=037601654`) — kept
  as published.
- Some product names carry a trailing non-breaking space (U+00A0); the parser
  strips whitespace (base contract).
- 928 rows where anchor ≠ current price (sale rows); all sale rows have
  `poseban_oblik_prodaje=da` and the name "Snižena cijena".
- No duplicate `sifra`; all rows have naziv/sifra/marka/jedinica_mjere/cijene.

## 3. Adapter (step 2)

`crawler/store/prima_pharme.py`, `CHAIN = "prima_pharme"`, on BaseCrawler:

- `PRICE_MAP`: price ← maloprodajna_cijena, unit_price ←
  cijena_za_jedinicu_mjere, anchor_price ← sidrena_cijena.
- `FIELD_MAP`: product ← naziv, product_id ← sifra, brand ← marka, unit ←
  jedinica_mjere, barcode ← barkod, special_sale_type ←
  naziv_posebnog_oblika_prodaje. quantity/category not published.
- `BOOL_MAP`: available ← dostupnost, on_special ← poseban_oblik_prodaje
  (#507 fake-sale check and #509 stock search depend on these; both mapped).
- Sale rows: published price stored as both regular and special price
  (issue #37 shape, same as Centar tehnike/Bipa).
- Store details parsed **from the file name** (street/number/zipcode/city),
  not hardcoded; unparseable names fall back to an empty-detail store so
  prices are never lost. `store_id` = address slug (stable across days; the
  export counter is not part of it).
- `get_index` walks `?archive_page=N` up to 3 pages (18 days back) and picks
  the latest export per store for the wanted date; only `proizvodi-` files.
- `iter_stores` is a generator (matches the crawl_chain contract).
- Not registered in `crawler/crawl.py` — the registry lane owns that file
  (follow-up below).

## 4. Fixtures (step 3)

Two REAL published files, whole (each < 2 MB, no trimming needed):

- `tests/fixtures/prima_pharme/proizvodi-webshop-hrvatskih-velikana-19-21276-vrgorac-web-59-20261207T011617.csv` — 784 906 bytes, 6743 rows, 2026-12-07.
- `tests/fixtures/prima_pharme/proizvodi-webshop-hrvatskih-velikana-19-21276-vrgorac-web-44-20261202T011617.csv` — 779 720 bytes, 6739 rows, 2026-12-02.

## 5. Tests (step 4)

`tests/crawler/store/test_prima_pharme.py` — 26 tests, all green:

- Price/unit-price/barcode/availability/sale/anchor mapping pinned against
  **both** fixtures (row counts recomputed independently from raw CSV, gift
  rows excluded; prices compared to published values; product ids/names;
  sale rows carry "Snižena cijena" and special_price == price).
- Synthetic rows: unit-price fallback, barcode fallback, zero anchor → None,
  zero-price gift skip, missing required column raises.
- Index paths mocked: latest-export selection, usluge files excluded,
  pagination to older dates, missing date → no stores (normal gap),
  end-to-end store assembly.

Proving command:

```
uv run --frozen pytest -q -o addopts= tests/crawler/store/test_prima_pharme.py
→ 26 passed in 2.07s
```

## 6. Ordering guard (step 7)

```
gh pr list -R bureksirovic-web/cjena-crawler --state open --search "511"
→ (empty — no open PR)
git log gh/main --oneline -1
→ 64b4995 Add HGSpot price-list adapter (closes bureksirovic-web/cjena-hr#519) (#64)
git log gh/main --oneline --grep="chains.category"
→ 00aae04 Add chains.category for NN 101/2026 retail coverage (#511) (#60)
```

PR #60 ("chains.category", closes #511) is merged into gh/main; guard
satisfied. Proceeded.

## 7. Scratch-DB import proof (step 5)

`evidence/adapter-prima-pharme/scratch-import.txt`. Live crawl of the
published 2026-12-07 file → ChainWriter archive → `service/db/import.py`
against a private scratch DB (`tests/_db_provision.py` pattern, per-run role,
#193 race-free). Never touched the live cjena DB; `crawler/crawl.py` not
edited. Importer exit code **0**.

Row counts in scratch DB (cross-checked against the fixture):

| table | count | note |
|---|---|---|
| chains | 1 | prima_pharme |
| stores | 1 | webshop |
| products | 6731 | unique EANs (8 sifra share an EAN) |
| chain_products | 6739 | 6743 rows − 4 zero-price gifts |
| prices | 6739 | |
| chain_prices | 4095 | |
| fold_runs | 1 | ungated "A1 NOT enforced" label |
| available TRUE | 4095 | = fixture `dostupno` count (exact match) |
| available FALSE | 2644 | |
| anchor_price not null | 6739 | every row |
| special_sale_type set | 542 | = fixture sale-row count (exact match) |
| special_price set | 542 | |
| synthetic barcodes | 1308 | `prima_pharme:<sifra>` fallbacks |

Scratch DB + role deprovisioned afterwards.

## 8. Acceptance criteria

1. Published URL verified with curl (browser UA, ≥2 s delays) — HTTP 200,
   CSV links found; no scraping of product pages. ✓
2. Adapter on BaseCrawler, CHAIN="prima_pharme", columns derived from real
   files. ✓ (file above)
3. Two real sample files in tests/fixtures/prima_pharme/, whole (<2 MB). ✓
4. Parser tests against both fixtures; pytest passes. ✓ (26 passed)
5. Scratch-DB import proof with row counts; output saved to
   evidence/adapter-prima-pharme/scratch-import.txt. ✓ (exit 0, counts above)
6. Targeted checks only: ruff clean, targeted pytest green. ✓
7. Ordering guard confirmed (#60 merged). ✓

## 9. Deviations

- None material. The zero-price gift-row skip and the sale-price duplication
  follow existing precedents (Bipa, Centar tehnike). `quantity`/`category`
  left empty (not published), same as Centar tehnike.

## 10. Follow-ups

- **Registration pending registry lane**: `crawler/crawl.py` CRAWLERS dict
  needs `"prima_pharme": PrimaPharmeCrawler` added by the lane that owns
  crawl.py (this lane must not edit it).
- `enrichment/stores.csv` has no prima_pharme rows; the crawler parses store
  details from the file name instead, so no enrichment row is required today.
- The archive keeps only ~6 days of files (NN 101/2026 wants a 30-day
  archive); the adapter walks 3 archive pages (18 days). If the chain trims
  the page list further, MAX_INDEX_PAGES may need raising.
- Services list (`usluge-…csv`) is deliberately not read (products only, per
  the task scope).