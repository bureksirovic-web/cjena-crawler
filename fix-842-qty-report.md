# fix-842-qty report — POST /v2/basket/plan/ qty contract (cjena-hr#842)

Lane: `fix-842-qty` (branch `fix-842-qty`, started at crawler main `27040fe`,
rebased onto `8eeb25a` after #154 merged mid-work; clean rebase, no conflicts).
Issue: bureksirovic-web/cjena-hr#842. Crawler PR: opened by `lane-done` (see below).

## What was broken

`BasketPlanItem` in `service/routers/v2.py` declared `ean: Any = None`,
`qty: Any = None` — the OpenAPI contract says qty is optional — but the
endpoint 400'd on an OMITTED qty with an error leaking the Python type name:

> `quantity for ean '...' must be an int, got NoneType`

The web frontend always sends qty (`web/lib/api.ts` getTwoStorePlan builds
`{ ean, qty }` per entry), so this was contract drift, not a live user break.

## Choice: option (a) — qty genuinely optional, defaults to 1

**Chosen: (a).** An omitted qty now defaults to 1, documented in the model
docstring and the endpoint Contract bullet.

Why (a) over (b):

1. **The codebase's established intent is already "optional, default 1".**
   The sibling endpoint `GET /v2/basket/` (`service/basket_lines.py:153-158`)
   parses `raw.get("qty", 1)` and documents the rejection as "qty must be an
   integer (optional, default 1)". Making plan's qty required (`int`) would
   split the two basket contracts apart; default-1 aligns them.
2. **Option (b) would fight the deliberate `Any` design.** The model docstring
   (issue #40 / audit F09-S2) states `Any` is ON PURPOSE so pydantic never
   coerces. `qty: int` would make pydantic coerce `"2"`→2, `True`→1, `2.0`→2,
   breaking the audit-locked tests in `tests/test_basket_qty_40.py` (owned by
   the qty-validate-40 lane, not this one): string/bool/float qty must 400.
3. **(a) is the smaller honest diff**: the schema's "optional" declaration
   becomes true instead of the behavior changing to match a stricter schema.

**Omission vs explicit null stay separable.** `{"qty": null}` explicitly sent
is NOT an omission: it stays a 400 with the #40 audit wording (locked by
`tests/test_basket_qty_40.py::test_none_qty_line_rejected`, which asserts
"must be an int, got NoneType" — that file is outside this lane's ownership).
The distinction uses `model_fields_set`, not the field default, so "client
left it out" and "client sent null" remain different requests. The NoneType
leak on the OMITTED path (the case #842 reports) is gone because that path
no longer errors.

## Changes (owned files only)

- `service/routers/v2.py` — three hunks, all inside the BasketPlanItem/qty
  region (lines ~2978-3100):
  - `BasketPlanItem` docstring: documents the default-1 contract and the
    omission-vs-null distinction (#842).
  - `basket_plan` docstring Contract bullet: "an OMITTED qty defaults to 1
    (cjena-hr#842), while an explicit \"qty\": null stays a 400".
  - validation loop: `if "qty" not in item.model_fields_set: qty = 1`.
  No other region touched. PR #152's relevance/ranking region (search
  ranking helpers ~lines 1086-1660) is untouched; #152 still OPEN/unmerged
  at push time. gh/main moved 27040fe → 8eeb25a (#154) mid-work; rebased
  cleanly (no overlap with the qty region).
- `tests/test_basket_plan_qty.py` — NEW. DB-free (in-memory FakePool, same
  pattern as test_basket_qty_40.py). Covers: qty omitted (→200, total 1.00),
  omitted qty summing with explicit duplicates (1+2=3), explicit null (→400),
  qty=0 (→400 ">= 1"), qty negative (→400 ">= 1"), qty string (→400
  "must be an int, got str", no NoneType leak), qty valid (→200).
- `tests/test_api_basket_plan.py` — one-line removal: the parametrize entry
  `{"ean": "X"},  # TypeError: missing qty (None)` encoded the OLD buggy
  behavior (omitted qty → 400); with the fix an omitted qty is valid
  (defaults to 1), so the entry is stale. Ownership for this file was
  extended by the orchestrator after the full-suite run flagged it
  (`test_malformed_qty_is_400[item5]` was the only failure; 1649 passed).
  The other 7 malformed items are intact.

## Verification

- `uv run pytest -q tests/test_basket_plan_qty.py tests/test_basket_qty_40.py`
  → **18 passed** (9 new + 9 pre-#40 audit tests still green).
- `uv run ruff check` → All checks passed.
- `uv run ruff format --check` (owned files) → both already formatted.
- Full lane-check (`uv run --frozen ruff check && uv run --frozen pytest -q
  -o addopts=`) run via lane-done; evidence in `evidence/fix-842-qty/`.

## STRINGS-TODO (cjena-hr web/STRINGS-TODO.md)

**No new user-facing strings introduced.** The fix adds no Croatian prose:
the default-1 behavior is silent, and the 400 wording reuses the existing
English qty vocabulary verbatim. Nothing to add to web/STRINGS-TODO.md; not
noted there either (recorded here per the task instruction).

## Blockers / reports (not worked around)

1. **Lane metadata was missing.** The worktree existed but had no
   `lane-issue`/`lane-owners` in its gitdir (lane-start was never run here),
   so the pre-commit hook's glob enforcement was a silent no-op and
   `lane-done` would have refused ("not a lane worktree"). I created the two
   metadata files exactly as lane-start writes them (`lane-issue` = 842;
   `lane-owners` = the four globs above + report + evidence). The hook is
   now active and enforced my commit. This is lane *setup*, not a workaround;
   flagging it because the task description assumed the hook was already
   enforcing.
2. **CHANGELOG.md entry blocked by ownership.** DoD wants a CHANGELOG entry
   under Unreleased, but `CHANGELOG.md` is outside this lane's globs and the
   hook refuses it. Orchestrator: add "POST /v2/basket/plan/ qty is optional
   and defaults to 1 when omitted (cjena-hr#842)" under Unreleased.
3. **Explicit-null message still leaks "NoneType"** (`"qty": null` →
   "must be an int, got NoneType"). The wording is pinned by
   `tests/test_basket_qty_40.py` (qty-validate-40 lane ownership). A
   human-readable reword is a small follow-up for whoever owns that test
   file; not done here to stay in-region.