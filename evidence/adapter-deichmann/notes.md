# Deichmann adapter — evidence notes (issue #538, fetched 2026-12-08)

## Reachability (no browser needed)

- `https://www.deichmann.com/hr-hr/pricelist` — HTTP 200 with plain curl and
  the **default** user agent (00:48 +01:00, 2026-12-08). The Angular app
  server-renders its links into the HTML: 55 `a[href$=".csv"]` links to
  `asset.deichmann.com`, all under `pricelist/dhr/20261207/`, 55 distinct
  store codes (DHR1–DHR62 with gaps, plus a 4-digit DHR1798 for the central
  "Kundenreklamationen" office, whose file carries 8 rows). The raw page is
  kept as `pricelist_index_20261208.html` (425,509 bytes).
- CSV files on the CDN: HTTP 200 with the default user agent too (no
  Cloudflare-style gate measured). The `v<number>` version segment differs
  per file, so hrefs must be read from the page, never constructed.
- The page keeps **no history**: only the current day's 55 files are listed.

## File format (measured on two full files of the day)

- `60959154399_ZAGREB_AVENUE_MALL_AVENIJA_DUBROVNIK_16_DHR1_ROBA_001_20261207_0700.csv`
  — 1,153,000 bytes approx (1.2 MB), **13,879 rows**, UTF-8 **without BOM**,
  comma-separated, LF line endings, 12 columns.
- `60959154399_SPLIT_CITY_CENTER_ONE_VUKOVARSKA_207_DHR20_ROBA_001_20261207_0700.csv`
  — 996 KB, **12,217 rows**, same format.

Column fill rates (file 1 / file 2):

| Column | File 1 | File 2 | Maps to |
|---|---|---|---|
| Naziv robe | 13879/13879 | 12217/12217 | product (required) |
| Šifra robe | 13879/13879 | 12217/12217 | product_id (required) |
| Marka robe | 13879/13879 | 12217/12217 | brand |
| Jedinica mjere | 0 | 0 | unit (empty always) |
| Cijena za jedinicu mjere | 0 | 0 | unit_price (empty always) |
| Maloprodajna cijena | 13879/13879 | 12217/12217 | price (required) |
| Poseban oblik prodaje | 2061/13879 | 2383/12217 | special_sale_type |
| Jedinica mjere_2 | 0 | 0 | (unused, empty) |
| EAN Barkod | 13784/13879 | 12093/12217 | barcode (fallback deichmann:<id>) |
| barkod robe | 13879/13879 | 12217/12217 | internal code, no Product field |
| Bazna cijena | 13879/13879 | 12217/12217 | anchor_price (required) |
| Datum bazne cijene | 13879/13879 | 12217/12217 | anchor_price_date (d.m.Y) |

- Sale vocabulary: `Sale -<pct>.0%`, p measured 20..93 (file 1 top: -30%
  905 rows, -50% 760; file 2 top: -30% 1071, -50% 980).
- Sale-price relationship verified: on a `Sale -30.0%` row, price 24.49 =
  34.99 × 0.70 (anchor). On sale rows the published price is the sale price;
  the regular price is not published separately.
- Anchor dates: 34 distinct in file 2, most rows 10.09.2026; parsed per row
  by `parse_anchor_date` (%d.%m.%Y).
- Article numbers repeat within a file (variant rows): each excerpt's 300
  rows hold 290 distinct Šifra robe; the two files' union is 571, overlap 9.
  The importer dedupes per store (last row per code wins).

## What the source lacks (not invented)

- **Availability**: no column → `available=None` (absence ≠ unavailable).
- **Unit / unit price**: columns exist but are empty in every row measured →
  `unit=""`, `unit_price` falls back to the price via the base class.
- **Per-product category**: not published → `category=""`; the registry
  maps deichmann → fashion (service/chain_categories.py, already present).
- **Store address/coordinates**: the file names carry city + location text
  only; enrichment/stores.csv has no deichmann rows yet → city/street/lat/lon
  stay empty (never invented).