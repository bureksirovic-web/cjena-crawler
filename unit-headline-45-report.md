# unit-headline-45-report.md

## Bug: cjena-crawler #45 (S1, F14) — unit_price published with wrong unit

**Live measurement (2026-12-07, read-only on cjena via cjena_ro):**

Product EAN 3850108020601 ("MLIJEKO 0,2 ZB", VINDIJA) at chain "stridon":
- `unit` column: `"kom"` (sales unit — how the product is sold)
- `quantity` column: `"1 L"` (quantity string)
- `unit_price`: 2.25 EUR (per litre — 0.45 EUR / 0.2 L carton = 2.25 EUR/L)
- API published: `unit="kom"`, `unit_price_min=2.25` → ProductCard rendered "2,25 €/kom" next to a per-litre price.

Root cause: `_aggregate_chains` published `base_unit or head["unit"]`, where `parse_base_unit` maps the unit column token "kom" to base "kom" (countable). The `unit_price` column (per `service/pack_size.py:253` docstring) is "EUR per base unit of the family (per kg / per l / per piece)" — per the product's TRUE base-unit family, not the sales unit in the unit column.

## Fix strategy

Conservative, data-supported-only relabel in `_aggregate_chains`:

1. **Family from quantity token:** the head quantity string's unit token (e.g. "L" in "1 L") is looked up in `service.pack_size._UNIT_ALIASES` to determine the family (VOLUME, MASS, or PIECE). The token names the family; no conversion factor is applied to the prefix value (e.g. "95 G" → MASS family, but the 0.001 multiplier is NOT applied). Unknown tokens ("pak", "set", ...) are never guessed → None.

2. **Family must differ from published unit's family:** `_PUBLISHED_FAMILY` maps normalised unit labels ("kg", "g", "L", "kom") to families. If the published unit already belongs to the same family, no relabel (already correct).

3. **Per-row consistency check (fail closed):** for every row carrying a `unit_price`:
   - `unit_price > 0` (a published 0 is "no unit price");
   - the row's chain_product quantity must name the same family (cross-family → fail closed);
   - `unit_price` must differ from every price on the row (regular/special/effective) — `unit_price == price` is the crawler's per-piece fallback (`base.py:811`), not proof of a per-base price;
   - the implied pack size (`effective price / unit_price`) must fall inside `service.pack_size._PLAUSIBLE_QUANTITY_RANGE` for that family — outside the range is a data error, not a per-base price.

4. **No unit_price anywhere:** nothing to label → keep the sales unit.

5. **Any inconsistency:** fail closed → keep the sales unit. No conversion factor is ever invented; `unit_price` is re-labelled, never re-computed.

The `raw_unit` field (verbatim crawled column) is always preserved unchanged.

## Measurements

### Bug case (live, read-only on cjena, 2026-12-07)

After the fix, the bug case now publishes correctly:

```
chain=stridon  unit='L'  raw_unit='kom'  quantity='1 L'  unit_price_min=2.25
```

The stridon row now shows `unit='L'` (the base unit `unit_price` is per), while `raw_unit='kom'` (the crawled column) is preserved. Other chains (ktc, trgocentar, branka) already published `L` correctly and are unchanged.

### Full test suite

```
733 passed, 5 skipped, 17 warnings in 95.54s
EXIT:0
```

v2 router tests: 50/50 passed (test_v2_public.py, test_v2_akcija_wiring.py, test_v2_search_251.py, test_unit_headline_45.py).

New tests: 17/17 passed (tests/test_unit_headline_45.py).

### Blast radius (live, read-only on cjena, 2026-12-07)

Candidate set: chain_products whose unit column is piece-family and whose quantity ends in a known family token (all 29 tokens in `_UNIT_ALIASES`).

```
229,745 candidate (product, chain) rows
  relabeled rows:  89,535
  kept rows:      121,499
```

Per chain (relabeled, kept):
```
boso           relabeled=5514   kept=6764
branka         relabeled=10157  kept=1279
djelo_vodice   relabeled=9425   kept=8871
inovine        relabeled=779    kept=7661
konzum         relabeled=18263  kept=29558
plodine        relabeled=17989  kept=30195
ribola         relabeled=5281   kept=1310
stridon        relabeled=8242   kept=19529
studenac       relabeled=155    kept=0
tisak          relabeled=750    kept=10383
trgocentar     relabeled=34     kept=4110
vrutak         relabeled=12946  kept=1839
```

Sample relabeled rows (all correct — unit_price was genuinely per-base):
```
boso:   'kom'->'kg'  qty='100 G'   name='VATA IPEK 100 g'
branka: 'kom'->'kg'  qty='0.100 KG' name='VATA 100g IPEK'
boso:   'kom'->'kg'  qty='480 G'   name='GRAH ZOREL 800 g SMEĐI'
boso:   'kom'->'L'   qty='125 ML'  name='ACET. SOLV. 125 ml ZA NOKTE'
konzum: 'kom'->'kg'  qty='0.30 kg' name='BISKVIT JAFFA KEKS NARANČA 300g'
```

## Residual note

Rows where `unit_price == price` (the crawler's per-piece fallback, `base.py:811`) are NOT relabeled. This is measured: 450,611 chain_products have all rows with `unit_price == price` (indistinguishable from the fallback). These rows keep the sales unit because there is no separate per-base price to label. The relabel only fires when `unit_price != price` AND the implied pack size is plausible for the family.

## CI note

The Build workflow (`.github/workflows/ci.yml`) **does** run on `pull_request` (trigger configured; measured: PR runs fire on lane branches and this PR). The earlier caveat that "the Build workflow does not schedule PR runs" is outdated for the current repo state.

However, the lane-check command (`uv run --frozen ruff check && uv run --frozen pytest`) does **not** include `ruff format --check` or `ty check`, which CI runs. A format-only issue can therefore pass the local lane-check but fail CI. This PR's second commit (`0c113d6`) is exactly that: a `ruff format` fixup (blank line, line wrap, trailing newlines) that CI caught after the local lane-check passed.

All checks are green locally and match what CI runs:
- `ruff check`: All checks passed
- `ruff format --check`: 133 files already formatted
- `ty check`: All checks passed
- `pytest`: 733 passed, 5 skipped, EXIT:0

## Files changed

- `service/routers/v2.py` — added `_quantity_unit_family`, `_unit_price_base_unit`, `_FAMILY_PLAUSIBLE_RANGE`, `_PUBLISHED_FAMILY`, `_FAMILY_BASE_UNIT`, `_QTY_TOKEN_RE`; modified `_aggregate_chains` to call the relabel logic.
- `tests/test_unit_headline_45.py` — 17 tests covering the fix (pure-function + router-level).
- `evidence/unit-headline-45/verify_live.py` — read-only live verification script.
- `evidence/unit-headline-45/live-verification-output.txt` — captured output of the above.