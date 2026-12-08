# Registry fix lane report — cjena-hr#663

Lane: `registry-663`, worktree `/home/tomi/worktrees/cjena-crawler/registry-663`,
branch `lane/registry-663`. Date of work: 2026-12-08.

## Verdict

DONE. `Europa92Crawler` is registered in `crawler/crawl.py` CRAWLERS and
`crawler/cli/daily.py` EXPECTED (plus a display name in
`service/chain_names.py`, per the issue's note and the Lesnina #104
precedent). `tests/test_registry.py` passes in full: **7 passed**
(targeted run; output in `evidence/registry-663/test-registry-output.txt`).

## What was wrong

`tests/test_registry.py::test_no_adapter_file_is_unregistered` (added by
registry PR #98, cjena-hr#632) failed CI on the merge commit of adapter PR
bureksirovic-web/cjena-crawler#111 (Fixes cjena-hr#539) with
`adapter files missing from CRAWLERS: ['europa92']` (run 47961908059,
build job log quoted in the issue thread). The adapter lane could not fix
it: crawl.py and daily.py are outside its owned glob (same division as
#632).

## What this lane did

1. **Rebase**: `git fetch gh main && git rebase gh/main` — clean, no
   conflicts; `tests/test_registry.py` present after the rebase (base was
   stale at local main 5611a96).
2. **Adapter file merge**: the `europa92.py` adapter file exists only on
   the unmerged adapter branch `lane/adapter-europa92-539` (PR #111,
   OPEN, mergeable, CI red on the registry guard only). Registering a
   chain whose adapter file is absent would break the reverse guard
   `test_no_crawler_entry_without_adapter_file`, so the adapter branch was
   merged into this lane (`a60ded1`), following the existing
   "Merged during this registry change" pattern in crawl.py (PRs #93,
   #94, #97). When PR #111 merges later, git sees those commits already
   in main; no duplication.
3. **Registration** (`734a3b2`):
   - `crawler/crawl.py`: `from crawler.store.europa92 import
     Europa92Crawler` + `Europa92Crawler.CHAIN: Europa92Crawler` in
     CRAWLERS (exact pattern of the surrounding entries).
   - `crawler/cli/daily.py`: `"europa92": (2, 23_262, 32_433)` in
     EXPECTED — lower bound from the adapter lane's 2-store scratch-import
     evidence run (`evidence/adapter-europa92-539/scratch-import-output.txt`:
     n_stores 2, n_products 23262, n_prices 32433), with the #23/#643
     hand-update-after-first-full-run comment, same as lesnina_xxxl.
   - `service/chain_names.py`: `"europa92": "Europa 92"` — required by
     `test_every_crawler_chain_has_display_name` (issue: "a display name
     in service/chain_names.py is likely also needed"; Lesnina #104
     precedent). The `fashion` category was already present in
     `service/chain_categories.py` (untouched).
4. **Commit hook refusal + sanctioned escape**: the pre-commit hook
   refused `service/chain_names.py` (outside the owned globs); per the
   lane rules the glob `service/chain_names.py` was appended to
   `.git/worktrees/registry-663/lane-owners` (append-only; never
   bypassed), then the commit succeeded. The merge of the adapter branch
   likewise brought in adapter-lane files (crawler/store/europa92.py,
   tests, fixtures, adapter evidence/report); those globs were appended
   to lane-owners for the same reason so the lane-done ownership
   re-check passes without bypassing it.

## Acceptance criteria

1. `tests/test_registry.py::test_no_adapter_file_is_unregistered` passes —
   proved: `uv run pytest tests/test_registry.py -x` → `7 passed in
   0.56s` (whole file green, not only the named test). Evidence:
   `evidence/registry-663/test-registry-output.txt`.
2. europa92 in CRAWLERS and daily EXPECTED following the existing
   patterns — proved: diff of `734a3b2` (3 files, 13 insertions).
3. No live-DB imports, public data only — the change touches registry
   declarations only; the adapter's scratch-import evidence used the
   provisioned scratch DB (adapter lane's proof, re-verified by its test
   file inside this branch).

## Rollback

`git revert 734a3b2` (registration commit) on main; the adapter-branch
merge can stay (it is PR #111's content) or be reverted with
`git revert -m 1 a60ded1` if the adapter PR is re-landed independently.

## DoD notes

- CHANGELOG: this repo tracks changes via PR bodies/issues; no CHANGELOG
  file exists in the repo root (checked); nothing to update.
- Unfixed findings: none new. PR #111 remains open for the adapter lane
  to merge after this PR lands (its CI red was solely this guard).