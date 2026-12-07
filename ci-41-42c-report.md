# ci-41-42c report — 2026-12-07

**PR: https://github.com/bureksirovic-web/cjena-crawler/pull/58** (branch `lane/ci-41-42c`, base `main` @ 6402e3b). Not merged, per instructions.

## Recovery execution

1. Saved prior work: `git diff` → `/tmp/ci-41-42-work.patch` (704 lines); `evidence/ci-41-42/` copied to `/tmp/ci-41-42-evidence/`.
2. Old branch `lane/ci-41-42` left untouched as backup. New branch `lane/ci-41-42c` created from **gh/main** (6402e3b). Note: `origin` is a stale local mirror (c88ca362, 4 squash-commits behind GitHub); the true current main is on remote `gh`, so the clean branch and the pre-push rebase (`git pull -q --rebase gh main`) both used `gh/main`.
3. Patch applied with `git apply --3way` — all three files applied cleanly against current main, no conflicts.
4. One hand fix on top: the ci.yml gitleaks comment claimed a repo `.gitleaks.toml` "merged on main" — no such file exists anywhere in history; comment corrected to "gitleaks' default ruleset". YAML re-validated after the edit.

## What ci.yml now does

- **build job**: `postgres:16-alpine` service container (health-checked); provisioning step (fail-closed) loads `service/db/psql.sql` into `cjena_api_test`/`cjena`/`cjena_register_test`, creates roles `cjena_ro`/`cjena_rw`/`cjena_reg` with per-run random passwords, writes `/etc/cjena/*.cred` in systemd-creds format with round-trip decrypt verification, and probes `sudo -u postgres psql`; env sets `CJENA_CI_DSN` + all four `CJENA_REQUIRE_*_DB=1`.
- **conftest fail-closed guard**: session-level backstop — any DB-availability skip (matched by reason markers) while a require flag is set → session exit 1 with a banner listing nodeids. Data-dependent skips stay tolerated.
- **tests/_db_provision.py**: `CJENA_CI_DSN` TCP mode for provisioning; rig path unchanged when unset.
- **gitleaks job**: pinned 8.30.1 + checksum verify, `fetch-depth: 0`, refs pruned to HEAD-reachable, `--redact`, one inline accepted-baseline entry (single `generic-api-key` false positive on deleted fixture data, commit 1bf930c6); anything outside the baseline fails red.
- **pip-audit job**: `uv export --frozen --no-emit-project` → `pip-audit --strict`, empty-export guard.
- Plus `permissions: contents: read`, concurrency cancel, 30-min timeout.

## Check results (all local, on the committed tree)

| Check | Result |
|---|---|
| YAML validity (`yaml.safe_load`) | OK; jobs = build, gitleaks, pip-audit |
| `ruff check .` | All checks passed |
| `ruff format --check .` | 143 files already formatted |
| `ty check` | All checks passed |
| `pytest` with all 4 require flags | **817 passed, 6 skipped, exit 0** (62 s; the 6 skips are data-dependent, not availability — guard did not fire) |
| Guard probe (synthetic availability skip + `CJENA_REQUIRE_V2_DB=1`) | **exit 1** with banner — fail-closed verified, probe file removed |
| Local `gitleaks git` full-history scan | rc=1, exactly 1 finding = the documented baseline (440 commits) |
| Baseline-filter logic replayed against that report | rc 0 + warning |
| Hydrogen cross-check | **NOT RUN — backend auth failure** (one attempt; agy returned "authentication failed or timed out") |

No postgres service container was needed locally: the rig's own postgres (:5432) with `/etc/cjena` cred files was reachable, so the DB-backed tests ran against it. No extra ports opened, nothing to kill.

## Evidence

- `evidence/ci-41-42/gitleaks-full-history-2026-12-07.txt` and `gitleaks-report.json` (committed with the PR; redacted).
- Backups: `/tmp/ci-41-42-work.patch`, `/tmp/ci-41-42-evidence/`.

## Issues/PR state

- PR #58 body carries `Fixes bureksirovic-web/cjena-crawler#41` and `...#42`; issues auto-close on merge. No `gh issue close` used.
- Old branch `lane/ci-41-42` (5 stale commits) untouched; can be pruned after merge.