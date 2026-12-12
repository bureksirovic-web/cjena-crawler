# primapharme-429 report — Ljekarne Prima Pharme price-list adapter

Issue: bureksirovic-web/necesrazbojnice-crawler#429 (S2 pharmacy). Lane:
`primapharme-429`, branch `lane/primapharme-429`, worktree
`/home/tomi/worktrees/necesrazbojnice-crawler/primapharme-429`. Date of
verification: 2026-12-12 (Europe/Zagreb).

## Verdict

DONE — adapter implemented per the guide, registered in all four places,
tests green (8 new + full suite), live full-chain run measured, finding
filed (#456). Not merged (per lane rules).

## 1. Lane start

`lane-start` admitted `ADMITTED crawler#429`, `LANE primapharme-429 ready`;
`uv sync --frozen` done. An earlier `lane-start` failure
(`fatal: invalid reference: sol-986`) was fixed by
`git fetch gh main && git branch -f main gh/main && git symbolic-ref HEAD
refs/heads/main`. Base: main @ 5127d8f.

## 2. Source verification (measured, not guessed)

Live site reachable at verification time (the guide's DNS failure was
transient). robots.txt permissive (only `Disallow: /imunify-bot-check`).

- `GET https://primapharme.hr/sidrene_cijene/` → HTTP 200, 258,674 bytes.
  The index links each branch's current file through a `?prikazi=<file>`
  view link; the XML file itself is served at the plain path
  `https://primapharme.hr/sidrene_cijene/<file>` (per the census sample
  header). 183 unique `prikazi=` links; 101 are percent-encoded.
- File names come in two forms, both matched by `FILE_PATTERN` (the gljz
  shape): `<oib>_Ljekarna_<name>_<number>_Roba_001_<yyyymmdd>_<hhmm>.xml`
  and the older `Ljekarna_<name>_<number>_001_<yyyymmdd>_<hhmmss>.xml`
  (no OIB, no `Roba`, six-digit time). `_Usluge.xml` service lists (19)
  are excluded by the pattern.
- Available dates on the index at verification time: 20261117, 20261119,
  20261211. The 20261211 goods lists cover **83 branches**; the census
  count of 87 is not a download target (the census `price_list_url` is the
  shared index URL for all 87 rows; 4 locations have no linked file for the
  date).

XML structure (measured on the full Put Brodarice 6 file, 8,734 articles,
4,016,432 bytes): root `<Cjenik>`, one `<Artikl>` per product.

| Tag | Presence (measured) |
|---|---|
| `NazivArtikla`, `SifraArtikla`, `Marka`, `MaloprodajnaCijena`, `PosebanOblikProdaje`, `Barkod`, `SidrenaCijena`, `DatumSidreneCijene` | all rows |
| `JedinicaMjere`, `CijenaZaJedinicuMjere` | 4,291/8,734 (row-optional) |
| `EanBarkod` | 5,239/8,734 (never present-but-empty) |
| `PosebanOblikProdajeNaziv` | 271/8,734, value `Popust u periodu` |

- `Barkod` frequently carries a leading-zero 14-digit variant of the EAN in
  `EanBarkod`; 3,415 rows have empty `Barkod`, 80 have a leading-zero
  14-digit `Barkod`. `EanBarkod` wins when present.
- 0 zero-price rows; `unit_price` is always paired with `JedinicaMjere`;
  88 rows have an empty anchor date AND empty `SidrenaCijene` (consistent).

## 3. Adapter design decisions

`crawler/store/primapharme.py` — `PrimapharmeCrawler(BaseCrawler)`,
`CHAIN = "primapharme"`, `BASE_URL = https://primapharme.hr`,
`INDEX_URL = .../sidrene_cijene/`, `REQUEST_DELAY = 1.0` (guide edge case).

- `parse_index`: scans the index for `?prikazi=<file>` links, resolves the
  plain file path, keeps the latest publication per branch number for the
  requested date (HHMM comparison so the two time formats sort correctly),
  raises `ValueError` listing available dates when the date has no files.
  Rejects traversal (`..`), foreign-host and absolute-URL links before
  anything is fetched.
- `parse_store_from_filename`: `store_id` = branch number; street from the
  slug; city/postal code from the census-verified `CENSUS_LOCATIONS` map
  when the branch is listed, else the city the file name publishes with an
  empty postal code (never guessed). Coordinates stay `None` (the census
  publishes none).
- `parse_xml`: lxml, `check_xml_columns` on the first `<Artikl>`, per-row
  `parse_xml_product` with per-row error logging (gljz pattern); a store
  that fails is skipped, not the chain.
- Barcode: `["EanBarkod", "Barkod"]` name-list spec (EanBarkod wins);
  `USE_CHAIN_ID_FOR_INVALID_GTIN = True` so rows without a valid GTIN get
  the `primapharme:<product_id>` fallback.
- `special_sale_type` ← `PosebanOblikProdajeNaziv` (bure precedent);
  `PosebanOblikProdaje` DA/NE flag → `on_special` → `special_price` on sale
  rows (Instar pattern). Availability not published → `available` stays
  `None`.
- Anchor price ← `SidrenaCijena`, anchor date ← per-row
  `DatumSidreneCijene` (`ANCHOR_PRICE_DATE = None`).
- `parse_price` override strips the `€/kom` unit suffix.
- `quantity`/`category` not published → empty.

### Census-verified locations

`CENSUS_LOCATIONS` holds **43 of 83 branches** verified against the
2026-12-11 pharmacy census (exact normalized-address match AND matching
town; the duplicate census address "Matije Gupca 1" — Koška 31224 vs
Osijek 31000 — is disambiguated by the slug city). The remaining 40 are
genuine spelling variants (e.g. "B. Kašića 10" vs "Bartola Kašića 10") and
are left unverified rather than fabricated. Brodarice 10 → Split/21000
confirmed.

## 4. Registration

- `crawler/crawl.py`: import + `CRAWLERS[PrimapharmeCrawler.CHAIN]` entry
  with a #429 comment. The pre-existing `prima_pharme` chain
  (ljekarne-prima-farmacia.hr CSV adapter) is a **different** chain and was
  left untouched.
- `service/chain_names.py`: `"primapharme": "Ljekarne Prima Pharme"`.
- `service/chain_categories.py`: `"primapharme": "pharmacy"` (required by
  `tests/test_chain_categories.py::test_every_crawler_chain_has_explicit_category`).
- `crawler/cli/daily.py`: `"primapharme": (83, 185_772, 548_088)` EXPECTED
  entry, measured on the live 2026-12-11 lists (see §5).

`enrichment/stores.csv` is outside this lane's owner globs; the adapter uses
an adapter-local `CENSUS_LOCATIONS` dict (bure.py precedent) instead, so no
stores.csv row is required. Noted for the lead.

## 5. Live full-chain measurement

`evidence/primapharme-429/scratch_counts.py` run against the live site for
2026-12-11 (regenerable: `uv run --frozen python
evidence/primapharme-429/scratch_counts.py 20261211`):

- 83 stores fetched, exit 0.
- n_products = 185,772 (unique product_id across stores).
- n_prices = 548,496 (sum of items); **548,088** prices.csv rows after
  ChainWriter dedupe (333 identical + 75 differing duplicate
  (store_id, product_id) rows dropped). These are the EXPECTED values.

## 6. Finding filed

**#456** (S3, debt): 1,134 rows/day (0.21%) dropped for empty
`<SifraArtikla/>`; 449 of them carry a usable barcode. Not fixed in this
lane because the guide designates gljz as the model and gljz also treats
`SifraArtikla` as required; a barcode fallback is a design change beyond
the guide's scope with a cross-store dedupe caveat. Filed with evidence and
a proposed fix.

Pre-existing failure `tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`
(live register gained a `status` column) is already tracked by open issues
#413 and #427 — no duplicate filed.

## 7. Tests

`tests/test_primapharme.py` — 9 tests, all offline against
`tests/fixtures/primapharme/brodarice.xml` (the first complete `<Artikl>` of
the real Put Brodarice 6 file, wrapped in the original root element):

- `test_brodarice_xml_branch_and_prices`: the guide's end-to-end case —
  index link, direct file fetch, one store, exact published values
  (store_id 10, Split, Put Brodarice 6, 21000, product_id 1114913, MARINA
  LAB, barcode 3859891468027, price 14.16, unit_price 2.02, unit kom,
  anchor_price 14.16, anchor_price_date 2025-05-02); no network.
- `test_parse_store_from_filename`: verified branch, unknown branch (empty
  city/zipcode, no guess), non-matching URL rejected.
- `test_parse_index_picks_latest_per_branch`: latest per branch, other
  dates/_Usluge/traversal/foreign-host links excluded.
- `test_parse_index_no_files_for_date`: ValueError.
- `test_parse_index_same_minute_later_timestamp_wins`: added in review round
  1 on PR #457 (commit `d64db23`) — two files of one branch in the same
  minute must order by the full timestamp (`_normalize_time` pads HHMM to
  HHMMSS), not by HHMM alone.
- `test_barcode_precedence_and_chain_fallback`: EanBarkod wins; invalid
  Barkod → `primapharme:<product_id>` fallback.
- `test_blocked_propagates`: CrawlerBlocked re-raised.
- `test_registered_everywhere`: CRAWLERS + chain_categories +
  chain_names; `prima_pharme` untouched.
- `test_request_delay`: REQUEST_DELAY == 1.0.

Proving commands (run in the worktree):

```
uv run --frozen pytest -q tests/test_primapharme.py
  → 8 passed in 0.41s

PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONPATH=$(printf '%s:' ~/.cache/uv/archive-v0/{UeCu*,XFa*,Nvj*,QaVe*,*}/) \
  ~/.local/share/uv/python/cpython-3.13-linux-x86_64-gnu/bin/python3.13 -B -m pytest \
  -p no:cacheprovider -qs --basetemp="$PWD/.pytest-tmp-$$" \
  tests/test_{istarske,cakovec,chain_categories}.py $(find tests -name test_primapharme.py)
  → 76 passed in 11.43s   (baseline 68 + 8 new)

uv run --frozen ruff check
  → All checks passed!
```

Full suite (`uv run --frozen ruff check && uv run --frozen pytest -q -o
addopts=`, i.e. the lane check): ruff `All checks passed!`; after merging
main (`2313379`) the run is `2901 passed, 470 skipped` — fully green. The
one earlier failure, `test_towns_117_fix::test_fixed_csv_is_a_pure_reorder_of_the_original`
(live register gained a `status` column, tracked by #413/#427), was fixed on
main itself (b273462 widens the tolerated extra columns to
`{"non_spatial", "status"}`); merging main into this lane brings that fix in,
so the lane check no longer fails on it.

### Red/green evidence

- `evidence/primapharme-429/red.log` — base SHA `5127d8f` at top; adapter
  removed and registrations restored to base, `uv run pytest
  tests/test_primapharme.py -v` → collection fails with
  `ModuleNotFoundError: No module named 'crawler.store.primapharme'`.
- `evidence/primapharme-429/green.log` — verified commit `2313379` (the
  merge of main) at top; `tests/test_primapharme.py` 9 passed; cross-chain
  command (istarske + cakovec + chain_categories + primapharme) 77 passed;
  `ruff check`, `ruff format --check` (410 files formatted) and `ty check`
  all green.

### CI format fix

The CI build job runs `ruff format --check --diff`, which the lane check
(lint-only `ruff check`) does not. The first pushes failed there on 3 lane
files; fixed by `9d49e20` (tests/test_primapharme.py) and `0a93473`
(adapter + scratch_counts.py). After `0a93473` the format leg is green
locally (407/407 formatted).

## 8. Blockers / notes for the lead

- No blockers. PR #457 opened against main, not merged. After main moved
  (the ljzz-430 lane, b273462) the PR went CONFLICTING on the shared
  registration files; resolved by merging `gh/main` into the lane branch
  (merge commit `2313379`). The merge is pushed, the PR is MERGEABLE again,
  and the full lane check is green (see §7). The merge brought main's
  `test_towns_117_fix` fix and the `ljzz` chain registrations; both chains
  are present in `crawl.py`, `daily.py`, `chain_names.py` and
  `chain_categories.py` and the registry test passes.
- `enrichment/stores.csv` edit skipped (outside owner globs); the adapter
  uses an adapter-local census-verified dict instead.
- CHANGELOG.md: entry initially uncommittable (lane pre-commit hook refuses
  files outside lane-owners); the lead chose option 1 and extended this
  lane's glob, committed as follow-up 111a068 and pushed.
- GitHub comment on issue #429 ends with "[DSH agent]" per lane rules.