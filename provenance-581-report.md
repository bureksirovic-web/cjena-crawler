# provenance-581 report — per-price provenance in the crawler (issue #581)

**Lane:** `provenance-581` (branch `lane/provenance-581`) · **Date:** 2026-12-08 · **Scope:** crawler side only (models, output columns, one adapter as proof, tests)

## Verdict

DONE (crawler side). `Product` now carries optional provenance fields; normalized
`prices.csv` carries them as appended columns; the konzum adapter populates them
from data it already parses. Existing adapters are unaffected (fields are optional,
None-defaulted; None writes an empty cell). Full test suite green: 1365 passed,
7 skipped.

## Fields added (crawler/store/models.py)

On `Product`, all optional with None defaults:

- `source_file: Optional[str]` — original published file name
- `source_row: Optional[int | str]` — row identifier within that file
- `published_date: Optional[date]` — retailer's list publication date
- `source_url: Optional[str]` — URL the file was downloaded from

## Columns added (crawler/store/output.py)

`PRICE_COLUMNS` gains, at the end (the file's own append-only rule):

`source_file`, `source_row`, `published_date`, `source_url`

`price_row()` populates them; `published_date` is written as ISO, None becomes
`""` per the existing `clean_row` convention. Older archives lack the columns
entirely; readers treat an absent column as no provenance (same convention as
lat/lon, #93).

## Konzum wired as proof (crawler/store/konzum.py)

`get_store_prices` now calls `stamp_provenance(products, csv_url)`, which sets
from data the crawler already parses:

- `source_file` — the decoded file name from the URL path
- `source_url` — the download URL itself
- `published_date` — parsed from the `FILE_DATE_PREFIX` (`20261127-…`), only when
  it parses as `%Y%m%d`; None otherwise
- `source_row` stays None: Konzum publishes no per-row identifier, and none is
  invented (data-honesty rule).

No other adapter was touched.

## Tests (tests/crawler/test_provenance.py, fixture tests/fixtures/provenance/konzum_sample.csv)

1. New columns are appended to `PRICE_COLUMNS`; the original ten are unchanged.
2. A Product with provenance round-trips: `price_row`/`clean_row` and the full
   `ChainWriter` → `prices.csv` carry file name, row, ISO date and URL.
3. A Product without provenance (all None) still normalizes: empty cells, no
   KeyError, through both `price_row` and the writer.
4. Konzum stamps non-null `source_file` and `published_date` from a fixture
   (fetch stubbed with `monkeypatch`; no network).
5. A URL without the date prefix leaves `published_date` None, source_file/URL
   still set.

## Checks run

- `uv run ruff check .` — All checks passed
- `uv run ruff format --check .` — 214 files already formatted
- `uv run pytest -q` — 1365 passed, 7 skipped, 0 failed (9m31s)
- No database touched: tests are pure unit tests, no live cjena DB, no ports.

## Follow-ups (separate lanes, NOT done here)

1. **DB columns:** `psql.sql` `prices` table (and the importer in
   `service/db/import.py`) needs provenance columns so the values can land in
   Postgres. Not owned by this lane; filed as follow-up, not edited.
2. **v2 API exposure:** `service/routers/v2.py` price rows need the fields so
   `web/lib/price-provenance.ts` (fail-closed) starts returning real data with
   no UI change. Not owned by this lane; filed as follow-up, not edited.
3. Other adapters (lidl, plodine, …) can populate provenance the same way once
   their sources expose it; this lane wired only konzum as proof.