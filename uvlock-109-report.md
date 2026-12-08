# uvlock-109 report — regenerate stale uv.lock (cjena-crawler#109)

## What

`uv.lock` was out of sync with `pyproject.toml`: PR #42 added `pip-audit>=2.10.1`
to the `dev` dependency group but never regenerated the lockfile, so
`uv lock --check` failed on a clean `main` checkout. Every crawler lane that runs
`uv sync` re-resolved the lockfile and got blocked by lane-done's dirty-tree gate.

Fix: `uv lock` (regenerate the lockfile). No source changes.

## Why

- `uv lock --check` on clean `main` failed: *"The lockfile at `uv.lock` needs to be
  updated, but `--check` was provided."*
- `pip-audit` declared in `pyproject.toml` (dev group, line 36) but absent from
  `uv.lock` (0 occurrences pre-fix).
- This unblocks every crawler lane: `uv sync` no longer rewrites `uv.lock`, so the
  dirty-tree gate passes.

## Verification (additive-only, as required)

Compared pinned `name==version` pairs before vs after `uv lock`:

| metric | result |
|---|---|
| packages before | 68 |
| packages after | 86 |
| existing pins MOVED | **NONE** |
| existing pins REMOVED | **NONE** |
| packages ADDED | 18 (pip-audit + transitive deps) |
| `git diff --stat` | **418 insertions(+), 0 deletions(-)** |
| non-additive diff lines | NONE (all diff lines are additions) |
| `uv lock --check` (post-fix) | **exit 0** |

Added packages (pip-audit + its transitive closure):
`boolean-py==5.0`, `cachecontrol==0.15.0`, `charset-normalizer==3.5.3`,
`cyclonedx-python-lib==11.14.0`, `defusedxml==0.7.1`, `license-expression==30.4.4`,
`msgpack==1.2.4`, `packageurl-python==0.17.6`, `pip==26.3`, `pip-api==0.0.35`,
`pip-audit==2.10.1`, `pip-requirements-parser==32.0.1`, `py-serializable==2.2.0`,
`pyparsing==3.3.3`, `requests==2.34.2`, `sortedcontainers==2.4.0`, `tomli==2.5.0`,
`tomli-w==1.2.0`.

`pip-audit` resolved to `2.10.1`, the lower bound in `pyproject.toml` and the version
cjena-hr validated (2026-12-06).

## Evidence

- `evidence/uvlock-109/diff-stat.txt` — diff stat + pinned-version comparison +
  non-additive-line check.
- `evidence/uvlock-109/lock-check.txt` — `uv lock --check` output (exit 0).

## Scope

- Only `uv.lock` changed (regenerated). No `pyproject.toml`, no source, no tests.
- Rollback: `git checkout main -- uv.lock` (restores the previous lockfile), or
  revert this PR.