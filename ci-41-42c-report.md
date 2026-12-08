# ci-41-42c report — 2026-12-07

**PR history: #58 CLOSED 2026-12-08T00:35Z by the operator** (stale: build failed,
#42 half merged separately via #103; operator filing a fresh focused lane for
#41 only). This branch `lane/ci-41-42c` was rebased onto gh/main (2d56ff5)
with the security-job hunks resolved to main's #103 versions, and is the
successor for the #41 half. Original PR:
https://github.com/bureksirovic-web/cjena-crawler/pull/58 (base was 6402e3b).

## Recovery execution

1. Saved prior work: `git diff` → `/tmp/ci-41-42-work.patch` (704 lines); `evidence/ci-41-42/` copied to `/tmp/ci-41-42-evidence/`.
2. Old branch `lane/ci-41-42` left untouched as backup. New branch `lane/ci-41-42c` created from **gh/main** (6402e3b). Note: `origin` is a stale local mirror (c88ca362, 4 squash-commits behind GitHub); the true current main is on remote `gh`, so the clean branch and the pre-push rebase (`git pull -q --rebase gh main`) both used `gh/main`.
3. Patch applied with `git apply --3way` — all three files applied cleanly against current main, no conflicts.
4. One hand fix on top: the ci.yml gitleaks comment claimed a repo `.gitleaks.toml` "merged on main" — no such file exists anywhere in history; comment corrected to "gitleaks' default ruleset". YAML re-validated after the edit.

## What ci.yml now does

