# relevance-803 report — search relevance: decorations above real eggs (S2)

Lane: `invest-803-relevance` (child of `lead`). Date: 2026-12-08. Issue:
bureksirovic-web/cjena-hr#803. Status: **fixed, PR open, not merged**.

## Root cause (confirmed, quoted)

`/v2/search/` town-scoped ranking is a stable post-sort in
`service/routers/v2.py::_apply_town_relevance_tiering`. Pre-fix key order:

```python
key=lambda p: (
    0 if _payload_priced_in_town(p) else 1,        # priced-in-town FIRST
    0 if not _payload_accessory_demoted(p, query) else 1,  # demotion within tier
    0 if not _payload_recency_stale(p, latest_date) else 1,
    (0, _payload_min_price(p)) if _payload_priced_in_town(p) else (1, 0.0),
)
```

Two defects combined:

1. **Key order**: the price tier won over name intent. A demoted name with a
   town price still outranked an unpriced non-demoted name (documented #128
   tradeoff, pinned by `test_demoted_priced_still_above_unpriced`).
2. **Marker list gap**: `_ACCESSORY_MARKER_WORDS = ("za", "vrc", "pokrov",
   "filter")` did not cover the Pazin/Umag decoration vocabulary.

Measured on the :3210 demo (2026-12-08, read-only): `q=jaja&town=pazin` top 3
= `DEKOR. NALJEPNICE EM OJI JAJA` (1,99 €), `JAJA SET U BOJI 6 KOM` (4,99 €),
`BOJA ZA JAJA` (0,25 €) — the ONLY priced "jaja" items in Pazin — while real
table eggs (`Jaja`, `JAJA 12/1`, `JAJA "M" 10/1`) ranked #5–13, all unpriced.
Because the decorations were the only priced rows, fixing the marker list
alone could not help: they demoted to the bottom of the priced tier, but the
real eggs were still unpriced tier-1. **Both** changes were needed.

