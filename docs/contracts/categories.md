# Contract: product categories (taxonomy v1)

**Owner:** team D (taxonomy). Committed 2026-12-11 from the categories job (issue #403, epic #305 AI-0).
**Applies to:** every ticket that assigns a product to a category, groups products, or renders category display names. A ticket that touches classification links this file.

- **Source of truth:** `data/taxonomy.yaml` (v1, 135 leaves, 22 parents). Leaf ids are stable; renaming one needs a migration of `product_category`.
- **Croatian labels:** every `name` is written or reviewed by Claude. Qwen never writes Croatian labels. The 7 leaves added by PLAN.md amendment A7 (`ostalo.duhan` / `ostalo.tisak` / `ostalo.bonovi` / `ostalo.igracke`, the `ostalo` catch-all, `osn.sladila`, `osn.vitamini`) carry `TODO-CLAUDE` markers pending Claude label review — the markers stay in the file verbatim until that review lands.
- **Catch-all:** leaf `ostalo` (non_food, empty `inc`) is the Qwen/manual fallback — a residue item is assigned `ostalo` instead of being forced into a wrong leaf. `classify_name` returns it GATE-EXEMPT when no other leaf matches (owner ruling, crawler#403: ostalo is the designated residue bucket, not a wrong leaf; the "never shown for food intents" note governs the display layer, not classification). Its parent is itself by design.
- **Pet litter:** litter is a pet SUPPLY, not pet food. `posip za macke` (cat litter), `posip za pse` (dog litter) and English `cat litter` are `inc` phrases of `ljub.ostalo` (other pet supplies, non_food, unit kom) — NOT of `ljub.macke`/`ljub.psi` (food leaves) — and the longest-match rule keeps them off the bare `posip` inc of `zac.pecenje` (baking supplies). Ruling: Luna FIX verdict on PR #414 head 47fc789, issue #403; no new leaf was added (leaf count stays 135) and no new Croatian label was written.
- **One leaf per product:**
  - `product_category(product_id, leaf_id, provenance ∈ {off, rule, qwen, manual}, confidence 0–1, reviewed bool, batch_id)`.
  - Items below 0.8, or with a rule/OFF conflict, go to `quarantine` and are never published.
- **Hard gate:** the retailer coarse category decides food vs non-food; a leaf on the other side of the gate is rejected. Food coarse categories: HRANA, PIĆE, PAKIRANA HRANA I PIĆE, SVJEŽI ODJELI (and the singular SVJEŽI ODJEL), HLADENO I SMRZNUTO. Non-food coarse categories: KOZMETIKA, SREDSTVA ZA ČIŠĆENJE, PROIZVODI ZA KUĆANSTVO, TOALETNE POTREPŠTINE, NEPREHRANA, KUĆNE POTREPŠTINE, AMBALAŽA. The retailer may send a single coarse category or its raw ";"-delimited compound string (e.g. "HRANA;Hrana;PAKIRANA HRANA I PIĆE"); every ";"-separated token is folded and tested. A category list on both sides (or on neither) leaves the gate open. `classify_name(name, retailer_categories=...)` in `service/taxonomy.py` implements this gate; matching is phrase-aware (word boundaries on both sides, curated Croatian inflection endings tolerated, lemmatised stem matching for single-word phrases so "voda" also reaches "vode"/"vodi", `exc` phrases are vetoes).
- **Default unit per leaf** (kg/l/kom/pranje/list/m) is the comparison unit for €/unit, grouping and basket like-for-like. It defers to team F's pack-unit contract (`docs/contracts/pack-unit-price.md`).
- **Compound rule (`inc_and`):** a leaf may carry `inc_and`, a list of phrase groups; the leaf matches when at least one phrase from EVERY group matches (as an alternative to a plain `inc` match), so `alk.pivo_bez` requires a beer signal (`pivo`) AND a zero-alcohol marker (`"0,0%"`/`"0.0%"`) — bare markers with no beer signal (e.g. Somersby cider) and non-beer zero-percent products (e.g. "bezalkoholno vino") stay out of zero-alcohol beer.
- **Consumers:**
  - API search intent (behind `SEARCH_CATEGORY_INTENT`);
  - grouping (leaf + brand + variant → pack sizes);
  - display names (RC7);
  - RC3 unit cross-check;
  - basket like-for-like (RC4).
- **Prices, EANs and dates are never changed by classification.**

Loader and validator: `service/taxonomy.py` (loads `data/taxonomy.yaml`, validates on load, exposes `get_leaf` / `all_leaves` / `leaves_for_parent`, plus the phrase-aware matcher `fold_name` / `matches_leaf` / `classify_name`); the shape is pinned by `tests/test_taxonomy.py` (prove: `uv run pytest tests/test_taxonomy.py -q`).