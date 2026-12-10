# RC2 part 1 — staple intent table + ranking tiers

Epic: `bureksirovic-web/cjena-crawler#265` (owner ruling 2026-12-10 ~20:38:
"focus on root causes"). Branch `lane/rc2-search-tier`, base 7bccffc, merged
`gh/main` (3f5911f = RC1 town-scope #269 + RC7 display-name core #271) before
push. One coherent PR, not per-symptom PRs.

## Metric and honesty note

Epic metric: common-name search top-3 relevant hit **88.2 % (1111/1260) →
≥ 97 %**. That metric is confirmed ONLY by the nightly sweep after the
operator deploys. It is **not** claimed to pass here. Local proxy measurement
(90 sweep towns × 14 common-name queries = 1260 rows) is a LOCAL PROXY, not
the epic metric.

- Local proxy BASELINE (HEAD 7bccffc, pre-change): **91.1 %** (1148/1260).
- Local proxy AFTER (boundary fix + tiers, pre-merge): **97.7 %** (1231/1260),
  misses: miss_empty 11, miss_irrelevant 7, unjudged 11.
- Local proxy AFTER (merged code, RC1+RC7): **99.0 %** (1248/1260), misses:
  miss_empty 1, miss_irrelevant 2, unjudged 9
  (`evidence/rc2-search-tier/proxy-after-merged.{csv,log}`).

The realistic local ceiling is ~95–99 %; ≥ 97 % is a nightly-sweep-only claim.
Reported honestly; never claimed as the epic metric passing.

## What changed

### 1. Versioned intent table — `service/staple_intent.json` (NEW)

14 staples keyed by folded query term (mlijeko, kruh, jaja, kava, ulje, secer,
brasno, paprika mljevena, pelene, deterdzent, toaletni papir, riza, banane,
voda). Each entry carries:

- `head` / `forms` / `word_stems` — head-noun patterns. Stem overrides widen
  matching to label abbreviations ("TOAL" for toaletni) and brand names
  (PAMPERS/Huggies/diaper for pelene; ariel/faks/bonux/persil for deterdžent).
- `deny_name` / `deny_category` — derived-product DENYLISTS mirroring the
  nightly sweep's `SEARCH_ORACLE` `exc` lists, with the sacred word-START
  prefix semantics ("cokolad"≠"cok.", "vlazn"≠"vlazani"). Verified: 0
  irrelevant sweep names left undenied; 0 canonical-vs-unjudged ordering
  violations.

### 2. Loader + pure helpers — `service/listing_queries.py`

- `StapleIntent` dataclass, `_load_staple_intents()`, `staple_intent(query)`.
- `intent_word_patterns(intent)` — one `\b`-anchored regex per query word,
  anchored on BOTH ends (`\b … \b`) mirroring the `\mX\M` whole-word matching
  of `search_relevance.word_patterns`, so a stem never prefix-matches a longer
  word ("secer" must not match "ŠEĆERNA", "banana" must not match "BANANELLA").
- `intent_head_pattern(intent)` — the head as a COMPLETE inflected word (stem
  override or forms alternation), never a bare stem prefix.
- `intent_denied`, `intent_head`, `intent_tier` — pure Python mirrors of the
  SQL tier key for unit testing.

### 3. Ranking tiers — `service/routers/v2.py`

Inside the lexical `ranked` branch of `_search_match_sql`:

- Intent patterns REPLACE `word_patterns(q)` (stem overrides win).
- Intent head applies ONLY when there is no #227/#254 composite entry
  (`staple_name_patterns(q) is None`), so staples with a composite entry
  (mlijeko/kava/ulje/jaja/toaletni papir) keep their untouched term+qualifier
  head. Head-at-START of the name (optionally after a pack-size token, or
  ending the label before pack details) is the strongest staple signal.
- Derived/denied products DROP TO THE LAST TIER, never filtered. The denial is
  PRODUCT-level (`bool_or` over the chain listings) so `MAX(tier)` can never
  rescue a derived product from a cleaner sibling chain row (riža: "COKOLADA
  MIKADO RIZA" must not outrank plain rice via its "ČOKOL RIKI RIŽA" row).
  Same `bool_or` demotion as the fuzzy branch and the tomato precedent.
- The fuzzy branch appends `bool_or(name ~ deny)` to `group_order` when the
  intent has a `deny_name`.

This generalises the tomato/mlijeko `bool_or`-prepend precedent into a
data-driven tier key: exact head-noun at START > head-noun + allowed category >
contains word; derived/denied to last tier.

### 4. Regression fixtures — `tests/test_search_rc2_staples.py` (NEW, 41 tests)

Every 2026-12-10 sweep miss row becomes a fixture:

- **149** `MISS_FIXTURES` (all sweep miss rows) — pure-function tier/deny
  assertions.
- **13** scratch-DB route-ordering tests (`_ROUTE_*`) per query: first priced
  is the staple, all junk strictly below the last staple, junk still returned
  (denial is demotion, never a filter).
- **8** live-DB acceptance pairs (`LIVE_PAIRS`) mirroring
  `tests/test_search_relevance_128.py`: first PRICED result is a non-denied
  staple and the priced top-3 contains ≥ 1 non-denied product. Skipped when
  the live DB is unreachable; adapted to RC1's `_TownOfferScope` call shape
  (scope + store_ids + `_outside_town_scope` sort).
- Pure tests: intent coverage, 83 miss_irrelevant names denied, canonical ≥
  unjudged tiers, 33 miss_empty (inventory, not ranking), oracle prefix
  semantics, head pack-size prefix, stem widening.

### 5. Web-side #1302 re-rank

NOT retired (per instruction). This is the server-side ranking tier only.

## Verification (LOCAL ONLY)

- `uv sync --frozen` — clean.
- `uv run pytest tests/ -k search -q` — **9 failed, 232 passed**. The 9
  failures are ALL pre-existing / shared-DB-state variance, identical to or a
  subset of the failures on pristine `gh/main` (3f5911f) measured in a clean
  worktree (which showed 10 failures including two trgm/min_chars tests that
  flake on BOTH branches). Pre-existing, documented, not fixed. No NEW
  failures introduced by this change.
- Golden set `sol-fix-20261209/golden.py` against the local server: **20/20**
  before AND after (baseline and post-fix evidence saved). Requirement ≥ 18/20
  with no per-query regressions — met, no regressions.
- Live-DB acceptance layer: 8/8 pass (skipped automatically when the live DB
  is unreachable).
- `ruff check` + `ruff format --check` — clean on all owned files.
- `ty check` — clean.
- `gitleaks git . --log-opts=gh/main..HEAD --no-banner --redact` — no leaks.

## What is NOT done

- Deploy is operator-gated. The epic metric (≥ 97 %) is confirmed ONLY by the
  nightly sweep after the operator deploys this to production.
- Web-side #1302 re-rank retirement is a later change, not part of this PR.
- Do NOT merge/deploy from this lane; the lead/operator owns deploy.

## Files owned / committed (only these)

- `service/listing_queries.py`
- `service/staple_intent.json` (NEW)
- `service/routers/v2.py`
- `tests/test_search_rc2_staples.py` (NEW)
- `rc2-search-tier-report.md` (this file)
- `evidence/rc2-search-tier/*`