`q=kruh` (#802 Umag, same class): `NOŽ ZA KRUH` / `KOŠARA ZA KRUH` /
`KUTIJA ZA KRUH` filled #10–20; none carried an existing marker word.

## Fix (this PR)

1. `_ACCESSORY_MARKER_WORDS` extended with the observed words: `dekor`,
   `boja`, `noz`, `kosara`, `korpa`, `kutija`, `set` (whole-word matching,
   diacritic-folded; the #218 query-aware guard exempts marker words present
   in the query itself). The same words already exclude basket staple
   matches (`service/basket_lines.py::_STAPLE_EXCLUSIONS["jaja"]` lists
   dekor/naljepnice/boja/set), so search now agrees with the basket path.
2. Key order inverted: **demotion first**, then priced-above-unpriced WITHIN
   each demotion group, then recency, then cheapest price. GOAL F3's proof
   case is "'jaja' → eggs, not egg dye"; #802 explicitly asks for the price
   tier "as a tie-breaker within the real-product tier, not across it".

Post-sort shape unchanged: stable sort, no DB round-trips, LIMIT membership
byte-identical (the #128 criterion-4 property and the PR #17 constraint
against a SQL-side tier key both hold). Town-absent searches untouched.

Blast radius measured against `cjena_api_test` (121,591 products) and the
live `cjena` DB (615,693 products) for all 10 GOAL F3 staples × towns
virovitica/zagreb/pazin/umag: top-6 lists unchanged for mlijeko/kruh/sol/
ulje/brasno/kava/pelene/toaletni papir/deterdzent except the intended
accessory sinks (e.g. `NOŽ ZA KRUH` leaving the top 6 at virovitica/zagreb/
umag); `jaja` in Pazin/Umag now leads with real eggs.

## Tests

- 5 new tests in `tests/test_search_relevance_128.py` (§5): marker demotion
  of the exact demo names, query-guard exemption for the new markers,
  Pazin jaja reproduction, kruh accessory sink, and a **live-DB Pazin
  acceptance test** (top-3 real eggs, no decoration names; skips with the
  other live tests when the live DB is unreachable — CI carries the
  synthetic proof).
- 3 existing tests updated where they pinned the OLD tradeoff (marked in
  their docstrings): `test_demoted_priced_still_above_unpriced` →
  `test_demoted_priced_sinks_below_unpriced_real_product`;
  `test_price_tiebreak_keeps_tier_and_demotion_order`;
  `test_tier_and_demotion_still_win_over_recency` (#833 file).
- The #128 live-DB test now passes the query to the tiering (mirroring the
  endpoint) and relaxes criterion 3 to non-demoted priced rows only.

## Checks (offline-runnable, on this rig)

- `uv run pytest tests/ -q` (full suite, seeded test DB, pre-rebase):
  **1622 passed, 11 skipped, 0 failed**. Post-rebase full suite (onto main
  @27040fe, which adds #149/#150/#151): **1629 passed, 11 skipped, 1 failed**
  — the failure is `tests/test_v2_public.py::test_freshness_from_fold_runs`
  (asyncpg exception under load; passes 1/1 when re-run alone, unrelated to
  the ranking path — transient). The 11 skips are DB-gated (no live cjena
  DB / no reg DB in this environment); none touch the changed code path
  beyond the gated acceptance tests, which ran here via the decrypted ro
  credential.
- Note (pre-existing, not caused by this PR): running
  `test_search_relevance_128.py + test_search_recency_833.py +
  test_basket_lines.py + test_v2_public.py` in ONE pytest process fails 6
  `test_v2_public.py` history/freshness tests — verified identical on plain
  `origin/main` (a test-isolation quirk in that combination on main; each
  file passes alone and the full suite in default order is green).
- `uv run ruff check service/ tests/` — all checks passed.
- `uv run ruff format --check` — formatted.
- `uv run ty check service/` — all checks passed.

## DoD items

- PR: open, **not merged** (lane rule). Rollback: revert the single commit
  on `lane/relevance-803`; the change is pure post-sort ordering, no schema
  or data movement.
- E2E probe against the deployed target: the demo (:3210) runs the deployed
  build; the live-DB acceptance test above exercises the real router code
  path against the live cjena DB. Deploy-time probe recommended after merge.
- F3 relevance test set: GOAL F3 pins Virovitica/Zagreb; the new live-DB
  test adds **Pazin** (the issue's request) and #802's Umag case is covered
  by the kruh unit test + the live invariant.

## #785 / #802 / #845 root-cause relation (folded in from the lead, 2026-12-08)

The #785 lane (investigation-only, `invest-785-report.md`, no PR) and the #845
lane (investigation-only, `invest-845-report.md`, no PR) confirmed the SAME
root cause on the SAME function `_apply_town_relevance_tiering` and their
repros overlap mine (`q=jaja&town=pazin` → priced DEKOR above unpriced real
eggs). No competing PR touches `service/routers/v2.py` (verified via
`gh pr list`), so this PR is the single coordinated fix for the tiering
function. Coverage per issue:

- **#803 (this PR): fully fixed** — markers + key order; live Pazin test.
- **#802 (Umag): same root cause, covered** — the marker list + key order fix
  the egg-dye / bread-knife cases. Residual not covered: "ŽICA S DETERDŽENTOM"
  (wire *with* detergent) is a name-intent substring case with no marker word;
  left out rather than guessed.
- **#785 (brahno): PARTIALLY shared.** The tier-promotion half (town tier
  promoting priced spurious matches over unpriced name matches) is fixed by
  this PR's key order — name intent now gates price. But #785's *unique*
  trigger is upstream of the tier function: the placeholder brand `"NO BRAND"`
  (2,078 rows) folds into the match expression (v2.py:1305 in the job tree),
  giving spurious trigram hits ≥0.15. That needs a separate coordinated change
  (exclude literal "NO BRAND" from the match, or raise the single-word
  threshold) — a product heuristic with typo-tolerance interactions
  (#166/#167/#251/#619), so it is NOT forced here. **Blocker to report:** the
  #785 candidate-set fix is out of scope for this PR and needs its own lane
  with the threshold/typo-tolerance tradeoff decided.
- **#845 (test/sample articles): PARTIALLY helped, not fully fixed.** My fix
  demotes accessory-markered names, which serves #803/#802/#785, but #845's
  phantom rows ("VVA TEST DETERDŽENT", "TEST ARTIKL") are unpriced rows whose
  names don't contain accessory markers. My fix ranks unpriced non-demoted
  rows below priced non-demoted rows (criterion: priced above unpriced within
  each demotion group), so phantoms rank lower but still appear. Fully clearing
  #845's phantom slots needs a name-based filter (unsafe per #845's own analysis:
  real products named "TEST TRAKE ONE TOUCH" exist) or a badge column (schema
  migration + serve change + UI, spans repos). **Blocker to report:** #845 needs
  a separate ranking lane or a badge feature; this PR does not close it.

Coordinated tier-priority decision (#785 vs #802 vs #845 conflict): #785 wants
name *above* price, #802 wants price *within* the real-product tier, #845 wants
unpriced *demoted*. This PR implements the first two: demotion (name intent)
first, then priced-above-unpriced WITHIN each demotion group, then recency,
then price. The third (#845's unpriced demotion) is partially served (unpriced
rows rank below priced within each group) but not fully — it needs a name-based
or badge-based approach outside this PR's scope.