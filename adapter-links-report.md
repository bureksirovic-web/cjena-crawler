# adapter-links report — Links price-list adapter (issue #517)

Lane: `adapter-links` (branch `lane/adapter-links`, worktree
`/home/tomi/worktrees/cjena-crawler/adapter-links`).
Date: 2026-12-07. Verdict: **DONE — adapter written, tests green, scratch-DB
import proven, project check green.** No blockers.

## What was built

- `crawler/store/links.py` — `LinksCrawler(BaseCrawler)`, `CHAIN = "links"`.
  Reads the published JSON manifest, then each store's CSV with ≥2 s between
  requests (`REQUEST_DELAY = 2.0`). Maps every NN 101/2026 field the file
  carries; leaves `available` None (Links publishes no availability column —
  absence is never read as "unavailable", per E4 #509).
- `tests/crawler/store/test_links.py` — 21 test functions (22 cases incl. a
  parametrized one), all against REAL downloaded files; no network in tests
  (manifest served by monkeypatched `fetch_text`).
- `tests/fixtures/links/` — 3 real files (see below).
- `evidence/adapter-links/scratch-import.py` + `.txt` — scratch-DB import
  proof (commands + output recorded in the `.txt`).

## URL verification (step 1)

| URL | Status | Notes |
|---|---|---|
| `https://cjenici.store-explorer.com/links/manifest.json` | 200, `application/json` | 57,240 bytes; last-modified 2026-12-07 01:59 UTC. Default httpx UA works (no browser UA needed). |
| `https://www.links.hr/hr/cjenici` | 200 | portal page |
| `https://app.store-explorer.com/cjenici/links` | 200 | portal page |
| sample store CSV (Zagreb Trešnjevka, 2026-12-07) | 200, `text/csv` | 1,071,598 bytes, downloaded fully |

The manifest host `cjenici.store-explorer.com` served all 18 store files for
the crawl date with HTTP 200 during the scratch-import proof (18 requests,
2 s apart, zero failures).

## Manifest structure

```json
{
  "vatId": "32614011568",
  "name": "LINKS d.o.o.",
  "address": "...", "email": "...", "logo": "...", "color": "...",
  "pricelists": [
    {"date": "2026-12-07", "locationName": "Zagreb Trešnjevka", "url": "..."},
    ...
  ]
}
```

324 entries = 18 dates (2026-11-20 … 2026-12-07) × exactly 18 stores each
(17 `prodavaonica` + 1 `webshop`). Store codes are stable across dates
(18 distinct codes; `WS` for the webshop). Filenames contain spaces and
diacritics → percent-encoded by `httpx.URL` automatically (verified).

## File format (real files, verified)

- UTF-8 **with BOM** (read with `utf-8-sig`), CRLF, `;` delimiter.
- Columns (current format, since 2026-12-02): `Naziv proizvoda; Šifra
  proizvoda; Robna marka; Neto količina; Jedinica mjere; Maloprodajna
  cijena; Posebni oblik prodaje; Cijena za jedinicu mjere; Barkod; Bazna
  cijena`. The 2026-11-20 file has the same columns in a different order —
  the parser maps by header name, so both parse identically (tested).
- Prices use the Croatian decimal comma (`29,99`); every price parses.
- `Neto količina` and `Cijena za jedinicu mjere` are **always empty**; the
  unit price falls back to the retail price (base-class behaviour).
- `Posebni oblik prodaje` is a free-text promotion **name** (104 distinct,
  e.g. "Karcher promo 07.08. - 31.12."), not a DA/NE flag. Mapped to
  `special_sale_type`; it is a required column (NN 101/2026 sale flag; E2
  #507 reads it), same treatment as INA.
- `Bazna cijena` (anchor price) is present and numeric on **every** row but
  carries **no date** in the header (NN 132/2026 renamed it and dropped the
  date). `ANCHOR_PRICE_DATE = None` — same convention as INA/KTC/mueller.
  On the 2026-12-07 file: 1,603 rows have anchor > price, 1,175 of them with
  a sale name; 584 rows have anchor < price (anchor is a past reference, not
  a floor).
- No availability column anywhere → `available` stays `None` on every row.
- 517 of 8,663 rows have an empty `Barkod` → base-class fallback
  `links:<product_id>`; non-EAN placeholders ("LDU") are kept as-is.
- **All 18 store files for a given date are byte-identical** (md5
  `a8f274229bd6d205001689f6edc82863`) — Links publishes one goods list
  ("CJENIK-ROBE") for the whole chain. The crawler still fetches each store
  file per the task instructions; the identity is noted here so the
  redundancy is not mistaken for a bug.

## Store identity from filenames

Three filename generations exist (all 324 manifest URLs parse cleanly):

1. `prodavaonica_<addr>_<code>_<seq>_<DD.MM.YYYY>_<HHMM>.csv` (2026-11-20,
   no OIB prefix)
2. `32614011568_prodavaonica_<addr>_<code>_<seq>_<date>_<time>.csv`
   (2026-11-25 … 12-01, OIB prefix added)
3. `32614011568_<type>_<addr>_<code>_CJENIK-ROBE_<seq>_<date>_<time>.csv`
   (2026-12-02+, "CJENIK-ROBE" marker added)

The parser accepts all three: it locates the `<seq>_<date>_<time>` tail,
then reads the store code before it (with or without the marker), and the
store type before the address (with or without the OIB prefix). A filename
that matches none of these is skipped loudly with a warning. City is taken
from the address tail only when it matches `enrichment/cities.csv` (via
`normalize_city`), else left empty rather than guessed — e.g. "Matije Mesica
8 Slavonski Brod" → city `Slavonski Brod`; "Bože Gumpca 32" → no city.
`store_type` is the filename token (`prodavaonica`/`webshop`), matching the
values already in `enrichment/stores.csv`.

## Acceptance criteria, each with the proving command

1. **NEW `crawler/store/links.py`, CHAIN="links", on the BaseCrawler
   pattern.** Proven by: `uv run --frozen ruff check crawler/store/links.py`
   → All checks passed; `uv run --frozen ty check crawler/store/links.py` →
   All checks passed; the class follows `base.py`/`studenac.py`/`ina.py`
   structure (PRICE_MAP/FIELD_MAP/REQUIRED_COLUMNS/OPTIONAL_COLUMNS/
   ANCHOR_PRICE_DATE, `iter_stores`, `blocked`/`CrawlerBlocked` propagation).
2. **Tests on 2 REAL sample files, pytest green.** Fixtures are real
   downloads from the manifest URLs. `uv run --frozen pytest
   tests/crawler/store/test_links.py -q` → 22 passed. Full suite:
   `uv run --frozen ruff check && uv run --frozen pytest -q -o addopts= .`
   → 839 passed, 6 skipped (all 6 skips are pre-existing geocoding-DB skips
   in test_plan_radius_130 / test_stores_radius_181 / test_town_filter,
   unrelated to Links).
3. **Scratch-DB import proof, never the live cjena DB.**
   `uv run --frozen python evidence/adapter-links/scratch-import.py` →
   full command + output in `evidence/adapter-links/scratch-import.txt`:
   - scratch DB `cjena_scratchdb_<pid>_<hex>` + private role (pattern of
     `tests/_db_provision.py`; no `cjena_*` global role touched)
   - real crawler crawl of the live manifest for 2026-12-07: **18 stores,
     8,663 distinct products, 155,934 price rows**
   - real importer (`service/db/import.py`) with `DB_DSN` pointing only at
     the scratch DB, exit 0
   - row counts verified in the DB: chains=1, stores=18, products=8,663,
     prices=155,934; anchor_price on all 155,934 rows; sale flag on 21,387;
     availability on 0 (correct — the chain publishes none).
4. **Anchor price, sale flag, availability mapped when the file carries
   them.** Anchor (`Bazna cijena`, undated → `anchor_price_date` empty,
   same as INA) and sale flag (`Posebni oblik prodaje` →
   `special_sale_type`) are mapped and required; availability is **not**
   published, so `available` stays `None` and is never faked. Proven by
   tests `test_sale_flag_and_anchor_price`,
   `test_availability_not_published`, and the scratch-DB counts above.
5. **NO edit of crawler/crawl.py, service/chain_names.py,
   service/chain_categories.py.** `git status` shows only the owned files
   (see below); `links.py` imports none of them. Registration is a
   follow-up for the registry lane (see Follow-ups).
6. **PR + CI.** `lane-done --wait` result recorded below (CI note re #503).

## Fixtures

`tests/fixtures/links/` — all three files are **whole, untrimmed**
downloads (each < 2 MB, so no trimming was needed):

- `zagreb-tresnjevka-2026-12-07.csv` — 1,071,598 bytes, current filename
  format, md5 `a8f274229bd6d205001689f6edc82863`
- `webshop-2026-12-07.csv` — 1,071,598 bytes, second store URL from the
  manifest (byte-identical to the above: Links publishes one goods list for
  all stores on a date; kept as a separate fixture because it is a separate
  manifest URL and store identity)
- `zagreb-tresnjevka-2026-11-20.csv` — 1,140,721 bytes, older filename and
  column order; proves header-name mapping survives format changes

## Deviations / decisions

- **`available` left `None`, not faked.** The file has no availability
  column; `models.Product.available` documents that absence ≠ unavailable.
- **Sale flag treated as required.** It is a NN 101/2026 field and E2 #507
  depends on it; a file that drops it is abandoned, not silently read as
  "no sales" (same treatment as INA's `Poseban oblik prodaje`).
- **`unit_price` optional** (published empty; falls back to price), matching
  INA. `Neto količina` optional (published empty).
- **`ANCHOR_PRICE_DATE = None`**: the NN 132/2026 header dropped the date
  and no row carries one; guessing 2025-05-02 or 2026-09-10 would be wrong.
  Same convention as INA/KTC/mueller/petcentar.
- **`category` declared empty** (chain publishes none); the chain category
  `electronics_home` is already registered on main by PR #60 (issue #511).
- **Ordering guard (#511):** checked at 22:05 — `gh pr list` for #511 in
  cjena-crawler showed no open PR, but issue bureksirovic-web/cjena-hr#511
  is **CLOSED** and its PR bureksirovic-web/cjena-crawler#60 is **MERGED**
  (`service/chain_categories.py` on `gh/main` already contains
  `"links": "electronics_home"`). The guard's intent (category work landed
  first) is satisfied; no waiting was needed. No file overlap with #60.

## Follow-ups

1. **Registration in `crawler/crawl.py` (CRAWLERS) and
   `service/chain_names.py` is pending a registry lane** — this lane owns
   neither file (issue #517 acceptance #5). Until then the chain is crawlable
   only by instantiating `LinksCrawler` directly (as the scratch-import
   proof does).
2. The `record_freshness` step logs
   `relation "cjena.fold_runs" does not exist` on a fresh schema; this is
   expected (best-effort, table created by the fold pipeline) and does not
   affect the import (importer exit 0, all rows verified).
3. If Links ever adds per-store goods lists (files stop being identical),
   the crawler needs no change — it already fetches each store's file
   separately.
4. CI note (#503 billing outage): see the lane-done result below.

## lane-done result

`lane-done /home/tomi/worktrees/cjena-crawler/adapter-links --wait` →
**DONE**, exit 0.

- Project check: `uv run --frozen ruff check && uv run --frozen pytest -q
  -o addopts= .` → **839 passed, 6 skipped** (the 6 skips are pre-existing
  geocoding-DB skips, unrelated to Links).
- Pushed `lane/adapter-links`; PR opened:
  **https://github.com/bureksirovic-web/cjena-crawler/pull/65**
- **CI: GREEN** — the "build (3.13, ubuntu-24.04)" job passed in 34 s. The
  #503 GH Actions billing outage did not affect this run, so no
  "local-check-green fallback" note was needed.
- PR body carries the required registry-lane note (acceptance #5): no edit
  of `crawler/crawl.py` / `service/chain_names.py` /
  `service/chain_categories.py`; registration of `links` pending a registry
  lane.
- Branch diff vs `gh/main` is exactly the 8 owned files, 1 commit.