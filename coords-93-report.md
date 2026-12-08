# coords-93 report — crawler-side coordinate ingestion (issue #93)

**Lane:** `coords-93` (branch `lane/coords-93`) · **Date:** 2026-12-07 · **Scope:** CRAWLER side only (no API, no live DB)

## What the issue asks

1,793 of 2,396 live stores (74.8%) have no lat/lon. Root cause per #93: the
crawler never harvests coordinates, and the per-chain `stores.csv` files in
the crawl archive carry columns `store_id,type,address,city,zipcode` — no
lat/lon. The brief for this lane: determine what the crawler CAN harvest,
and if nothing carries coordinates, build a documented ingestion path that
accepts lat/lon WHEN PRESENT and never invents them.

## What I found about coordinate availability

Surveyed every store-parsing path in `crawler/store/` and every fixture:

**No retailer price-list/store file carries coordinates.** Evidence:

- All 16 fixture files under `tests/fixtures/` (bigbang, centar_tehnike,
  ekupi, hgspot, instar, jysk, links, pevex, prima_pharme) are product
  price lists; none has a lat/lon column.
- The big chains build `Store` objects from sources that contain no
  coordinates: studenac parses XML (`ProdajniObjekt/Adresa`, no coord tags);
  konzum parses index-title strings; tommy/lidl/ntl parse filenames; boso
  parses an HTML dropdown option. None of these carries coordinates.
- The only on-disk source with coordinates is `enrichment/stores.csv`
  (2,619/2,635 rows have lat/lon), which is a stale snapshot: per #93 only
  339 of 2,396 live store keys appear in it. Per-chain coverage in that map:

  | chain | rows | with lat/lon |
  |---|---|---|
  | ina | 392 | 392 |
  | pivac | 189 | 187 |
  | petrol | 182 | 182 |
  | bipa | 154 | 152 |
  | tommy | 157 | 157 |
  | lidl | 110 | 110 |
  | zoocity | 67 | 66 |
  | plodine | 145 | 145 |
  | spar | 143 | 143 |
  | kaufland | 50 | 50 |
  | ktc | 34 | 34 |
  | eurospin | 31 | 31 |
  | petcentar | 28 | 27 |
  | studenac | 18 | 18 |
  | tisak | 555 | 555 |
  | trgocentar | 6 | 5 |
  | konzum | 183 | 183 |
  | djelo_vodice | 1 | 1 |
  | inovine | 181 | 181 |
  | ntl | 9 | **0** |

  Note: the map is keyed by chain_code and is only consulted by seven
  adapters via `get_mapped_store` (bipa, ina, mueller, petcentar, petrol,
  pivac, zoocity). mueller has **no rows at all** in the map.

**Conclusion:** the crawler cannot harvest coordinates from any current
retailer source. The correct fix is the documented ingestion path — accept
lat/lon columns when present, pass them through, record which chains publish
them, never invent coordinates. (Consistent with the legal note on #93:
coords/hours/images should come from open-licensed datasets, e.g.
OSM/Nominatim, not retailer scraping.)

## The change made

1. **`crawler/store/models.py`** — `Store` gains `lat: Optional[float]` and
   `lon: Optional[float]`, default `None`. `None` means the source publishes
   no coordinate; never a centroid or interpolation.
2. **`crawler/store/base.py`** — new `parse_coord(value, limit)` on
   `BaseCrawler`: accepts `.` or `,` decimal separators, rejects absent,
   empty, garbage, non-finite and out-of-WGS84-range values (returns `None`,
   logged once per distinct value, like `parse_bool`). `get_mapped_store`
   now passes the enrichment map's lat/lon through to the `Store`.
3. **`crawler/store/output.py`** — `STORE_COLUMNS` gains `lat`,`lon`
   **appended at the end** (public-format rule, same as `PRICE_COLUMNS`);
   `store_row` carries them; `None` becomes an empty cell.
