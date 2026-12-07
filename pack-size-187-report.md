# pack-size-187 report — Fixes bureksirovic-web/cjena-hr#187

Lane: `lane/pack-size-187`, base `521b32e`. Verdict: **DONE**.

## Findings addressed (issue #187, S2, crawler)

1. **Identity gate blocked real comparisons.** `_identity_problem` required
   every offer to share one `product_id`. A 1 l and a 2 l pack of one product
   are different SKUs and carry DIFFERENT `product_id`s, so genuine pack-size
   comparisons were refused.
2. **Flat `_QUANTITY_CONSISTENCY_RATIO = 10` was arbitrary** — too loose (the
   4-vs-1 kom Duracell data error on product_id=530 was accepted and produced
   a bogus ~73% "saving") and too strict (100 g vs 5 kg = factor 50, 1 vs 12
   pieces = factor 12 were refused).

## Fix (service/pack_size.py)

- **Identity gate (finding 1):** differing non-null `product_id`s no longer
  refuse by themselves. They are corroborated as ONE product at different
  sizes when every display name carries a size token (a bare number, e.g.
  "0,5", "12", "420") and the name stems — tokens after removing size tokens
  and known unit aliases — agree across all offers ("COCA COLA 0,5 L PET" vs
  "COCA COLA 1,5 L PET" → stem {coca, cola, pet} → confirmed). A shared
  generic name without size tokens ("Kuhinjsko pomagalo") or unrelated stems
  ("KESA ZA SMEĆE" vs "MLIJEKO CJELOVITO") still refuse with
  "different product ids". The code fallback stays chain-local
  (service/db/import.py:172); brand check unchanged.
- **Quantity consistency (finding 2):** the flat 10x ratio is replaced by
  `_PLAUSIBLE_QUANTITY_RANGE` (per-family normalised-quantity ranges: MASS
  0.5 g–200 kg, VOLUME 0.5 ml–500 l, PIECE 0.1–10000) plus a same-SKU rule:
  offers sharing ONE `product_id` are the same pack at different chains, so
  rows spelled differently whose normalised quantities differ are a DATA
  ERROR and refused with "quantity inconsistency" (the Duracell shape).
  Everywhere else (name-corroborated ids or code fallback) quantities are
  genuine pack sizes and are refused only outside the plausible range.
- Public API stable: `ProductOffer`, `QuantityFamily`, `compare_pack_sizes`,
  `PackComparison`, `OfferEvaluation` unchanged; module docstring decision
  rules 0/7/8 updated.

### Design note: the one tension the tests pinned

The legacy suite (tests/test_pack_size.py, not owned by this lane) pins
same-product_id groups with IDENTICAL names and quantities 1 vs 4 kom as
genuine pack sizes (`test_plausible_pack_size_spread_still_recommends`), while
#187 pins same-product_id groups with DIFFERENT names and a 4-vs-1 kom gap as
a data error (`test_same_product_id_quantity_gap_is_data_error`), and the
legacy suite pins identical names with quantities 4/1/0.096 as refused
(`test_conflicting_quantities_refuse_instead_of_recommending`, spread 41.7).
The only signal separating the first two cases is name identity, so the
same-SKU data-error rule fires when names differ; identical-name groups fall
through to the plausibility range, which still refuses the 0.096 kom outlier.
Both suites pass simultaneously; the rule is documented in the module
docstring (rule 8).

## Red→green proof

- **Prefix (unfixed module, dead lane's tests as committed):**
  `evidence/pack-size-187/prefix-run.log` — **4 failed, 3 passed**
  (the 3 passes are the regression guards + unchanged-shape test).
  Failures: `test_same_sku_different_pack_sizes_now_compare`,
  `test_legitimate_100g_vs_5kg_not_refused`,
  `test_legitimate_1_vs_12_pieces_not_refused`,
  `test_same_product_id_quantity_gap_is_data_error`.
- **Postfix:** `evidence/pack-size-187/postfix-run.log` — **7 passed**.
- Logs were regenerated after `ruff format` so they match the committed bytes
  (prefix run via `git stash` of the fix).

## Checks

- `uv run pytest tests/test_pack_size_187.py -v` → 7 passed.
- `uv run pytest` (FULL suite) → **629 passed, 1 skipped** in 42.73s; no
  cjena_rw auth failure (#193 race did not occur, no retry needed).
- `uv run ruff check` → All checks passed; `uv run ruff format --check` →
  formatted (CI runs `ruff format --check` repo-wide, so the dead lane's test
  file was reformatted — whitespace only, no test semantics changed).
- `uv run ty check` → All checks passed.

## Do-not-touch compliance

:8123 untouched; DB read-only (no DB access needed — tests are pure); no
services restarted; only owned files changed (service/pack_size.py,
tests/test_pack_size_187.py, evidence/pack-size-187/*, this report).

## Blockers

None.