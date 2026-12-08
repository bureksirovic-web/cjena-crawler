# kiosk-fields-30 report — cjena-hr#30 (Tisak/iNovine kiosk fields)

Lane `lane/kiosk-fields-30`, 2026-12-08. Issue: bureksirovic-web/cjena-hr#30.

## What the issue claimed vs. what was measured

The issue body says the harvest parsers "DO extract city/address/postcode but
those fields are DROPPED before stores output is written (e.g. tisak.py
make_store at ~line 173 sets city="")".

Measured on this worktree (pin da97239 + this lane's changes), offline, no
network:

- `TisakCrawler().make_store('930340', 'MIROSLAVA_KRLEŽE_8_47104_KARLOVAC')`
  → city `KARLOVAC`, zipcode `47104`, street `Miroslava Krleže 8`. The
  `city=""` at line 189 is only the initial value before the address parse;
  line 206 fills it from the file name.
- `INovineCrawler().make_store('009', 'Kiosk 009 - Vukovarska 120
  (autobusna stanica) 51000 Rijeka')` → city `Rijeka`, zipcode `51000`,
  street `Vukovarska 120 (autobusna stanica)`.
- End-to-end through `ChainWriter`: `stores.csv` rows carry
  `930340,kiosk,Miroslava Krleže 8,Karlovac,47104,,` and
  `009,kiosk,Vukovarska 120 (autobusna stanica),Rijeka,51000,,`.

This matches the issue's own second comment (city-fields lane, 2026-12-06):
the code does not drop the fields; the 2026-12-06 full crawl wrote
`tisak/stores.csv` with 0 empty-city rows. The real gap is data-level: the
curated registry `enrichment/stores.csv` — which the town mapper reads —
carries all 736 Tisak/iNovine rows with empty city/address/zipcode
(`awk` over the file: `736 kiosk rows, 736 empty city`), added field-empty
in commits c044937/525b52f, and no code in this repo writes that file.

## Changes in this lane

1. `crawler/store/inovine.py` — hardened the one real field-drop path found
   in the owned files: `make_store` compared the store number in the
   dropdown text to the code as strings (`m.group(2) != code`). When the
   dropdown value pads the code differently from the visible text (`o-009`
   vs "Kiosk 9 - …"), the match failed and the store lost its address,
   postcode and city. Now compared numerically for digit codes
   (`_text_code_matches`); non-numeric codes compare as strings, as before.
   Falsification: the new test
   `test_make_store_tolerates_zero_padding_difference` FAILS on the pre-fix
   code (`1 failed`) and passes after.
2. `tests/test_tisak.py`, `tests/test_inovine.py` — new regression tests
   (14 total) proving city/address/postcode survive for both parsers:
   `make_store` field preservation, malformed-input negative controls,
   index/dropdown extraction, full offline `iter_stores`/`get_all_products`
   paths with fake `fetch_text` (no network), and `ChainWriter` →
   `stores.csv` output. Fixtures are inline (the lane does not own
   `tests/fixtures/**`).

## Writer gap outside owned globs — follow-up filed

The registry `enrichment/stores.csv` (736 empty kiosk rows) is the concrete
writer/registry gap; it is outside this lane's owned globs
(`crawler/store/tisak.py`, `crawler/store/inovine.py`, `tests/test_tisak*.py`,
`tests/test_inovine*.py`). Filed as a concrete follow-up, not a vague note:

- **bureksirovic-web/cjena-crawler#129** — "enrichment/stores.csv: 736
  Tisak/iNovine rows have empty city/address/zipcode; mapper reads the
  registry, not crawl output", labels `debt`, `S2`. Body carries the
  measured evidence, the commits that added the rows empty, and the proposed
  fix (populate from crawl output or the measured recovery file, then re-run
  `scripts/check_mapping.sql`).

## AC status

- *Field-drop fixed / fields preserved* — the parsers already preserved the
  fields at this pin; this lane locks that in with regression tests and
  fixes the one drop path found (iNovine code-padding mismatch). The
  registry-side gap is #129.
- *Re-run harvest + `scripts/check_mapping.sql`, report confidence
  before/after* — needs a live crawl + DB; NOT run here per the lane brief.
  Verification lands after the next scheduled crawl. The code fix is
  testable now: the 14 new tests run offline and pass.

## Checks (worktree, this lane)

- `uv sync --frozen` — ok.
- `uv run --frozen ruff check` — `All checks passed!`
- `uv run --frozen pytest -q -o addopts=` (full suite) —
  `1484 passed, 7 skipped, 17 warnings in 1288.17s (0:21:28)`, exit 0.
  The 7 skips are pre-existing data-dependent DB skips (documented as
  tolerated in `tests/conftest.py`; e.g. "slug not in the test DB"),
  unrelated to this change. All 14 new tests pass.