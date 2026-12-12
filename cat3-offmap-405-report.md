# CAT-3 — OFF `categories_tags` → leaf map (crawler issue #405)

Lane `lane/cat3-offmap-405`. S2 of the CAT-3 enrichment track.

## Verdict

GREEN. The batch classifier now consumes Open Food Facts `categories_tags`,
maps specific leaf-level tags to crawler taxonomy leaves, tolerates hierarchy
ancestors, and quarantines everything it cannot resolve with a named reason.
All four CI checks pass (see below). No database, no taxonomy, rule-priority,
threshold, or schema changes.

## What was built

1. **`data/off_map.yaml`** — a flat `tag → leaf` map (28 entries, 18 distinct
   leaves, all leaf ids validated against `data/taxonomy.yaml`). It maps
   *specific* OFF tags only; generic hierarchy ancestors are deliberately left
   out (see `test_off_map_coverage`).
2. **`OFF_ANCESTORS`** in `scripts/ai0/category_batch.py` — a 247-tag set of
   OFF tags that are hierarchy ancestors rather than specific leaves. Because
   `off_map.yaml` stays flat, this constant carries the "which tags are mere
   ancestors" knowledge so a chain like `en:cereal-grains,en:rices` still
   resolves to the specific leaf instead of quarantining.
3. **`Classifier.__call__`** — `off_tags` is now split on both `;` and `,`
   (OFF dumps use commas; the retailer field uses semicolons). An unmapped tag
   that is a known ancestor is tolerated; only tags that are neither mapped nor
   known ancestors trigger `unmapped_off`. Retailer gate, conflict reasons, and
   empty-tags rule-only behavior are unchanged.

### Ancestor derivation (data-driven)

`OFF_ANCESTORS` is derived from the full Open Food Facts dump, not guessed:
`evidence/cat3-offmap-405/derive_off_ancestors.py` computes, for every tag the
map points at, its OFF ancestors (tag `U` is an ancestor of `T` when `U`
precedes `T` in ≥90% of chains containing both, over ≥3 chains), takes the
union, and keeps only tags actually observed among the top10k EANs (the only
tags the batch classifier ever sees). This is why `en:coffees` — the guide's
"generic" example — is tolerated as an ancestor of `en:instant-coffees` even
though it is last-tagged only 66% of the time: a strict last-tag heuristic
would wrongly block it.

## Coverage (the issue #405 metric)

Join: headerless `categories-20261211/top10k.csv` column 1 (EAN) to the OFF
dump `code`, as strings. Reproduced by
`evidence/cat3-offmap-405/coverage_report.py`.

| Measure | Count | % of 10,000 | % of tagged |
|---|---|---|---|
| top10k rows | 10,000 | — | — |
| rows joined to an OFF product | 4,061 | 40.6% | — |
| rows with non-empty `categories_tags` | 2,505 | 25.1% | 100% |
| **tagged rows assigned via OFF map** | **321** | **3.2%** | **12.8%** |

The two denominators the guide asks for are **10,000** (all rows) and **2,505**
(rows that actually carry OFF tags). The conservative, specific-tags-only map
assigns 321 of the 2,505 tagged rows (12.8%); against all 10,000 rows that is
3.2%, because only 25.1% of rows have any OFF tags at all.

### Tagged rows, full breakdown (denominator 2,505)

| Outcome | Count | % of tagged |
|---|---|---|
| assigned via OFF | 321 | 12.8% |
| assigned via rule (OFF gave no specific leaf) | 353 | 14.1% |
| quarantined | 1,831 | 73.1% |

Quarantine reasons among tagged rows:

| Reason | Count | Meaning |
|---|---|---|
| `unmapped_off` | 1,579 | ≥1 tag is neither mapped nor a known ancestor |
| `no_match` | 165 | no rule matched the name |
| `off_rule_conflict` | 52 | OFF leaf and name-rule leaf disagree |
| `retailer_conflict` | 24 | retailer field mixes food and non-food |
| `ambiguous_rule` | 10 | multiple name rules tie |
| `ambiguous_off` | 1 | multiple distinct mapped OFF leaves |

Untagged rows (7,495) are classified by name rules alone: 3,914 assigned
(52.2% of untagged), the rest quarantined — unchanged from pre-#405 behavior.

