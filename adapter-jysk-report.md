# JYSK price-list adapter — lane report

Issue: bureksirovic-web/cjena-hr#521 (NN 101/2026 retail coverage, orchestrator D / #491).
Lane: `adapter-jysk`, worktree `/home/tomi/worktrees/cjena-crawler/adapter-jysk`, branch `lane/adapter-jysk`.
Date: 2026-12-07 (Europe/Zagreb).

## 1. Published URLs and statuses (re-verified 2026-12-07)

| URL | Status | Notes |
|---|---|---|
| `https://jysk.hr/cjenik` | **200** `text/html; charset=utf-8` (370 885 B) | Landing page; embeds the price-list iframe. |
| `https://d3393agmoad42r.cloudfront.net/` | **200** | iframe host; its `app.js` issues an S3 `ListObjectsV2` call. |
| `https://d3393agmoad42r.cloudfront.net/files/prices/07-12-2026/manifest.json` | **200** `application/json` (23 817 B) | Today's manifest, 74 file entries. |

Discovery path (never scrapes product pages, NN 101/2026 Art. V/VII):
the page's iframe points at the CloudFront host; the host's `app.js` lists
`files/prices/` with `?list-type=2&prefix=files/prices/&delimiter=/`, yielding
one date folder per day (`DD-MM-YYYY`), each with a `manifest.json`. The
adapter reads the manifest directly — no HTML scraping, no JS execution.

## 2. Manifest structure

`manifest.json` per date folder:

```json
{
  "generatedAt": "...",
  "date": "...",
  "files": [
    {"name": "...", "storeName": "...", "type": "store", "storeId": "V625", "key": "files/prices/07-12-2026/....CSV"},
    {"name": "...", "storeName": "", "type": "webshop", "storeId": "", "key": "files/prices/07-12-2026/webshop___....CSV"}
  ]
}
```

- 74 entries for 07-12-2026: **73 stores + 1 webshop**.
- `storeId` values are unique across stores (`V601`…`V6xx`).
- The webshop entry has empty `storeId`/`storeName` and a filename of the form
  `webshop___<counter>_<date>_<time>.CSV`; the `<counter>` is **not stable
  across days**, so the adapter identifies the webshop by `type == "webshop"`
  (or empty `storeId`), never by filename.
- Download URL = host + `/` + `key`, with **each path segment percent-encoded**
  (`quote` per segment) — store names contain Croatian characters
  (Č/Ć/Đ/Š/Ž) and spaces.

## 3. File format (all three fixtures identical)

- Encoding: UTF-8 **without** BOM; line endings **CRLF**.
- Delimiter: semicolon `;`; quoted fields with `""` escapes.
- 11-column header:

```
Naziv artikla;Kod artikla;Robna marka;Mjerna jedinica;Jedinična cijena;Maloprodajna cijena;Aktivna i najniža promotivna cijena;Aktivna i najniža promotivna cijena (količina);Sidrena cijena;Barkod;Dostupnost
```

Mapping to the model (NN 101/2026 fields):

| Column | Model field | Required? |
|---|---|---|
| Naziv artikla | `product` | yes |
| Kod artikla | `product_id` | yes |
| Robna marka | `brand` | no |
| Mjerna jedinica | `unit` | no |
| Jedinična cijena | `unit_price` | no (falls back to price) |
| Maloprodajna cijena | `price` | no |
| Aktivna i najniža promotivna cijena | `special_price` | no |
| Aktivna i najniža promotivna cijena (količina) | *(normalised into `special_price`)* | no |
| Sidrena cijena | `anchor_price` | no |
| Barkod | `barcode` | no |
| Dostupnost | `available` | no |

Not published by JYSK: `quantity` (per-product), `category`,
`special_sale_type`, and a per-product `anchor_price_date` (the files state no
reference date, so `ANCHOR_PRICE_DATE = None`, matching the petcentar/mueller/
tisak precedent).

## 4. Acceptance criteria and proving commands

1. **NEW `crawler/store/jysk.py` on the BaseCrawler pattern, `CHAIN = "jysk"`.**
   - Prove: `uv run --frozen ruff check crawler/store/jysk.py` → *All checks passed!*
   - `grep -n 'CHAIN' crawler/store/jysk.py` shows `CHAIN = "jysk"`.
