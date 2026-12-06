# Lane crawler-ci-green — report

**Issue:** bureksirovic-web/cjena-hr#98 — Crawler main CI red on all four required steps.
**Worktree:** /home/tomi/worktrees/cjena-crawler/crawler-ci-green (branch lane/crawler-ci-green, base a694a8e).
**Owned globs:** `*`, `crawler-ci-green-report.md`, `evidence/crawler-ci-green/*`.
**Verdict:** all four required CI steps green locally. 2 commits. Zero failures.

## Acceptance — all four gates (quoted)

Run with the worktree's own `.venv` after `uv sync --frozen`.

| Gate | Command | Before (base a694a8e) | After |
|---|---|---|---|
| ruff check | `ruff check .` | exit 1, 3 errors | `All checks passed!` exit 0 |
| ruff format | `ruff format --check .` | exit 1, 15 files would reformat | `90 files already formatted` exit 0 |
| ty | `ty check` | exit 1, 2 diagnostics | `All checks passed!` exit 0 |
| pytest | `pytest -q --basetemp=$(mktemp -d)` | exit 1 — `2 failed, 298 passed, 20 skipped` | exit 0 — `300 passed, 20 skipped` |

The lane-done project check (`uv run --frozen ruff check && uv run --frozen pytest -q -o addopts=`) also exits 0: `300 passed, 20 skipped`.

> Note on the format count: the brief/issue cited "68 of 90 files". Measured at base in this worktree it was **15 of 90** (`15 files would be reformatted, 75 files already formatted`). The 68 figure is stale or environment-specific; the gate is `ruff format --check .` exit 0 either way, which now holds.

## Falsification — red before, green after

### ruff errors (3) — red at base, green after hand edits

Red (`ruff check .` at a694a8e, exit 1):
```
service/routers/v2.py:351:5: F841 Local variable `base_units` is assigned to but never used
tests/test_threat_controls.py:26:8: F401 [*] `math` imported but unused
tests/test_v2_public.py:291:5: F841 Local variable `row` is assigned to but never used
Found 3 errors.
```
Green after: `ruff check .` → `All checks passed!` exit 0.

Hand edits (no `--fix`):
- `service/routers/v2.py:351` — deleted the dead `base_units = {...}` set in `_product_payload`. Per-chain units are computed in `_aggregate_chains`; nothing consumed the set. The `unit`/`base_quantity` fields in the payload come from the product row and the per-chain rows, not from this set.
- `tests/test_threat_controls.py:26` — deleted unused `import math` (no `math.` usage anywhere in the file).
- `tests/test_v2_public.py:291` — deleted unused local `row = seeded["town_ean_row"]` in `test_product_detail_town_scoping` (the test asserts via `dbq` SQL, never reads `row`). The fixture still returns `town_ean_row`; only the dead local was removed.

### ty diagnostics (2) — red at base, green after

Red (`ty check` at a694a8e, exit 1):
```
error[unresolved-attribute]: Object of type `Database` has no attribute `get_chain_products`
   --> service/db/import.py:164:22
error[unresolved-attribute]: Module `subprocess` has no member `TimeoutError`
  --> tests/test_fold_visibility.py:84:22
Found 2 diagnostics
```
Green after: `ty check` → `All checks passed!` exit 0.