## Ambiguous assignments

Exactly one tagged row is `ambiguous_off`: EAN `3850102522880`
("KEKS KAROLINA 192G") carries both a tea tag and a biscuit tag, mapping to
two distinct leaves (`caj.caj`, `sl.keksi`). Correctly quarantined for human
review rather than guessed.

## Rule conflicts

52 tagged rows hit `off_rule_conflict` (OFF says one leaf, the name rules say
another). Samples: `TRAJNO SLANO PECIVO ELEPHANT PRETZEL`,
`GLACEAU SMARTWATER ... COCA COLA`, `ART PAŠTETA TUNA`,
`ČOKOLADA DORINA NAPOLITANKE`. These are legitimate disagreements preserved as
quarantine, not silently resolved.

## Unmapped tag frequencies (future map-expansion candidates)

The `unmapped_off` driver is specific tags that are neither mapped nor known
ancestors. Top 20 (count of tagged rows each appears in):

| Tag | Rows |
|---|---|
| `en:sweetened-beverages` | 54 |
| `en:candy-chocolate-bars` | 49 |
| `en:wafers` | 36 |
| `en:chewing-gums` | 33 |
| `en:stuffed-wafers` | 30 |
| `en:tomato-sauces` | 27 |
| `en:sugar-free-chewing-gum` | 27 |
| `en:incorrect-product-type` | 26 |
| `en:non-food-products` | 26 |
| `en:canned-vegetables` | 26 |
| `en:gummi-candies` | 25 |
| `en:viennoiseries` | 22 |
| `en:sweet-pastries-and-pies` | 22 |
| `en:filled-chocolates` | 21 |
| `en:Groceries` | 21 |
| `en:open-beauty-facts` | 20 |
| `fr:pates-a-tartiner` | 18 |
| `en:cereal-flakes` | 18 |
| `en:croissants` | 18 |
| `en:spreadable-fats` | 17 |

These are the natural next additions to `off_map.yaml` in a follow-up; each
would need a matching taxonomy leaf and a rule-conflict check.

## Design notes

- **Specific tags only.** Generic ancestors (`en:coffees`, `en:dairies`,
  `en:snacks`, `en:sweet-snacks`, `en:milks`, `en:yogurts`, `en:cheeses`,
  `en:cereal-grains`) are never mapped; `test_off_map_coverage` asserts this.
  Generic `en:coffees` must not imply ground coffee.
- **Ancestor tolerance.** An ancestor tag with no mapped leaf is tolerated and
  ignored; if no mapped leaf remains, the classifier falls back to name rules
  (consistent with empty-tags behavior). Only tags that are neither mapped nor
  known ancestors trigger `unmapped_off`.
- **Retailer gate is authoritative.** FOOD/NON_FOOD category sets gate which
  leaves are allowed; an OFF leaf outside the gate yields
  `retailer_off_conflict`.
- **Confidence.** OFF match → 0.9; rule match → 0.8 (unchanged).

## Checks run

| Check | Command | Result |
|---|---|---|
| Proving command | `pytest tests/test_product_category_batch_406.py -k off_` | 3 passed, 1 deselected |
| Lint | `uv run --frozen ruff check` | All checks passed |
| Format | `uv run --frozen ruff format --check` | 424 files already formatted |
| Types | `uv run --frozen ty check` | All checks passed |
| Full suite | `uv run --frozen pytest -q -o addopts=` | 3143 passed, 471 skipped, 0 failed |

The 471 skips are DB-backed tests that require `CJENA_CI_DSN` (skipped offline,
as documented in `ci.yml`); none is a failure. The proving command and the full
suite were run from this worktree on Python 3.13.

## Evidence

- `evidence/cat3-offmap-405/derive_off_ancestors.py` — ancestor derivation.
- `evidence/cat3-offmap-405/coverage_report.py` — coverage measurement; writes
  `coverage_summary.txt`.
- `tests/test_product_category_batch_406.py` — `test_off_rules_and_quarantine`
  (extended), `test_off_map_coverage`, `test_off_owner_eans_match_rules`.

## Not touched (per brief)

`data/taxonomy.yaml`, Croatian labels, `service/category_classifier.py`, rule
priorities, thresholds, DB schema, original EANs/prices/dates.