4. **`crawler/store/archive-info.txt`** — documents the two new columns and
   the "empty means not published, never guessed" rule (Croatian, matching
   the file's language).

Backward compatible: an absent lat/lon column is read as "no coordinate" by
the existing importer (`service/db/import.py` already treats them as optional
per row — issue #82), and old archives simply lack the columns.

## Tests (all in owned scope)

- `tests/crawler/store/test_store_coords.py` — 13 tests:
  - fixture `enrichment_with_coords.csv` (map WITH lat/lon columns, one row
    with empty coord cells): coordinates pass through as floats; empty cells
    stay `None`; unknown store stays `None` and is kept.
  - fixture `enrichment_without_coords.csv` (map with NO lat/lon columns):
    store comes out `lat=None, lon=None` — never a zero or a guess.
  - `parse_coord` unit tests: dot/comma decimals, absent/empty/garbage,
    out-of-range (|lat|>90, |lon|>180) rejected; boundary values accepted.
  - output side: `STORE_COLUMNS[:5]` order pinned, lat/lon appended;
    `store_row` carries values or `None`; `ChainWriter` writes the values or
    empty cells to `stores.csv`.
- `tests/crawler/store/test_scratch_import_coords.py` — scratch-DB proof
  (below).

## Proof

**Unit tests:** `uv run pytest tests/crawler/store/test_store_coords.py -v`
→ 13 passed. Evidence: `evidence/coords-93/pytest-coords.log` (14 passed
including the scratch test).

**Scratch DB import (never the live cjena DB):**
`test_scratch_import_coords.py` uses `tests/_db_provision.py`
(per-call unique role + database, #193 pattern), applies `service/db/psql.sql`,
grants DML to the private role, and runs the REAL importer path
(`service.db.import.process_stores` with `PostgresDatabase` pointed at the
scratch DSN). It proves:

1. new-format `stores.csv` (lat/lon present for S1, empty for S2) → DB rows:
   S1 `lat=45.815399, lon=15.966595`, `earth_point` generated; S2 `lat/lon`
   NULL, no earth_point.
2. old-format `stores.csv` (no lat/lon columns at all) → both NULL, not faked.
3. re-importing a no-coordinate file over a chain that HAD coordinates does
   not erase them (importer COALESCE) — a later coordless crawl cannot
   regress an earlier coordinate-bearing one.

**Full project check:** `uv run --frozen ruff check && uv run --frozen
pytest -q -o addopts=` → **1075 passed, 6 skipped** (all 6 skips are
pre-existing geocoding-DB skips documented in other reports). `ruff format
--check` and `ty check` also clean on the changed files.

## What remains (not fixed here, by design)

1. **Geocoding pass for the ~1,793 coordinate-less stores.** The crawler
   cannot invent them; a geocoding pass (OSM Nominatim per the legal note on
   #93) over the stored addresses is the actual fill, writing to
   `geocode_cache.csv` then `public.stores.lat/lon`. This needs an owner
   decision on quota/rate-limit policy (Nominatim 1 req/s) and a re-run story
   for changed addresses. Filed as a follow-up issue (see below) rather than
   implemented here.
2. **mueller has zero rows in `enrichment/stores.csv`** — its stores can
   never get coordinates from the map path until rows are added.
3. **The enrichment map is stale** (339/2,396 live keys per #93); refreshing
   it belongs with the geocoding job.
4. The Hvar repro on #93 (Studenac T052/T057/T058 null coords) will resolve
   once the geocoding pass lands; the crawler side now at least carries
   through any coordinates a future source publishes.

## Follow-up issue

Filed: bureksirovic-web/cjena-hr#624 — "Geocoding pass for the ~1,793
coordinate-less stores (split from #93, crawler side done)" (labels data,
S1). Covers the Nominatim/geocode_cache fill, the quota decision, the zero
mueller rows in the enrichment map, and the stale map refresh.

## Rollback

Single-branch change, additive columns only. `git revert` of the PR merge
commit restores the previous five-column `stores.csv` format; the importer
tolerates both shapes, so no migration is needed either way.