2. **Tests on 2 REAL sample files, pytest green.**
   - Prove: `uv run --frozen pytest -q -o addopts= tests/crawler/store/test_jysk.py`
     → **48 passed**.
   - Fixtures are real downloads (see §5); parametrised tests assert row counts,
     price positivity, unit prices, barcode format, availability, sale/anchor
     semantics against each real file.
3. **Scratch-DB import proof, row counts recorded, never the live DB.**
   - Prove: `uv run python evidence/adapter-jysk/scratch-import.py` → exit 0;
     output saved to `evidence/adapter-jysk/scratch-import.txt`.
   - Row counts in §6.
4. **Map anchor price, sale flag and availability (#507 fake-sale, #509 stock).**
   - Anchor: `Sidrena cijena` → `anchor_price`; sale rows verified to carry
     `anchor == retail` in the fixtures.
   - Sale flag: `special_price` from the promo column; a row is only treated as
     a sale when `special_price < price` (see §7 deviations).
   - Availability: `Dostupnost` (`dostupno`/`nedostupno`) → `available`, never
     `None` in the real files.
   - Prove: the parametrised real-file tests assert these invariants; the
     scratch import shows `sale rows`, `available rows`, `anchor rows` counts (§6).
5. **No edit of `crawler/crawl.py`, `service/chain_names.py`,
   `service/chain_categories.py`** (registry lane owns those).
   - Prove: `git status --short` lists only `crawler/store/jysk.py`,
     `tests/crawler/store/test_jysk.py`, `tests/fixtures/jysk/*`,
     `adapter-jysk-report.md`, `evidence/adapter-jysk/*`. None of the three
     registry files appear.
6. **PR "Fixes bureksirovic-web/cjena-hr#521", CI green (or #503 blocked with
   local check green).**
   - Local check green: `uv run --frozen ruff check && uv run --frozen pytest -q
     -o addopts= .` → **936 passed, 6 skipped** (full suite on the merged base).
   - PR opened by `lane-done`; CI status in §8.

## 5. Fixture decisions

Three **real** files downloaded from the published manifest (07-12-2026), kept
**whole — no trimming** (each is under 2 MB, well within fixture limits):

| Fixture | Size | Source | Raw rows | Parsed products |
|---|---|---|---|---|
| `tests/fixtures/jysk/store_V625.csv` | 1 194 037 B | store V625, PAKRAČKA ULICA 11 BJELOVAR | 12 130 | 6 626 |
| `tests/fixtures/jysk/store_V601.csv` | 1 207 893 B | store V601, ULICA 84. GARDIJSKE BOJNE 16 ZADAR | 12 260 | 6 756 |
| `tests/fixtures/jysk/webshop.csv` | 472 454 B | webshop entry | 4 514 | 4 514 |

No trimming was needed: every file is a complete, self-consistent price list
and exercises the full column set (sales, anchors, availability, multi-buy
quantities, placeholder rows). Trimming would only have reduced coverage.

## 6. Scratch-DB import proof

`evidence/adapter-jysk/scratch-import.py` provisions a **private** scratch
database (`tests/_db_provision.py`, `sudo -u postgres`), crawls **3 stores
directly** with `JyskCrawler` (NOT registered in `CRAWLERS`), writes the
archive with `ChainWriter` exactly as `crawl_chain` does, imports it with
`service/db/import.py` via `DB_DSN`, verifies row counts, then deprovisions.
**Never touches the live cjena DB.**

Row counts (scratch DB, `code='jysk'`):

| Object | Count |
|---|---|
| chains | 1 |
| stores | 3 |
| chain_products | 7 044 |
| prices | 20 008 |
| chain_prices (stats) | 3 606 |
| `cjena.fold_runs` | `folded \| 20008 \| 3` |
| sale rows (`special_price` not null) | 5 671 |
| rows with `available` not null | 20 008 |
| rows with `anchor_price` not null | 17 440 |

**Limitation:** the run is capped at `MAX_STORES = 3`, not all 74. Each store
file is ~1.2 MB and the crawler paces requests at ≥2 s, so a full 74-store run
would take many minutes; this proof validates the import path and row shapes,
not the full download. The scratch role is granted DML only (the importer's
role deliberately lacks DDL, issue #58); the schema fix-up applies the same
`ops/apply_schema.sh` steps the importer's privilege-refused path expects.

## 7. Deviations and data-handling decisions

- **Multi-buy normalisation.** When the promo quantity column is > 1, the
  published promo price is a *total* for that quantity; the adapter divides it
  by the quantity to record a per-unit `special_price` (e.g. STIDSVIG 9.99 / 2
  → 5.00). Without this, `special_price` would overstate the per-unit deal.
- **No fake sales.** A row is treated as a sale only when
  `special_price < price`. Rows where the promo column equals or exceeds the
  retail price (including the `promo >= retail` case) have their promo dropped,
  so `special_price` is never a fake discount (#507).
- **Placeholder filtering.** Store files contain ~5 490 rows per store with
  retail price `0.01` that are always `nedostupno`, all `KOM.`, and have
  pattern-like names (set/cover/montažni/fittings/leg/door/cushion). These are
  dropped by `keep_row` (they are not real sellable prices). The webshop file
  has none. Rows with all price columns empty (14 spare-parts rows) are also
  dropped.
- **Anchor handling.** `Sidrena cijena` values of `0.00`/`0.01` are treated as
  "no anchor" by the base `fix_product_data` (0 → None); real anchors (> 0.01)
  are kept. Sale rows carry `anchor == retail`; 150 rows have `anchor > retail`
  and are kept as published.
- **City split fallback.** Store names end with the city, which can be multiple
  words ("SLAVONSKI BROD"). The adapter matches the longest trailing run
  (≤ 4 words) against folded `enrichment/cities.csv` keys. Two real cities —
  **DONJA BISTRA** and **SOP** — are absent from `cities.csv`; the trailing
  uppercase-words heuristic extracts them, and `normalize_city` title-cases and
  logs them. Documented gap, not a parser error.
- **Webshop fixed identity.** The webshop entry has no stable `storeId`; the
  adapter assigns the fixed identity `store_id="webshop"`,
  `name="JYSK webshop"`, `store_type="webshop"`.
- **Unmapped fields.** `quantity`, `category`, `special_sale_type` and
  `anchor_price_date` are not published per product and are left `None`.

## 8. CI, ordering guard and follow-ups

- **Ordering guard (PR #511).** `gh pr list -R bureksirovic-web/cjena-crawler
  --state open --search "511"` returned no *open* PR, but the corresponding
  change is already **merged**: crawler PR **#60** "Add chains.category for NN
  101/2026 retail coverage (#511)" (`MERGED` 2026-12-07T20:44:46Z), and
  `service/chain_categories.py` already contains `"jysk": "electronics_home"`.
  The branch was fast-forwarded onto `gh/main` so the adapter stacks on the
  merged category work; the ordering intent (category field available before
  the adapter) is satisfied. No sleep/re-check loop was needed.
- **CI result.** `lane-done --wait`: first attempt failed only on a `ty`
  unresolved-import in this lane's own evidence script
  (`evidence/adapter-jysk/scratch-import.py` imported `_db_provision` by a bare
  `sys.path` name); fixed by importing it as `tests._db_provision`, matching the
  established `evidence/chain-category/scratch-import.py` pattern — CI then went
  **GREEN** (run 47926379841). The follow-up docs-only commit hit a **pre-existing
  flake** in `tests/test_users_register.py::test_key_not_in_git_tracked_files`
  (unrelated file): `generate_api_key()` is `secrets.token_urlsafe(32)`, so the
  random key starts with `-` in ~1.7% of draws (measured 34/2000) and
  `git grep --fixed-strings <key>` parses it as an option, exiting 129 instead of
  the expected 1. One re-run of the same workflow (root cause identified, not a
  blind retry) came back **success** (run 47926697945). The flake is filed below.
- **Follow-ups (out of lane scope):**
  - Registration of `jysk` in `crawler/crawl.py` (`CRAWLERS`) and
    `service/chain_names.py` is **pending a registry lane** — this lane does
    not edit those files (acceptance criterion 5).
  - `service/chain_categories.py` already lists `jysk → electronics_home`
    (merged via #511/#60); no edit needed here.
  - Full 74-store download is a runtime concern, not a parser one; the
    `MAX_STORES` cap in the scratch proof is a proof limitation only.
  - **Flake filed as bureksirovic-web/cjena-crawler#68:**
    `tests/test_users_register.py::test_key_not_in_git_tracked_files`
    fails ~1.7% of CI runs when the generated key starts with `-` (git-grep
    option parsing, exit 129). Fix belongs to the test's owner lane: pass the
    pattern as `git grep -c --fixed-strings -e <key>` or `--`; this lane does
    not edit that file (owned-globs rule).