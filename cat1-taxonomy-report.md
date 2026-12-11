# CAT-1 lane report — taxonomy v1 + categories contract + loader/validator (issue #403)

Lane: `cat1-taxonomy`, worktree `/home/tomi/worktrees/necesrazbojnice-crawler/cat1-taxonomy`,
branch `lane/cat1-taxonomy` (base `gh/main` f8d96ac). Local Qwen lane — no cloud calls, no DB, no network in the loader.

## What I did

1. **Setup:** `uv sync --frozen` in the worktree (own `.venv`). PyYAML is an undeclared-but-pinned
   transitive dependency (arrives via `fastapi[standard]` → uvicorn `standard` extra; locked at 6.0.2
   in `uv.lock`). `pyproject.toml` is owned by the dep-bump lane, so a direct declaration is a
   deliberate follow-up, noted in `service/taxonomy.py`'s docstring.
2. **Taxonomy:** copied `/home/tomi/Research/jobs/2026-12-06-cjena-hr/categories-20261211/taxonomy.yaml`
   **verbatim** to `data/taxonomy.yaml` (`diff` clean; sha256 `480ea1b79631ef66a554c23283d9b767de6bc5838bca3a4bc949add4a65d3125`,
   recorded in `evidence/cat1-taxonomy/taxonomy-sha256.txt`). No leaf content re-derived or edited;
   the 7 A7 leaves keep their `TODO-CLAUDE` markers exactly as committed upstream.
   Measured shape: version 1, **22 parents, 135 leaves**, unique parent ids, unique leaf ids,
   every leaf parent exists, units ⊆ {kg,l,kom,pranje,list,m} (`list` not currently used by any leaf
   but allowed by the contract).
   **Note:** the repo `.gitignore` has a broad `data/` rule (line 16, with `!service/data/` exception);
   `data/taxonomy.yaml` was staged with `git add -f` (the lane-owners glob explicitly owns it;
   `.gitignore` is outside this lane's globs — flagged here, not edited).
3. **Contract doc:** `docs/contracts/categories.md` adapted from the job's `CONTRACT-NOTE.md`,
   formatted per the repo convention (`docs/contracts/pack-unit-price.md` header style). Keeps all
   required points: source of truth + stable leaf ids; Claude-written Croatian labels + TODO-CLAUDE
   note; one-leaf-per-product + `product_category` columns + quarantine <0.8 rule; hard
   food/non-food gate; default-unit deferral to `docs/contracts/pack-unit-price.md`; consumers list;
   "prices/EANs/dates never changed"; catch-all `ostalo` (Qwen fallback, self-parent by design).
4. **Loader:** `service/taxonomy.py` — pure module (no DB, no network, only reads the YAML file).
   `load_taxonomy(path)` validates on load: version==1, unique parent/leaf ids, parents exist,
   units in the allowed set, non-empty `inc` except `ostalo`, known flags, and **no YAML
   anchors/aliases** via a raw-text scan outside quotes/comments (`assert_no_yaml_anchors`; the
   quoted `'&go'` phrase passes). Exposes `Taxonomy.get_leaf/all_leaves/leaves_for_parent` plus
   module-level `get_leaf` / `all_leaves` / `leaves_for_parent` over a cached default instance.
   Style follows `service/chain_categories.py` / `service/pack_size.py` (docstring-first, pure,
   typed, `TaxonomyError(ValueError)`).
5. **Validator tests:** `tests/test_taxonomy.py` — 13 tests pinning: YAML parses; leaf ids unique;
   parent ids unique; every leaf parent exists; units in {kg,l,kom,pranje,list,m}; no anchors/aliases
   (independent raw-text scanner + loader scanner cross-check + `"'&go'"` quoted-phrase pin);
   leaf count == 135 and parent count == 22 (v1 shape pin); non-empty `inc` except `ostalo`
   (and `ostalo.inc == []` by design); the 7 A7 leaves exist; loader smoke tests (loads the
   committed file, lookups work, bad documents rejected: duplicate id / dangling parent / bad unit
   / empty inc).
6. **CHANGELOG.md:** Unreleased entry added per repo convention.

## Checks run (all in the worktree)

| Check | Command | Result |
|---|---|---|
| Validator tests | `uv run pytest tests/test_taxonomy.py -q` | **13 passed** (output: `evidence/cat1-taxonomy/pytest-taxonomy.txt`) |
| ruff (repo-wide) | `uv run ruff check .` | All checks passed |
| ruff format | `uv run ruff format --check service/taxonomy.py tests/test_taxonomy.py` | already formatted |
| ty | `uv run ty check service/taxonomy.py tests/test_taxonomy.py` | All checks passed |
| Full suite (lane-check) | `uv run --frozen pytest -q -o addopts=` | 2794 passed, 426 skipped, **1 failed** — `tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original` |

**Pre-existing failure, not mine:** the towns-117 test compares the repo snapshot against the live
register `/home/tomi/Research/jobs/2026-12-06-cjena-hr/data/towns.csv`, which gained a `status`
column. Verified pre-existing: fails identically on the clean base (`git stash -u` → same failure).
It is rig-local only (the absolute path does not exist on GitHub runners, so CI skips it) and is
already filed as **#413** (S3). Outside this lane's globs — not touched.

## PR / CI

- **PR:** https://github.com/bureksirovic-web/necesrazbojnice-crawler/pull/414 — base `main`.
  Head advances with each docs-only report commit; the code content is identical from a7ef76f on.
  Body (fixed by orchestrator, correct repo refs): starts `Fixes #403` (bare number resolves in the
  PR's own repo = bureksirovic-web/necesrazbojnice-crawler) + `Part of #305` (AI-0 epic) + `Refs #265`
  (RC2), with the commit list and the proving command `pytest tests/test_taxonomy.py`.
- **CI run:** 48836858614 on head 5118f47c — **GREEN** (build 3.13/ubuntu-24.04 success,
  gitleaks success, pip-audit success). The first run 48835672357 on head a7ef76f3 also finished
  **success**. Local replication of the CI jobs before push: ruff check + ruff format --check + ty
  all green on owned files and repo-wide on the committed tree; gitleaks 8.30.1 (CI pin,
  checksum-verified) with the CI's ref-pruning + ignore file exits 0 on this head; the DB-backed
  suite passes except the pre-existing #413 failure above (skips in CI — the test's absolute job
  checkout path is absent on GitHub runners).
- **lane-done:** the PR was opened by the orchestrator (PR #414 exists with the correct body);
  `lane-done` itself is gated by the rig-local `lane-check` (full suite incl. #413), which cannot
  pass on this rig until #413 is resolved — see Blockers.

### Note: orchestrator stash-pop left conflicts in this worktree (resolved, not lane damage)

After the lane commit, a `git stash pop` was attempted in this worktree (orchestrator action; not
part of this lane) and conflicted on 5 files outside this lane's globs
(`.github/workflows/gitleaksignore`, `CHANGELOG.md`, `service/routers/v2.py`,
`tests/test_search_relevance_rc2.py`, `tests/test_town_offers_264.py` — index status UU/AA).
The lane commit `a7ef76f` and the pushed PR were unaffected (working-tree/index state only).
Cleanup: all 5 files were verified present in HEAD and reset to HEAD
(`git restore --source=HEAD --staged --worktree`), leaving the worktree clean and matching the
committed tree. Both stash entries remain intact in the shared ref (`stash@{0}` WIP on rc7-t2-296,
`stash@{1}` WIP on sol-986) — a conflicted pop preserves the stash, so nothing was lost; the
orchestrator can re-pop whenever it needs those WIP changes.

## Blockers

- **lane-check gate (rig-only, pre-existing):** `lane-done`'s project check runs the full suite,
  which includes the #413 towns-117 failure (rig-local live-register drift; skips in CI; already
  filed, no open PR fixing it yet). Until #413 is resolved, `lane-done` cannot print DONE on this
  rig even with a green PR. This lane's own checks and the PR's CI are green.
- No other blockers.