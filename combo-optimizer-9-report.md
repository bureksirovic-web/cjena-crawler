# combo-optimizer-9 report — issue bureksirovic-web/cjena-crawler#9 (GOAL F8 part 1)

Lane `lane/combo-optimizer-9`, base `521b32e`. Verdict: **DONE** (part 1;
part 2 documented as follow-up below — not implemented, per brief).

## What the base already contained (audit finding)

Investigating first revealed that **most of part 1 was already merged** into
the base before this lane started:

- `service/basket_opt.py` — the f8-threshold lane (issue cjena-hr#147,
  merged 2026-12-07 06:46 as commit `2654f4f`, "…#130: … (#14)") added the
  familiarity threshold (`recommendation == "pair"` only when the saving is
  `>= max(€2.00, 5 % of the best single total)`) **and** a full three-store
  evaluation: `ThreeStoreOption`, `three_store`, `three_store_reason`,
  `min_saving_required_eur`, the O(S³) scan capped at
  `TRIPLE_SCAN_MAX_STORES = 80`, `max_triple_stores` kwarg. A triple is
  recommended only when it beats the best pair by the same threshold
  (`improvement_vs_pair >= min_saving_required_eur`); completion claims are
  exempt, mirroring the pair's pre-#147 trust semantics.
- `service/routers/v2.py` `basket_plan` — the handler already maps the
  optimizer output: additive `three_store` (with `_store_ref` sub-objects),
  `three_store_reason`, `min_saving_required_eur`; docstring documents the
  rule. The #180 80-store cap and the #130 radius widening are upstream of
  the optimizer call (`stores_considered` in the response) — the triple
  logic composes with both (the candidate set is already capped/widened
  before `optimize_basket` runs; verified in the live captures below:
  zagreb `stores_considered: 80`).
- Tests — `tests/test_basket_threshold.py` (16 optimizer-level tests incl.
  a triple beating the pair margin → recommended, below-margin triple →
  stays "pair", completion, scan cap) and `tests/test_basket_opt_vendored.py`
  extensions.

**The one genuine gap** against the issue text: the issue (and this brief's
criteria) name the recommended triple value **`"multi"`**; the merged code
emits the optimizer's internal name **`"three_store"`** verbatim. The issue
draft suite (`jobs/2026-12-06-cjena-hr/drafts/test_basket_opt_extension.py`)
also used `"multi"`, but the merged implementation chose `"three_store"`.
No frontend consumer of either value existed at merge time (verified:
`web/lib/` has no `three_store`/`multi` references).

## What this lane changed

1. `service/routers/v2.py` — **only** the `basket_plan` handler's
   recommendation mapping (the block allowed by the brief):
   `"multi" if result.recommendation == "three_store" else
   result.recommendation`, plus the docstring sentence explaining the
   naming seam. The optimizer's canonical value stays `"three_store"`
   (vendored contract, locked by `test_basket_threshold.py` /
   `test_basket_opt_vendored.py`, which this lane may extend but not
   rewrite). The `rule` string in the response body is unchanged, so demo
   response bytes stay byte-stable.
