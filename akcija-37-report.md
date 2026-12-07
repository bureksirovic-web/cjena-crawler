# akcija-37 report — Fixes bureksirovic-web/cjena-crawler#37

## What changed

`service/price_flags.py` — the fake-discount classifier no longer accuses
chains whose sale rows carry `special == regular`:

1. **New neutral verdict** `Verdict.NO_DISCOUNT = "no-discount"`.
2. **Rule 2 split** (was: `current >= regular` → NOT_GENUINE for every sale):
   - `special > regular` (both valid) → still **NOT_GENUINE**: the row itself
     is positive evidence the discount is fake (in-row fact, no history needed).
   - `special == regular` → **no in-row evidence either way**. This is the
     normal shape of a sale row since 2026-11-17 (chains publish one price
     column; the importer stores it as both regular and special — measured
     live: 902,029 rows with `regular_price == special_price`, zero differing;
     see `evidence/price-flags/live_demo.py`). The row falls through to the
     reference comparison:
     - a reference (`best_price_30` or own history) at or below the claimed
       price → **NOT_GENUINE** (positive evidence: the price never dropped
       below the claimed price, or a lower day existed);
     - no reference, or every reference above it → **NO_DISCOUNT** (neutral;
       no accusation).
3. **Docstring rule 2 amended deliberately** (old text said special >= regular
   is always NOT_GENUINE): the new text states the neutral state and reserves
   NOT_GENUINE for positive evidence, per the issue.
4. `crawler/store/konzum.py` — **comment only**: documents why sale rows
   arrive with `regular == special` and points at the new neutral handling.
   No behavior change (the importer, `service/db/import.py:510`, sets
   `regular_price = price`; that file is not owned by this lane).

Unchanged: `GENUINE`, `INSUFFICIENT_HISTORY`, the depth gate, the window
filter, the tie rule for `special < regular` rows, and every payload key.
`FlagResult.numbers()` keys are identical; only a new string *value*
(`"no-discount"`) can appear in `verdict`.

## Tests (`tests/test_price_flags.py`, owned)

- New `test_equal_special_and_regular_is_neutral_not_fake`: the measured live
  shape (2.59 == 2.59, no evidence) → NO_DISCOUNT, explicitly not NOT_GENUINE.
- New `test_equal_special_and_regular_with_lower_history_is_not_genuine` and
  `..._with_best_price_30_below_is_not_genuine`: positive-evidence fakes stay
  NOT_GENUINE.
- New `test_genuine_when_history_shows_a_real_drop`: genuine discount carried
  by history alone.
- Old `test_not_genuine_when_special_at_or_above_regular_needs_no_history`
  (encoded the bug) split into the `special > regular` case (still
  NOT_GENUINE) and the new neutral case.
- Wording test and the one-story test updated for the fourth verdict.
- Not owned, untouched, still green: `tests/test_v2_akcija_wiring.py` (its
  in-row-fact case uses special 4.99 > regular 3.99 → still NOT_GENUINE).

## Proof

```
uv run --frozen ruff check          → All checks passed!
uv run --frozen pytest -q -o addopts= → 737 passed, 5 skipped
```

Full outputs: `evidence/akcija-37/acceptance.txt`; behavior demo (the four
shapes above, printed verdicts): `evidence/akcija-37/behavior-demo.txt`.

## Follow-ups (not this lane)

- **Router/frontend**: `service/routers/v2.py` (owned by another lane) passes
  `verdict` through `_flag_payload` unchanged, so `"no-discount"` flows to the
  frontend as a new value. The frontend (cjena-hr repo; the rose
  "NIJE PRAVA AKCIJA" label lives there, not here) must render
  `no-discount` neutrally and show the rose label only for `not-genuine`.
- **PR body** (done): the lane tool titled PR #50
  (https://github.com/bureksirovic-web/cjena-crawler/pull/50)
  "Fixes bureksirovic-web/cjena-hr#37", but issue #37 is in cjena-crawler;
  the body was corrected with `gh pr edit 50 -R bureksirovic-web/cjena-crawler`
  so the first line reads `Fixes bureksirovic-web/cjena-crawler#37`
  (precedent: PR #46). CI green; issue closes when the PR merges.