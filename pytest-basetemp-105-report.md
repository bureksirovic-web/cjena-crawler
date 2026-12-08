# pytest-basetemp-105 — private per-run pytest basetemp (Fixes bureksirovic-web/cjena-crawler#105)

**Verdict: DONE.** Lane `pytest-basetemp-105`, branch `lane/pytest-basetemp-105`.

## Problem (issue #105)

`pyproject.toml [tool.pytest.ini_options]` sets only `testpaths`, no `basetemp`.
Tests use the `tmp_path` fixture, which defaults to the shared system TMPDIR
(`/tmp`, or `$TMPDIR` where set). Concurrent pytest runs — two lanes, or CI +
local — share one TMPDIR root and clobber each other's `tmp_path`: failures
are unattributed to a run, and a passing test can read another run's leftover
artifacts → **false failures AND false greens**. This mirrors cjena-hr#87,
fixed there by PR #616 (private per-run basetemp), never mirrored here. The
repo-root `conftest.py` is an empty 0-byte file, so nothing currently guards
this exposure.

## Fix — exact mirror of cjena-hr PR #616 (`tests/conftest.py` hunk)

Fetched via `gh pr diff 616 -R bureksirovic-web/cjena-hr`. Added to
`tests/conftest.py` without removing or altering any existing code:

1. `import shutil` / `import tempfile` added to the import block.
2. `_PRIVATE_BASETEMP_ATTR = "_cjena_crawler_conftest_private_basetemp"`
   plus a `pytest_configure(config)` hook: when `config.option.basetemp is
   None`, it sets `config.option.basetemp = tempfile.mkdtemp(prefix="cjena-crawler-pytest-")`
   and records the dir on config under the private attribute. Prefix adapted
   from cjena-hr's `cjena-pytest-tests-` to `cjena-crawler-pytest-` per the
   lane brief.
3. Cleanup inside the **existing** `pytest_sessionfinish`: `shutil.rmtree`
   of the private dir recorded under `_PRIVATE_BASETEMP_ATTR`, placed before
   the existing early returns so cleanup runs even on failed runs. The
   existing fail-closed DB-skip guard logic is untouched.

Idempotent, as in #616: basetemp is only set when nothing else already did,
so an explicit `--basetemp` (or any future root-conftest guard) is always
respected — whichever setter runs first wins, the other is a no-op. The dir
removed at session end is only the one THIS file created; an explicit
`--basetemp` belongs to its caller and is left alone. A SIGKILLed run leaves
its uniquely-named residue, which cannot be another run's state.

## Verification (evidence in `evidence/pytest-basetemp-105/`)

- **Collection**: `uv run pytest tests/ -q --co -q` → RC=0, 91 files,
  **1433 tests collected** (sum of per-file counts in
  `00-collection.log`).
- **Probe 1 — default run** (`01-default-run-probe.log`): `BASETEMP-PROBE`
  printed `/home/tomi/.local/state/dsh-tmp/cjena-crawler-pytest-urt0gvpf`
  (unique private dir, under `$TMPDIR`); `tmp_path` resolved inside it;
  after the run, **no `cjena-crawler-pytest-*` residue** (sessionfinish
  cleanup fired). RC=0.
- **Probe 2 — two concurrent runs** (`02a/02b-concurrent-run-*.log`,
  `02-concurrent-summary.txt`): run A got `cjena-crawler-pytest-5noroxcu`,
  run B got `cjena-crawler-pytest-d10j_q29` — distinct private dirs; both
  RC=0; both dirs cleaned afterwards. This is the concurrency-collision
  scenario from #105, demonstrably disjoint.
- **Probe 3 — explicit `--basetemp`** (`03-explicit-basetemp.log`):
  `--basetemp=$PWD/.explicit-basetemp-probe` was respected verbatim (probe
  printed that exact path) and the dir was **preserved** after the session
  (hook only removes what it created).
- **Lint**: `uv run ruff check tests/conftest.py` → All checks passed.
- DB-backed suite not run (no `cjena_api_test` DSN in this lane): the
  fail-closed skip guard and fixtures are unaltered; the probe runs exercised
  `pytest_sessionfinish` end-to-end (RC=0, guard path intact). The temporary
  probe test file was deleted before commit; only owned files are committed.

## Observation for the orchestrator (not fixed here — outside owned glob)

`uv sync --frozen` rewrites `uv.lock` (+418 lines: pip-audit transitive
deps) because `gh/main`'s lockfile predates the `pip-audit>=2.10.1` dev-group
declaration in `pyproject.toml` (added around dep-bump lane #95). The drift
is pre-existing on main; I restored `uv.lock` and committed only owned files.
A follow-up lane should run `uv lock` and commit the refreshed lockfile.

## Rollback

`git revert` the single commit on this branch (touch only
`tests/conftest.py` + report/evidence); before the fix, behaviour was the
shared-TMPDIR default with no hook side effects.