# fix-1235-mlije — crawler alias so Drenje milk resolves (cjena-hr#1235)

Lane: fix-1235-mlije (delegated by lead). Date: 2026-12-10.
Issue: bureksirovic-web/cjena-hr#1235 — "[S1] Drenje Popis still misses Boso's priced plain milk after #1142".
Diagnosis: fix-1235-drenje-report.md (read first), hr#1235 comment 7589026270.

## Change (minimal, one dict entry)

`service/basket_lines.py` `_QUERY_NAMES` (the existing exact-name alternatives
table, same tuple convention as `toaletni papir` / `deterdzent`):

```python
"mlijeko": ("mlijeko", "mlije"),
```

This is exactly the crawler half of the #1142 patch (`upstream-bug/fix-1142-typed-milk.patch`,
never applied to cjena-crawler). It feeds:
- gate 1: anchors become `\mmlijeko\M|\mmlije\M` (`_query_line_candidates`);
- gate 3: `_passes_word_whitelist("MLIJE DUKAT 1 l TRAJ.2,8% PET", "mlijeko")` → True.
Gate 2 (v2.py fuzzy fallback) already handled `mlijeko`; no other file changed.

## Tests (mirroring existing conventions)

`tests/test_basket_lines.py` (the nearest basket-lines test file; offline
fake-DB fixture style):
1. Whitelist parametrize cases added: `("MLIJE DUKAT 1 l TRAJ.2,8% PET", True)`,
   `("MLIJEVENA KAVA 500 G", False)` (word-boundary guard).
2. `test_endpoint_1235_drenje_abbreviated_milk_resolves`: POST
   `/v2/basket-lines/?town=drenje-2` with `mlijeko×2, kruh×1,
   zzznepostojeciartikl` → milk line resolves to EAN 3850354006053
   ("MLIJE DUKAT 1 l TRAJ.2,8% PET", €0.90 × 2 = 1.80 €), `missing == [2]`
   only, ambiguous carries only the nonsense line.

Red/green verified: with the alias stashed, the new test + the new whitelist
case FAIL (`missing == [0, 2]`); with the alias, all pass.

## Suite results

- Baseline (pre-change, DB require flags): test_basket_lines.py +
  test_basket_lines_165_166.py + test_search_171_172.py → 76 passed.
- Milk/dairy/whitelist/basket surface with change (test_basket_lines,
  test_basket_lines_165_166, test_search_171_172, test_alias602,
  test_basket_dedup_113, test_compare618_basket, test_search_recall_226):
  99 passed, 5 failed — the 5 are all in test_search_recall_226 and are
  PRE-EXISTING seed/live-DB environment failures (also in baseline).
- Full suite with change: 2430 passed, 63 failed, 12 skipped, 48 errors.
  Normalized node-ID comparison against a clean-baseline run of the same
  failing files: **0 failures unique to the fix** (every with-fix failure is
  also a baseline failure). The failures are seed-DB / live-DB environment
  issues (cjena_api_test seed not imported on this rig; CI loads
  cjena_schema.sql + cjena_seed.sql). None are milk/dairy/whitelist/basket.
- ruff check: pass. ruff format --check: pass.

## Verdict

**PUSH + PR** (this commit): the alias is the minimal one-dict-entry addition;
it breaks no existing test (0 unique failures vs baseline; all
milk/dairy/whitelist tests green); red→green of the regression case is proven.
Full local suite is not 100% green only because of pre-existing seed-DB
environment failures that CI resolves by loading the seed. Branch
`lane/fix-1235-mlije` → PR against remote `gh`:
https://github.com/bureksirovic-web/cjena-crawler/pull/255 (NOT merged —
merge is the orchestrator's call).

## Constraints honored

- Work in lane worktree only (/home/tomi/worktrees/cjena-crawler/fix-1235-mlije);
  no writes to production paths, ports, or demo.
- No crawl/import run. No credentials. gitleaks before push (branch delta).
- Pushed to remote `gh` only; never `origin`.

## Blockers

None.