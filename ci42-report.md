# ci42-report — gitleaks + pip-audit CI jobs (issue #42)

Lane: `lane/ci42`, worktree `/home/tomi/worktrees/cjena-crawler/ci42`.
Issue: bureksirovic-web/cjena-crawler#42 (S1, audit-frontier). Follow-up filed: #101.
Date: 2026-12-08. Effort: LOW-MEDIUM, completed in one session.

## Verdict

DONE (local). Two new REQUIRED CI jobs — `gitleaks` (secret scan of full git
history) and `pip-audit` (Python dependency advisories) — mirror cjena-hr's CI
implementation (cjena-hr issues #53/#73/#103 lineage). The existing `build` job
is byte-identical (diff is purely additive: 156 insertions, 0 deletions).

## What changed (owned files only)

| File | Change |
|---|---|
| `.github/workflows/ci.yml` | + `gitleaks` job, + `pip-audit` job; build job untouched |
| `.github/workflows/gitleaksignore` | new — single fingerprint-scoped false-positive entry |
| `pyproject.toml` | + `pip-audit>=2.10.1` in the `dev` group (declaration only) |
| `ci42-report.md`, `evidence/ci42/*` | this report + logs |

`uv.lock` NOT touched (outside lane ownership). See "Stale lock" below;
follow-up issue #101 filed for the lock refresh.

## Design decisions (and why)

1. **Runner: `ubuntu-24.04`, not self-hosted.** cjena-hr runs everything on a
   self-hosted runner because its account had a GitHub-hosted Actions billing
   failure (cjena-hr #503). This repo's GitHub-hosted runs are healthy
   (measured 2026-12-08: last 8 runs green, `gh run list`). New jobs follow
   this repo's convention.
2. **gitleaks: same pinned binary as cjena-hr** — 8.30.1, checksum-verified,
   OSS CLI (no license secret), `fetch-depth: 0`, HEAD-reachable-ref pruning
   (cjena-hr's #337/#354 fix: a secret on an unmerged branch must not fail
   unrelated PRs), `--redact` (public-repo log safety), exit 1 on any leak,
   no silencing beyond the one fingerprint-scoped ignore entry.
3. **One false positive, fingerprint-scoped.** The full-history scan finds
   exactly 1 finding: `generic-api-key` on
   `evidence/adapter-hocu-knjigu/cjenici_index_20261208.html:66` (commit
   eaf93be). Verified false positive: it is the target site's OWN public Azure
   Application Insights telemetry connection string, captured verbatim in a
   saved snapshot of hocuknjigu.hr's public index page (InstrumentationKeys
   ship in every visitor's browser by design; they submit telemetry, they do
   not read data). Suppressed via gitleaks' fingerprint mechanism (v8.10.0+),
   entry `commit:file:rule:line` in `.github/workflows/gitleaksignore`,
   referenced with `-i`. Any NEW finding — or the same file moved — still
   fails. Comment lines in the ignore file verified tolerated by 8.30.1.
   Inline `#gitleaks:allow` comments were tested and REJECTED (the match is on
   a minified one-liner; the allow comment does not suppress it — measured,
   3 findings with `--ignore-gitleaks-allow`).
4. **pip-audit: `uv export` + `uvx pip-audit==2.10.1 --strict`, no lockfile
   change.** cjena-hr's exact approach (`pip-audit -r uv.lock` dies on uv
   lockfiles — "Invalid requirement: = is not a valid operator"). Version
   pinned in the workflow = the one cjena-hr validated AND the current PyPI
   release (measured 2026-12-08: 2.10.1). libxml2/libxslt header step mirrors
   cjena-hr #103 (fail-closed, distro-aware). `--strict` so an uncollectable
   dependency is an error, not a silent pass. Empty-export guard included.
5. **No workflow-level `permissions:`/`concurrency:` added.** The build job
   keeps its exact pre-#42 behavior; the new jobs scope `contents: read` at
   job level. (Avoids changing existing-job semantics, per the brief.)
6. **pip-audit declared in pyproject dev group** (per the brief) but the lock
   was NOT regenerated: `uv.lock` is outside lane ownership and lane-done
   enforces ownership over the whole branch diff. Measured: the declaration
   breaks nothing — `uv sync --frozen`, `uv sync --dev` (what the build job
   runs), `uv run --frozen ruff/pytest` and `uv export --frozen` all succeed
   with the stale lock (uv tolerates it; `uv lock` would re-resolve
   additive-only: +418/-0, pip-audit + transitive deps, zero existing pin
   moves). Follow-up issue #101 asks a lock-owning lane to commit the refresh.

## Local verification (all measured 2026-12-08, logs in evidence/ci42/)

| Check | Command | Result |
|---|---|---|
| gitleaks install | pinned 8.30.1 tarball + checksums | checksum OK, `8.30.1` |
| gitleaks scan (positive path) | exact CI script (pruning + `-i` ignore + report) on a full clone at gh/main HEAD | **exit 0, "no leaks found"** (421 commits, ~41 MB) |
| gitleaks negative control | planted secret pattern in a fresh repo | **exit 1, "leaks found: 1"** |
| pip-audit (positive path) | exact CI commands (`uv export --frozen` + `uvx pip-audit==2.10.1 --strict`) against the COMMITTED uv.lock | **exit 0, "No known vulnerabilities found"** (72 pins) |
| pip-audit negative control | `lxml==5.4.0` requirements file | **exit 1, PYSEC-2026-87** |
| stale-lock compatibility | `uv sync --frozen`, `uv sync --dev`, `uv run --frozen ruff check`, `uv run --frozen pytest -q -o addopts=` | all rc=0 (pytest: 1311 passed, 7 skipped) |
| YAML validity | `yaml.safe_load` on ci.yml | 3 jobs parsed; build matrix/steps unchanged |

Note on the gitleaks negative control: several conventional fake-secret
variants (AKIA-prefixed example key, ghp_ token, github_pat_) are NOT detected
by gitleaks 8.30.1's default ruleset (measured — the aws-access-token rule
requires the non-example key id); the control therefore used the
`InstrumentationKey=<guid>` pattern that the ruleset DOES detect, which is the
same rule family as the one real finding. The control proves the scan fails on
a detected leak, not that every secret shape is caught.

## Blockers / open items

- **Stale uv.lock** (issue #101): pyproject declares `pip-audit>=2.10.1`, the
  committed lock does not contain it. CI unaffected (verified above); the
  fix is one `uv lock` in a lane that owns uv.lock.
- CI on this PR is the first real evidence for the two new jobs on GitHub
  (local rehearsal is the best available substitute; `lane-done --wait`
  reports the GitHub verdict).
- No dev ports used (no servers involved); nothing to kill.

## Rollback

`git revert` of the single lane commit (or delete the two jobs + ignore file);
the build job is untouched, so rollback returns CI to its exact prior state.