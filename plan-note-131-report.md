# plan-note-131 report — issue bureksirovic-web/cjena-hr#131 (part 1)

**Verdict: DONE.** Lane `lane/plan-note-131`, worktree
`/home/tomi/worktrees/cjena-crawler/plan-note-131`.

## What was fixed

`POST /v2/basket/plan/` with a 1-item basket previously returned
`degraded=true` and the self-contradictory note "coverage too thin to trust
a two-store saving: only 1 of 1 basket items (100%) are carried by 2+
stores". A 1-item cart needs no split; coverage cannot be "thin for a
saving" because there is no saving claim.

**Fix** (service/routers/v2.py, basket_plan note/degraded region only):
when `result.basket_size == 1` AND `result.recommendation == "single"` (a
store carries the item), the note is replaced with the plain Croatian
sentence `"Jedan artikl — nema što dijeliti."` (constant
`ONE_ITEM_NO_SPLIT_NOTE`) and `degraded` is set to `False` via
`dataclasses.replace` (the optimizer result is a frozen dataclass;
`service/basket_opt.py` is unowned by this lane).

**Degraded semantics decision (documented per the brief):** a 1-item cart
that some store carries is *not* "degraded coverage" — it is "no split
possible", so `degraded=false`. Boundary cases kept honest:
- 1-item cart NO store carries → `recommendation="none"` → `degraded`
  stays `true` (genuine gap; the plain note would hide it).
- Empty town / 0 stores → unchanged (`degraded=true`, existing test
  `test_no_stores_in_town_is_none` untouched).
- Multi-item thin carts → unchanged thin-coverage caveat + `degraded=true`.

The 1-item `pair` block still carries its honest `untrustworthy_reason`
(full cleanup lives in unowned `service/basket_opt.py`); the frontend keys
off `recommendation`, which is `"single"`.

## Lead ruling applied (ownership grant)

The brief's test (a) (`degraded=false` for 1-item) conflicted with existing
unowned test `tests/test_api_basket_plan.py::test_one_item_basket_never_claims_two_stores`
(line 335, pinned `degraded is True`). Lead ruling 2026-12-07 granted
option 1a: `tests/test_api_basket_plan.py` added to this lane's
`lane-owners` file. **Exact change** (one assert + its stale comment, no
other assert weakened):

```diff
-    # One item: a pair can never beat the single store (saving ≤ 0), and
-    # coverage is thin by design → degraded, recommendation "single".
+    # One item: a pair can never beat the single store (saving ≤ 0), and
+    # there is nothing to split → not degraded (issue #131 part 1).
...
-    assert body["degraded"] is True  # thin coverage: no trustworthy pair claim
+    assert body["degraded"] is False  # 1-item cart: no split possible (#131 part 1)
```

## Acceptance criteria — each proven with a command

1. **Red→green.** `evidence/plan-note-131/prefix-run.log` (pre-fix run,
   saved BEFORE the fix; HEAD `df0cb8b` + new test file only):
   `2 failed, 3 passed` — test (a) fails pre-fix with the old English
   note/degraded=true. `evidence/plan-note-131/postfix-run.log`:
   `5 passed`. Reproduce: `uv run --frozen pytest tests/test_plan_note_131.py -v`.
2. **Multi-item thin regression.** `test_multi_item_thin_cart_keeps_thin_coverage_note`
   and `test_two_item_thin_cart_not_plain_note` pass both pre-fix and
   post-fix (in both logs); optimizer-level anchor
   `tests/test_basket_opt_vendored.py::... "coverage too thin"` also passes.
3. **Full suite green + lint/type clean.**
   `uv run --frozen pytest -q -o addopts=` → **711 passed, 5 skipped**
   (re-run after merging gh/main 00e609e);
   `uv run --frozen ruff check` → All checks passed;
   `uv run --frozen ty check service tests` → All checks passed.
4. **Diff confined to owned files.** `git diff gh/main..HEAD --stat` shows
   only: `service/routers/v2.py` (import + constant + note/degraded block),
   `tests/test_plan_note_131.py` (new), `tests/test_api_basket_plan.py`
   (granted one-line change), report + evidence. Search-ranking block,
   store-selection block (~L1877-1935, plan-cap-247), recommendation
   mapping, and parse functions (jaja-parse-222) untouched.

## Follow-ups filed (per rulebook P9)

- **#263** — part 2 of #131 (store-type filter, v3/GOAL F7): no existing
  open issue covered it (searched all states for store-type/kiosk/petrol/
  label/filter); filed so the PR's auto-close of #131 does not silently
  drop part 2.
- **#261** — S3: v2 API plan notes are English while client UI is Croatian;
  localise. Per lead ruling, filed not fixed; only the 1-item note is
  Croatian in this lane.

## Flags

- **PR body auto-close:** lane-done's PR body includes "Fixes
  bureksirovic-web/cjena-hr#131", which auto-closes #131 on merge —
  including open part 2. Mitigated by follow-up #263 tracking part 2.
- **gh/main movement:** base moved df0cb8b → 00e609e (3 commits, incl.
  #28/#29) during the lane; merged `gh/main` into the lane branch and
  re-ran the full suite green afterward. No conflict with this lane's
  hunks (different regions of v2.py).
- Service on :8123 not restarted; no live-DB writes (read-only path only).

## Rollback

`git revert` the lane's merge/commits on main, or redeploy the previous
release tag; the change is response-text only, no schema/state impact.