# drain-363 report — Luna BLOCK resolution, PR #363 (issue #274)

**Lane:** drain-363-tiebreak · **Date:** 2026-12-11 · **Timebox:** 25 min (met)
**PR:** bureksirovic-web/necesrazbojnice-crawler#363, branch `lane/rc1-t1c`
**Verify-first:** `gh pr view 363 --json headRefOid,mergeable` → head `806704f534e248793dc48dc33605ed5cc0d1dd09` (unchanged from the BLOCK sha), MERGEABLE, OPEN. No newer Luna verdict; finding reproduced as stated.

## Finding (Luna VERDICT: BLOCK)

`tests/test_town_offers_264.py` — `test_nearest_ties_break_by_cheaper_then_store_code`
claimed to verify the tie-break chain "cheaper, then store_code", but both tie
branches (`tie-zzz`/`tie-aaa`) priced `TIE_EAN` identically (3.33) at identical
coordinates, so only the `store_code` dimension was ever exercised. A production
change dropping the `eff_price` key would have kept the test green.

## Fix (TEST-ONLY)

Production tie-break in `service/routers/v2.py` (`_aggregate_chains`,
nearby-priced representative) already implements the ticket semantics:
`min(key=(distance, eff_price, store_code, store_id))` with unknown distance
sorting LAST (`math.inf`). **No production change needed** — v2.py is restored
to head bytes (`git status` shows only the test file modified).

Test changes in `tests/test_town_offers_264.py` (owned glob):

1. **New fixture pair for the price dimension:** towns `tie-dear`/`tie-cheap`
   at the IDENTICAL coordinates 45.045/16.50 (exact distance tie with the
   existing pair, 5 km from seat `tiewseat`); stores `aa-dear` (8.88, DEARER)
   and `zz-cheap` (1.11, CHEAPER). Insertion order and codes are chosen so
   that a `store_code`-only tie-break AND a `store_id`-only tie-break both
   answer the dearer branch (`aa-dear` < `zz-cheap` lexicographically, and
   `aa-dear` inserted first → smaller serial id). Only the price dimension can
   pick `zz-cheap`. New EAN `TIE_PRICE_EAN = 3859890104963`; fixture comment
   block updated to describe both tie dimensions.
2. **Renamed** `test_nearest_ties_break_by_cheaper_then_store_code` →
   `test_nearest_price_tie_breaks_by_store_code` (it verifies the exact-price
   tie → store_code dimension; comment now says so and cross-references the
   new test).
3. **Added** `test_nearest_equal_distance_cheaper_wins`: equal distance,
   different prices; asserts the cheaper branch (`Tie Cheap`, min_price 1.11)
   is the representative.

## Falsification evidence (fail-vs-wrong-impl, pass-vs-current)

Both mutations applied temporarily to `service/routers/v2.py` then reverted:

| Mutation | Result |
|---|---|
| drop `eff_price` from the representative key (store_code-only) | `test_nearest_equal_distance_cheaper_wins` FAILED (`assert 'Tie Dear' == 'Tie Cheap'`); store_code test passed |
| drop `store_code` from the key (price + store_id only) | `test_nearest_price_tie_breaks_by_store_code` FAILED; price test passed |

Each test isolates exactly one tie-break dimension and fails against the
corresponding wrong implementation; both pass against the current production
code.

## Prove results

- `uv run pytest tests/test_town_offers_264.py -q -k 'nearest or unknown or parity'` → **5 passed**, 11 deselected (baseline at head 806704f5 was 4 passed; the +1 is the new price-dimension test).
- `uv run pytest tests/test_town_offers_264.py -q` (full file) → **16 passed**.
- `uv run ruff check tests/test_town_offers_264.py` → All checks passed.
- `uv run ruff format --check tests/test_town_offers_264.py` → 1 file already formatted.
- `uv run ty check service/ tests/` → All checks passed.

DB: throwaway scratch DB via `tests/_db_provision.py` (`provision_scratch`);
staging `cjena_api_test` untouched, not reseeded. No prod touched, no ports
used, no Croatian UI text added.

## Owned files committed

- `tests/test_town_offers_264.py` (fix)
- `drain-363-report.md` (this file)

`service/routers/v2.py` NOT committed (mutation was proof-only; production
already correct). `basket_lines.py`, `test_basket_lines.py`, `basket_opt.py`,
`CHANGELOG.md` untouched.

## Blockers

None. Pushed to `lane/rc1-t1c` (fast-forward, no force) updating PR #363.
Not merged (per brief).