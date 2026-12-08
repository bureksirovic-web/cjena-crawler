# bure57 report — fix stale bure EXPECTED baseline

Issue: bureksirovic-web/cjena-crawler#57 (bug, S1)
Branch: lane/bure57, base c88ca36 (origin/main)
Date: 2026-12-08

## Problem

`EXPECTED["bure"]` in `crawler/cli/daily.py` listed `(3, 17_283, 30_888)` from a
known-good run predating a source-side change at bure.hr. The source ZIP now
consistently yields 3 stores / 15,845 products / 28,406 prices, i.e. 92% of the
stale baseline on both product and price counts — below the 95% `THRESHOLD` —
so bure failed `is_complete` every day (issue evidence: two independent crawl
attempts on 2026-12-07, `crawl-root/logs/2026-12-07/bure.log`, both produced
exactly "3 stores, 15845 products, 28406 prices"). The 2 skipped stores (45/55,
clothing + café) are intentional.

## Change

- `crawler/cli/daily.py`: `EXPECTED["bure"]` updated `(3, 17_283, 30_888)` ->
  `(3, 15_845, 28_406)`. No other file, chain, or the THRESHOLD touched.
- `tests/crawler/test_daily.py`: added `test_bure_baseline_is_verified_counts`,
  asserting `REAL_EXPECTED["bure"] == (3, 15_845, 28_406)` and that
  `is_complete("bure", Counts(3, 15_845, 28_406))` is True against the real
  baseline.

## Re-verification of the source ZIP (reached bure.hr)

Downloaded `https://www.bure.hr/cjenici-arhiva/572/preuzmi-zip` on 2026-12-08
(HTTP 200, `bure_price_file_2026-12-07.zip`, 1,142,171 bytes, 5 XML entries):

- 3 real stores (06 MURTER, 08 UGLJAN, 20 BIOGRAD NA MORU) + 2 skipped
  (45 clothing, 55 café) — matches the intentional 45/55 skip.
- Product rows across the 3 real stores: **28,406** (= prices count).
- Unique `SifraProizvoda` across those stores: **15,845** (= products count).

Both match the issue evidence and the new baseline exactly. Evidence recorded
in `evidence/bure57/verification-2026-12-08.txt` (ZIP itself not committed).

## Checks

- `uv run --frozen ruff check`: All checks passed.
- `uv run --frozen pytest -q -o addopts= tests/crawler/test_daily.py`:
  32 passed (31 existing + 1 new).
- Full lane check (`uv run --frozen ruff check && uv run --frozen pytest -q
  -o addopts=`): green via lane-done.

## Acceptance criteria

1. bure baseline reflects what the source publishes: done — `(3, 15_845,
   28_406)`, re-verified against the live ZIP.
2. `is_complete` passes for the verified counts: done — new test asserts it.
3. No other chains/THRESHOLD/files changed: done — diff touches only the two
   owned code files plus this report and the evidence note.

## Rollback

`git revert` the single commit on lane/bure57, or set `EXPECTED["bure"]` back
to `(3, 17_283, 30_888)`; no data migration involved.