- **build job**: `postgres:16-alpine` service container (health-checked); provisioning step (fail-closed) loads `service/db/psql.sql` into `cjena_api_test`/`cjena`/`cjena_register_test`, creates roles `cjena_ro`/`cjena_rw`/`cjena_reg` with per-run random passwords, writes `/etc/cjena/*.cred` in systemd-creds format with round-trip decrypt verification, and probes `sudo -u postgres psql`; env sets `CJENA_CI_DSN` + all four `CJENA_REQUIRE_*_DB=1`.
- **conftest fail-closed guard**: session-level backstop — any DB-availability skip (matched by reason markers) while a require flag is set → session exit 1 with a banner listing nodeids. Data-dependent skips stay tolerated.
- **tests/_db_provision.py**: `CJENA_CI_DSN` TCP mode for provisioning; rig path unchanged when unset.
- **gitleaks / pip-audit jobs**: these landed on main separately (#103) while this
  lane was in flight; the rebase onto gh/main (2d56ff5, 2026-12-08) took main's
  merged versions — pinned 8.30.1 + checksum verify, `fetch-depth: 0`, refs
  pruned to HEAD-reachable, `--redact`, fingerprint-scoped `.github/workflows/
  gitleaksignore` (one verified false positive: the public Azure Application
  Insights telemetry key in eaf93be's evidence); pip-audit via
  `uv export --frozen --no-emit-project` → `pip-audit==2.10.1 --strict` with
  libxml2/libxslt dev headers and an empty-export guard. The lane's earlier
  inline-baseline approach is superseded; the original measurement is kept in
  `evidence/ci-41-42/`. Workflow-level `permissions:`/`concurrency:` blocks:
  main's #103 deliberately keeps the build job at its pre-#42 defaults, so the
  rebase resolution dropped the lane's workflow-level blocks (the build job's
  30-min timeout stays). The bakmaz false positive (commit 1bf930c6) is not
  reachable from this branch after the rebase, so it needs no ignore entry.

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
## 2026-12-08 update — seed fixture + full provisioning (issues #41/#42 close-out)

CI run 47895324554 failed 43 tests / 12 errors because provisioning loaded
only `service/db/psql.sql` — no `cjena` schema, no fixture data, and the
`cjena_reg` grants leaked write access beyond `users`. Fixed in two files:

### `service/db/cjena_seed.sql` (new, deterministic fixture)

Generated, public-data-only, no secrets. Loads idempotently (TRUNCATE
first) into `cjena_api_test` AND `cjena`:

- 6 chains (lidl, konzum, ntl, studenac, tommy, boso); 55 stores incl.
  geocoded ring stores for the four storeless plan-radius towns and a
  Varaždin store; boso geocoded but unmapped (AC1 chain-filter case).
- 10 products with valid EAN-13 check digits; 11 chain_products (incl.
  two KLARA rows sharing demo EAN 3858881320017 for v1 tost/toast/klara
  acceptance); prices, chain_stats (6 chains @ 2026-12-06) and
  chain_prices (11 rows @ 2026-12-06) so the v1 search EXISTS gate passes.
- `cjena.store_town`: 54 rows — zagreb strictly largest (51 > 50 raw cap),
  virovitica 2, varazdin 1; ring stores unmapped.
- `cjena.price_spans` mirror `public.prices` (open spans per latest row,
  closed spans for superseded rows) so `spans_to_days` reproduces the
  independent prices computation exactly (verified: 1.39/1.39/12 both sides).
- `cjena.fold_runs`: all 6 chains folded @ 2026-12-06, gate_reason NULL
  (freshness endpoint); `cjena.compute_chain_weekly('2026-11-30')`
  materialised (national-history test).
- Fixture determinism verified against the EXACT `seeded`-fixture SQL:
  anchor_ean = kruh (only dated-anchor EAN), popular max = milk (12 town
  stores, unique), differing = milk (zagreb 1.39 ≠ national 1.19) ⇒
  town_ean = milk. Trgm band verified: max similarity vs 'mljeko' over all
  seeded names = 0.2381 ∈ [0.15, 0.3); every TEST_DB_NONEMPTY issue query
  LIKE-matches ≥ 1 row. Basket pair: milk priced at all 12 lidl-zagreb
  stores, kruh at 5 (strictly fewer). AC2 selector = apsevci, AC3 =
  orahovica; plan-radius rings: apsevci/arapovac/gornji-bogicevci ≤ 15 km,
  begluci > 15 ≤ 30 km with a priced EAN in each ring.

### `.github/workflows/ci.yml` provisioning changes

- New step 2b: loads `cjena_schema.sql` + `cjena_seed.sql` into
  `cjena_api_test` AND `cjena`, fail-closed (`ON_ERROR_STOP`, no tolerance).
- `DROP ROLE IF EXISTS cjena_wrong_role` (wrong-role reg test expects it).
- `cjena_ro`: + USAGE/SELECT on the `cjena` schema (history/freshness
  endpoints read price_spans/fold_runs/chain_weekly/store_town).
- `cjena_rw`: + USAGE on `cjena` schema + DML on `cjena.fold_runs`.
- `cjena_reg`: narrowed from ALL TABLES to `users`-only INSERT+SELECT +
  `users_id_seq` USAGE, mirroring `ops/provision-reg-role.sql` — the old
  grant leaked write access to chains/products.

### Verification (targeted, container `cjena-ci-verify-58`, port 55433)

Mirrors the CI service container (postgres:16-alpine, non-standard port).
Schema + seed load COMMIT-clean into both DBs; every grant statement
applied and functionally probed per role (ro reads cjena schema + is
denied writes; rw writes chains/fold_runs/products; reg inserts users,
is denied chains UPDATE and users DELETE — the latter is the behaviour
`test_role_delete_on_users_denied` pins). `ruff check`, `ruff format
--check`, `ty check` all green on the committed tree. Full pytest run
deferred to CI per operator deadline (targeted verification only).

### Close-out (2026-12-08, final)

Successor PR: **#107** (#58 closed by operator as stale; #42 half already
merged via #103). First run on the rebased branch failed one test —
`test_products_list_keyset_pagination` (needs total > 10 for a non-empty
page 2; the seed had exactly 10 products). Fixed by adding 5 pure filler
products (no chain_products/prices — fixtures untouched; verified locally:
the keyset tests + full `test_v2_public.py`/`test_search_trgm.py`, 30 tests,
green). Final run **47958156378** (head da6f7e2): build, gitleaks,
pip-audit all **success**. PR commented with the green link; not merged.