2. `tests/test_basket_opt_multi.py` — **new** test file (matches the owned
   glob `tests/test_basket_opt*.py`; a new file because
   `test_api_basket_plan.py` is not in this lane's owned globs). Three
   tests:
   - `test_api_triple_beating_pair_margin_recommends_multi` — API level:
     a triple that beats every pair by the threshold comes back with
     `recommendation == "multi"` and the additive `three_store` object
     (totals, improvement, split verified). Falsifiable: fails with
     `'three_store' == 'multi'` before the mapping, passes after; against
     the pre-#147 module the endpoint had no triple at all.
   - `test_api_triple_below_pair_margin_stays_pair` — API level: a triple
     improving the pair by €1.00 (< €2.00) keeps `recommendation == "pair"`
     while the triple is still computed and reported (total 19.00,
     improvement 1.00).
   - `test_issue9_draft_fixture_triple_reported_but_below_threshold` —
     optimizer level: the issue #9 draft fixture (S1..S5) re-judged under
     the merged threshold. The draft expected `"multi"` for a €1.00 triple
     improvement; it predated #147. With the threshold, the triple is
     reported (total 4.00, improvement 0.00) but the recommendation stays
     `"single"`. Falsified against the pre-#147 module (`4b11f7d`):
     `AttributeError: 'BasketOptimization' object has no attribute
     'three_store'` — quoted in
     `evidence/combo-optimizer-9/falsification-old-base.txt`.

No other block of `v2.py` was touched (search ranking ~L762-839, parse
functions, store/price list endpoints: untouched — `git diff` shows only
the `basket_plan` handler lines). `service/basket_opt.py`: **unchanged**
(the merged logic already satisfies the scope; the vendored header's
"do not edit here" rule stands).

## Acceptance criteria — each with the proving command

### 1. A synthetic basket where a triple beats every pair → "multi"

```console
$ .venv/bin/python -m pytest tests/test_basket_opt_multi.py::test_api_triple_beating_pair_margin_recommends_multi -q
1 passed
```

Fixture: A 10/10/10, B 5/10/10, C 10/5/10, D 10/10/1.00 for X/Y/Z.
Best single 21.00 (D); best pair 16.00 (saves 5.00 ≥ €2.00 → "pair"
eligible); best triple (B,C,D) 11.00, improvement over the pair 5.00 ≥
threshold → recommended. Response: `recommendation == "multi"`,
`three_store.total == 11.00`, `improvement_vs_pair == 5.00`,
split `{X: store 2, Y: store 3, Z: store 4}`.

### 2. A triple NOT beating the pair margin stays "pair"

```console
$ .venv/bin/python -m pytest tests/test_basket_opt_multi.py::test_api_triple_below_pair_margin_stays_pair -q
1 passed
```

Same layout, D's Z price 9.00: best single 25.00 (B/C tie → B by scan
order); best pair (B,C) 20.00 saves 5.00 → "pair"; triple (B,C,D) 19.00
improves the pair by only 1.00 < €2.00 → stays "pair", triple reported
with `improvement_vs_pair == 1.00`. (Optimizer-level equivalents already
existed in `tests/test_basket_threshold.py`:
`test_three_store_below_threshold_improvement_keeps_the_pair`,
`test_three_store_zero_improvement_is_not_recommended`.)

### 3. Demo locked baskets unchanged — byte-stable against the live endpoint

Live `:8123` (systemd-managed, NOT restarted) captured **before** and
**after** the change; the same payloads replayed against a probe app
running this worktree's code on :8199 against the same read-only DB.

```console
$ cmp evidence/combo-optimizer-9/before-virovitica.json \
      evidence/combo-optimizer-9/after-virovitica-live.json && echo STABLE
virovitica: BYTE-STABLE (before == after, live endpoint)
$ cmp evidence/combo-optimizer-9/before-zagreb.json \
      evidence/combo-optimizer-9/after-zagreb-live.json && echo STABLE
zagreb: BYTE-STABLE (before == after, live endpoint)
$ cmp evidence/combo-optimizer-9/after-virovitica-probe.json \
      evidence/combo-optimizer-9/after-virovitica-live.json && echo SAME
virovitica: IDENTICAL   # worktree code output == deployed output
$ cmp evidence/combo-optimizer-9/after-zagreb-probe.json \
      evidence/combo-optimizer-9/after-zagreb-live.json && echo SAME
zagreb: IDENTICAL
```

Outcomes preserved (both `"single"`, savings below threshold, so neither
the pair nor the triple rule fires):

- **Virovitica**: single Kaufland (Sajmiste 2) **8.30 €**, pair saving
  **€0.36** < €2.00 → hidden; triple improvement €0.09 < €2.00 → hidden.
  Matches the locked demo number exactly.
- **Zagreb**: single **8.40 €** (Spar, Jurja Zerjavica 2), pair saving
  **€0.31** < €2.00 → hidden; triple improvement €0.05 → hidden.
  NOTE: the live Zagreb figure has drifted from the DEMO.md snapshot
  (Konzum Aleja Javora 2A, 8.20 €, saving €0.27) — live price data moved
  between the demo freeze and now (`stores_considered: 80`, the #180 cap
  in effect). The *decision* is unchanged ("single", sub-threshold saving);
  the drift is data, not code — the before/after byte comparison above
  proves this lane changed nothing, and the probe-vs-live comparison proves
  the worktree code produces identical bytes.

Payloads (both towns, 5 EANs qty 1): `3850108020656`, `3858881320017`,
`3858882213011`, `3859888155114`, `9001414040522` — the demo basket from
DEMO.md. Curl template in `evidence/combo-optimizer-9/README.txt`.

### 4. Existing tests pass; full suite green; ruff + ty clean

