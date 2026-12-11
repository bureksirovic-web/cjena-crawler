# Contract: product categories (taxonomy v1)

**Owner:** team D (taxonomy). Committed 2026-12-11 from the categories job (issue #403, epic #305 AI-0).
**Applies to:** every ticket that assigns a product to a category, groups products, or renders category display names. A ticket that touches classification links this file.

- **Source of truth:** `data/taxonomy.yaml` (v1, 135 leaves, 22 parents). Leaf ids are stable; renaming one needs a migration of `product_category`.
- **Croatian labels:** every `name` is written or reviewed by Claude. Qwen never writes Croatian labels. The 7 leaves added by PLAN.md amendment A7 (`ostalo.duhan` / `ostalo.tisak` / `ostalo.bonovi` / `ostalo.igracke`, the `ostalo` catch-all, `osn.sladila`, `osn.vitamini`) carry `TODO-CLAUDE` markers pending Claude label review — the markers stay in the file verbatim until that review lands.
- **Catch-all:** leaf `ostalo` (non_food, empty `inc`) is the fallback for an unmatched ungated or non-food item; it is not returned through a food or pet-food gate. Its parent is itself by design.
- **One leaf per product:**
  - `product_category(product_id, leaf_id, provenance ∈ {off, rule, qwen, manual}, confidence 0–1, reviewed bool, batch_id)`.
  - Items below 0.8, or with a rule/OFF conflict, go to `quarantine` and are never published.
- **Hard gate:** the retailer coarse category decides human food, general non-food, or pet food; a leaf on another side is rejected. Food coarse categories: HRANA, PIĆE, PAKIRANA HRANA I PIĆE, SVJEŽI ODJELI (and the singular SVJEŽI ODJEL), HLADENO I SMRZNUTO. Non-food coarse categories: KOZMETIKA, SREDSTVA ZA ČIŠĆENJE, PROIZVODI ZA KUĆANSTVO, TOALETNE POTREPŠTINE, NEPREHRANA, KUĆNE POTREPŠTINE, AMBALAŽA. Pet-food categories: HRANA ZA LJUBIMCE, HRANA ZA KUĆNE LJUBIMCE, KUĆNI LJUBIMCI; taxonomy pet leaves carry both `non_food` and `pet_food`, but only the pet-food gate accepts them. The retailer may send a single coarse category or its raw ";"-delimited compound string (e.g. "HRANA;Hrana;PAKIRANA HRANA I PIĆE"); every ";"-separated token is folded and tested. A category list on multiple sides (or on neither) leaves the gate open. `classify_name(name, retailer_categories=...)` in `service/taxonomy.py` implements this gate; matching is phrase-aware (word boundaries on both sides, curated Croatian inflection endings tolerated, lemmatised stem matching for single-word phrases so "voda" also reaches "vode"/"vodi", `exc` phrases are vetoes).
- **Default unit per leaf** (kg/l/kom/pranje/list/m) is the comparison unit for €/unit, grouping and basket like-for-like. It defers to team F's pack-unit contract (`docs/contracts/pack-unit-price.md`).
- **Consumers:**
  - API search intent (behind `SEARCH_CATEGORY_INTENT`);
  - grouping (leaf + brand + variant → pack sizes);
  - display names (RC7);
  - RC3 unit cross-check;
  - basket like-for-like (RC4).
- **Prices, EANs and dates are never changed by classification.**

Loader and validator: `service/taxonomy.py` (loads `data/taxonomy.yaml`, validates on load, exposes `get_leaf` / `all_leaves` / `leaves_for_parent`, plus the phrase-aware matcher `fold_name` / `matches_leaf` / `classify_name`); the shape is pinned by `tests/test_taxonomy.py` (prove: `uv run pytest tests/test_taxonomy.py -q`).