Fixes:
- `service/db/base.py` — added the abstract `get_chain_products(self, chain_id: int) -> dict[str, dict[str, Any]]` member to the `Database` ABC, matching `PostgresDatabase.get_chain_products` (psql.py:132) exactly. `import.py:164` is typed against the base `Database`; the concrete method existed but was missing from the base type. `psql.py` behavior unchanged. Only `PostgresDatabase` subclasses `Database` (RegisterDatabase/ReadOnlyDatabase are standalone), so the new abstractmethod breaks no other concrete class.
- `tests/test_fold_visibility.py:84` — `subprocess.TimeoutError` → builtin `TimeoutError` (same exception; subprocess re-exports it but ty doesn't know). `subprocess` is still imported/used for `subprocess.run`.

### pytest failures (2) — red at base, green after

Red (full-suite run at a694a8e, exit 1): `2 failed, 298 passed, 20 skipped`.

1. `tests/service/db/test_import.py::test_product_with_a_too_long_barcode_is_skipped`
   Red: `AttributeError: '_FakeDatabase' object has no attribute 'get_chain_products'. Did you mean: 'chain_products'?` at `service/db/import.py:164`.
   Fix: `_FakeDatabase` gains `get_chain_products(chain_id)` mirroring psql.py's `{code: row-dict}` shape, built from the fake's stored `chain_products` (`p.to_dict()` for rows of that chain). Same root cause as ty #1.
   Green: test passes.

2. `tests/test_v2_public.py::test_reference_price_exposed`
   Red: `assert None is not None` at `tests/test_v2_public.py:264` — `reference_price_date` is None when `reference_price` is exposed.
   Fix: the `seeded` fixture's anchor-selection query (see #83 below). Green: test passes deterministically.

After both fixes the targeted run `pytest tests/service/db/test_import.py tests/test_v2_public.py::test_reference_price_exposed tests/test_fold_visibility.py` → `8 passed`, and the full suite → `300 passed, 20 skipped` (exit 0).

## Issue #83 — test-side half fixed here (not closed by hand)

`test_reference_price_exposed` fails because the `seeded` fixture picks its anchor EAN with an arbitrary tie-break:
`... WHERE c.code='lidl' AND p.anchor_price IS NOT NULL GROUP BY pr.ean ORDER BY count(*) DESC LIMIT 1`.
When the picked EAN has chains whose anchor rows carry no `anchor_price_date`, the endpoint *correctly* exposes `reference_price_date: null` and the test's "every anchored chain has a date" assertion fails. The endpoint is right; the **fixture selection query is the defect** (test-side).

Measured live against `cjena_api_test` (2026-12-06), which corrects two points in #83's body:
- The tie is now **8-way at count=63** (not 5-way): `11210000018, 194735367870, 20000639, 20000646, 20000653, 20000660, 20000691, 20000851`.
- **The lidl-only `HAVING` filter #83 proposes is insufficient.** Tied EAN `11210000018` has **all 63 of its lidl anchor rows dated** (`undated_lidl=0`); its **636 undated anchor rows sit on non-lidl chains** (konzum/ntl/studenac). A lidl-scoped `HAVING count(*) FILTER (WHERE anchor_price_date IS NOT NULL) = count(*)` passes for `11210000018`, so it would still be picked and the test would still fail.

Fix applied (test-only, in the fixture): exclude any EAN with an undated anchor row on **any** chain, and make the tie-break deterministic:
```sql
WHERE c.code = 'lidl' AND p.anchor_price IS NOT NULL
  AND NOT EXISTS (
      SELECT 1 FROM public.chain_products cp2
      JOIN public.prices p2 ON p2.chain_product_id = cp2.id
      WHERE cp2.product_id = pr.id
        AND p2.anchor_price IS NOT NULL
        AND p2.anchor_price_date IS NULL)
GROUP BY pr.ean
ORDER BY count(*) DESC, pr.ean
LIMIT 1
```
Measured winner: `194735367870` (lidl-only, 63 anchor rows, 0 undated) — every chain exposing `reference_price` also exposes `reference_price_date`. The fixture's assert message was updated to name the #83 filter. This closes the **test-side half** of #83 (option b). The **data-side half** (option c: date every anchor row in the seed; 11.78M of 13.6M anchor rows in `cjena_api_test` have `anchor_price` but null `anchor_price_date`) remains open under #83. #83 is **not** closed by hand — it closes only when this PR merges; evidence is commented on #83.

## The 20 skipped tests — all cited, none accidental

All 20 skips are in `tests/test_users_register.py`, every one with the identical cited reason:
`SKIPPED [1] tests/test_users_register.py:<line>: no registration test DB available (set CJENA_REG_TEST_DSN)`.

This is a **missing optional dependency**, not an accident: `_resolve_reg_dsn()` returns None when neither `CJENA_REG_TEST_DSN` is set nor `/etc/cjena/reg-db-password.cred` can be decrypted. On this rig only `importer-db-password.cred` and `ro-db-password.cred` exist (verified: `ls /etc/cjena/`); the reg credential file is not provisioned, so the registration-test DB is genuinely unavailable. The skip is intentional and carries a cited reason plus the env var to set, and escalates to a hard failure under `CJENA_REQUIRE_REG_DB=1` (R6 lesson: skip counts visible, never silent). **No skip was an accident** (no function-local import was stripped). Per the brief, a cited-reason skip for a missing optional dependency is acceptable.

Counts: **300 passed, 20 skipped, 0 failed** (zero failures required; the 20 skips are all cited).

## Commits

1. `131794c` — `ci: green ruff check, ty check, and pytest (closes #98 test-side)` — 6 files:
   `service/db/base.py`, `service/routers/v2.py`, `tests/service/db/test_import.py`, `tests/test_fold_visibility.py`, `tests/test_threat_controls.py`, `tests/test_v2_public.py`.
2. `63f0cd1` — `style: ruff format sweep (15 files) — formatting only, AST-identical` — 15 files reformatted by `ruff format .`.

Format-sweep purity verified mechanically: every one of the 15 changed files parses to an **identical AST** (`ast.dump` comparison vs the previous commit) — 15/15 AST-identical, so the sweep is purely formatting, no semantic change. All four gates re-run green after the sweep.

`git show --stat` on each commit confirms only intended files (listed above); working tree clean; no commits outside the owned globs.

## Blockers

None. All four required CI steps green locally; lane check exits 0.