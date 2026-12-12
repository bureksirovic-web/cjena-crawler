# FIX report — PR #467, S2-1 store-location collapse (fix lane, 2026-12-12)

Lane: fix-467-store-location. Branch `lane/lepes-448`, base head cd114bde.

## Finding (verified real)

`crawler/store/lepes.py` keyed its per-location "best file" dict by the bare
branch id (the leading digit run of the file name). The census
(`~/Research/jobs/2026-12-06-cjena-hr/pharmacies-20261211/pharmacies.csv`)
records 3 Ljekarne LEPEŠ rows at 2 addresses (Trg S. Tuđmana 4, Veliko
Trgovišće — HQ row + dispensing-unit row; Gajeva 4, Tuhelj), all sharing the
SAME census URL (branch id 70300524887). `EXPECTED["lepes"] = (2, 2, 2)`
expects 2 stores; keying by bare branch id collapses two physical locations
into one store, silently dropping one location's price list.

## Verification of the orphaned change (kept, not discarded)

The uncommitted change rewrites `PRICE_FILE_PATTERN` to capture a `location`
group and keys stores by `"<branch-id>-<location token>"`. Verified:

1. **Pattern matches real filenames.** Live-probed (read-only GET of
   `https://ljekarne-lepes.hr/web/cjenik/34141/`, HTTP 200, 2026-12-12):
   the index publishes TWO distinct location tokens under branch id
   70300524887:
   - `..._LJEK-JED-TUH-TOPLICE_101_ROBA_...` (Tuhelj/Toplice dispensing unit)
   - `..._TRG-S-I-F-TUĐMANA-4_100_ROBA_...` (Veliko Trgovišće HQ address)
   The new regex captures branch/location/type/date/time correctly for both
   real names (checked with the actual `PRICE_FILE_PATTERN`), including the
   singular `USLUGA` token the live site uses.
2. **Two-location claim is LIVE-VERIFIED** (not fabricated): the two file
   names above are from the live index, not only the census. The census alone
   shows one URL for all 3 rows; the live probe confirms the second location.
3. **S3-a barcode claim verified**: the live TRG-S-I-F-TUĐMANA-4 file
   (20261203_0729) publishes valid EAN-13s in both barkod and ean_barkod
   columns (e.g. 3518646058370), unlike the census sample (empty barcodes).
   The preference code handles both shapes.
4. **Date-skip fix preserved**: the `try/except ValueError` around
   `datetime.date(...)` from the prior commit (cd114bde) is intact.
5. **Fail-closed preserved**: `CrawlerBlocked` on missing/malformed files and
   on an index with no recognized goods lists is unchanged.
6. One defect found and fixed during completion: `iter_stores` logged the
   now-removed `branch` variable (NameError on every yielded store); changed
   to `store_id`.

## Red-first test

`tests/test_lepes.py::test_two_locations_under_one_branch_id_yield_two_distinct_stores`
uses the two REAL file names under the same branch id.

- **RED** against pre-change code (HEAD cd114bde's `lepes.py` restored):
  `AssertionError: assert 1 == 2` — the bare-branch-id key collapses the two
  locations; the TRG file is dropped. (7 tests fail total against the
  pre-change code; the dedicated split test fails with `assert 1 == 2`.)
- **GREEN** after the fix: `uv run pytest tests/test_lepes.py -q` →
  `30 passed in 0.49s`.

Existing behavior pins still hold: date-skip
(`test_get_index_page_skips_links_with_invalid_dates`,
`test_invalid_date_link_is_skipped_not_fatal`), fail-closed
(`test_failed_branch_download_marks_chain_incomplete`,
`test_malformed_branch_file_marks_chain_incomplete`,
`test_index_without_goods_lists_marks_chain_incomplete`), robots.txt
fail-closed, provenance (#581).

## Full suite

`uv run pytest -q` → **3306 passed, 471 skipped, 0 failed** (199.74 s).
The known-acceptable `tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`
passed in this run; nothing chased.

`ruff check` and `ruff format --check` on `crawler/store/lepes.py`,
`tests/test_lepes.py`, `crawler/cli/daily.py`: all clean.

## Files changed (staged)

- `crawler/store/lepes.py` — location-aware store key (the fix).
- `tests/test_lepes.py` — red-first split test + updated expectations.
- `crawler/cli/daily.py` — comment-only correction of the sample description.
- `CHANGELOG.md` — entry for the fix under Unreleased.

## Head / push

PR head re-fetched immediately before push: cd114bde (unchanged from base).
Pushed via `gh`; verified with `git ls-remote gh lane/lepes-448` and
`gh pr view 467 --json headRefOid`. Luna must re-review (head changed).