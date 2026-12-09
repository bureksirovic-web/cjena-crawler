# metro-pack-217 report — canonicalise_pack fails closed on Metro case quantity

Issue: bureksirovic-web/cjena-crawler#217 (S2). Branch `lane/metro-pack-217`,
base `gh/main` (d6a97ec). Worktree `~/worktrees/cjena-crawler/metro-pack-217`.

## What changed

`service/pack_size.py` — `canonicalise_pack`, step 4 (disagreement resolution):

- When the name token and the quantity candidate disagree AND the quantity
  string parses to a positive size whose OWN embedded unit (`quantity_source
  == "quantity"`) is in the SAME family as the display `unit` field, the
  retailer quantity string wins: `family`/`size` come from the quantity,
  `source = "quantity"`, `disagreement = True`, and a `#217` warning is logged
  ("using the retailer quantity").
- Otherwise the #482 name-first rule is unchanged (name wins, `#482` log).
- Bare quantities (unit field / name annotation only), unknown units, and
  other-family quantities still fail closed — no new trust surface.

The router (`service/routers/v2.py`) already derives
`unit_price_min = min_price / base_quantity` from a trusted canonical pack, so
no router change was needed: once `canonicalise_pack` returns the case size,
the published `unit_price_min` is `min_price / size` and `base_quantity = size`.

## Evidence (live :8123, read-only, 2026-12-09)

- EAN 3850171710119, metro code 184724, name "1L TENA SUNCOKRETOVO ULJE",
  unit "L", quantity "10 L", min_price 15.75 → before: base_quantity 1.0,
  unit_price_min 15.75 (== min_price, the #45 "no pack" signature).
- EAN 3858882210034, metro code 12801, name "1L ZVIJEZDA ULJE SUNCOKRET",
  unit "L", quantity "15 L", min_price 25.04 → before: base_quantity 1.0,
  unit_price_min 25.04.

Expected after fix: €1.58/L (15.75/10) and €1.67/L (25.04/15) at cent
precision; base_quantity 10 and 15.

## Tests

`tests/test_pack_size_217.py` (new, 8 tests): pure-function cases for both
Metro EANs, the override log, and guards that the #482 name-first rule and
the fail-closed behaviour are unchanged; router-level cases asserting
`unit_price_min != min_price` and `base_quantity` = case size for both EANs.

## Verification

- `uv run --frozen pytest -q -o addopts= tests/test_pack_size_217.py` → 8 passed.
- Relevant suites (217 + 482 + 598 + 610 + 45 + pack_size + 187) → 112 passed.
- `uv run --frozen ruff check .` → All checks passed.
- `uv run --frozen ruff format --check` (changed files) → clean.

## Rollback

`git revert` the two commits on `lane/metro-pack-217`, or merge the PR with
`--revert`; the change is confined to `canonicalise_pack` step 4 and is
additive (a new branch in the disagreement resolution).