```console
$ .venv/bin/python -m pytest tests/ -q
625 passed, 1 skipped, 17 warnings in 35.53s        # baseline was 622 + 3 new
$ .venv/bin/ruff check          -> All checks passed!
$ .venv/bin/ruff format --check -> 116 files already formatted
$ .venv/bin/ty check            -> All checks passed!
```

Quoted in `evidence/combo-optimizer-9/final-checks.txt`. No #193 race
encountered (no pytest ALTER failures this run).

### 5. Part 2 (familiarity rules UI) — follow-up documentation

See "Part 2 follow-up" below. Not implemented, per brief.

## Naming seam decision (for the orchestrator)

The brief's criterion 3 says the response shape "gains a `multi`
recommendation value additively". The merged base emits `"three_store"`.
Resolution: the **API response** now emits `"multi"` for the recommended
triple (additive value; the `three_store` object stays as the additive
field carrying the plan), while the **optimizer** keeps its canonical
`"three_store"` (vendored contract; its tests are locked). Mapping lives
only in the `basket_plan` handler. Consequences:

- Any client written against `"three_store"` as the recommendation value
  (none existed at merge time; `web/lib/` checked) must accept `"multi"`.
- If the orchestrator prefers `"three_store"` in the response, revert is
  one hunk in `v2.py` + the one assertion in the new test file.

## Evidence index (`evidence/combo-optimizer-9/`)

- `before-virovitica.json`, `before-zagreb.json` — live :8123 captures,
  pre-change.
- `after-virovitica-live.json`, `after-zagreb-live.json` — live :8123
  captures, post-change (byte-identical to before).
- `after-virovitica-probe.json`, `after-zagreb-probe.json` — worktree code
  on :8199, same read-only DB (byte-identical to live).
- `pytest-new-tests-red.txt` — new API tests failing before the mapping
  (`'three_store' == 'multi'`), passing after.
- `falsification-old-base.txt` — the draft-fixture test's assertions fail
  against the pre-#147 module (`4b11f7d`, no `three_store` attribute).
- `final-checks.txt` — suite + ruff + format + ty outputs.
- `probe-app.log`, `README.txt` — probe run log and exact curl commands.

## Part 2 follow-up — familiarity rules UI (NOT implemented, per brief)

The stranger-store familiarity rule (a stranger store is suggested only
when it saves ≥ €2 AND ≥ 5 %, both user-settable; "my stores" marking) is
a UI lane. What the API would need:

1. **Per-user store list ("my stores")**: a `user_stores` association
   (user_id, store_id) with register/list/mark endpoints. The optimizer
   draft suite already anticipates this shape: `optimize_basket(...,
   familiar_store_ids=[...])` + a `FamiliarityReport` (`preferred`
   ∈ {any, familiar-only, ...}) — the job-repo draft
   (`jobs/2026-12-06-cjena-hr/drafts/test_basket_opt_extension.py`,
   `test_familiar_*` tests) is the spec to re-vendor when the UI lane
   lands. Current module has no familiarity kwargs.
2. **Threshold config per user**: `min_pair_saving_eur` /
   `min_pair_saving_fraction` are already optional kwargs with the owner
   defaults (€2.00 / 5 %); they need persistence (user preferences table
   or JWT-embedded preferences) and pass-through in `basket_plan`. The
   AND-semantics ("≥ €2 AND ≥ 5 %") differ from the merged OR-ish max()
   rule — the UI lane must decide whether the user-facing rule replaces
   `max(eur, fraction*total)` or is layered on top (the draft's
   `min_stranger_saving_eur` + fraction suggests a stranger-specific gate).
3. **Auth dependency**: `basket_plan` is public today; "my stores" needs
   optional auth (anonymous → no familiarity, current behavior).
4. **Frontend**: "my stores" marking UI in the store list/plan render;
   the plan response would gain a `familiarity` block (preferred vs
   stranger savings) — additive, same pattern as `three_store`.

Estimated seams: 1 new table + 2 endpoints (mark/list), 1 preferences
field, `basket_plan` accepts optional auth + passes familiar ids and
thresholds, optimizer re-vendor of the draft's familiarity half.

## Blockers

None. (One observation, not a blocker: the issue text's `"multi"` value
vs the merged `"three_store"` — resolved as documented in "Naming seam
decision" above; flagged to the orchestrator before committing.)

## Rollback

`git revert` of this lane's commit (or re-deploy the previous tag): the
change is one mapping hunk in `service/routers/v2.py` plus a new test
file; reverting restores `recommendation: "three_store"` for triples and
breaks nothing else (no client consumed either value yet).