# Lane report — rate-limit-422-132

Issue: bureksirovic-web/cjena-crawler#132 (S2, security, debt) —
"Registration 422s consume the 5/hour per-IP budget (rate limiter runs
before body validation)". **This issue is now CLOSED** (the code fix
landed via PR #139 — see "Mid-flight development" below).

## What this PR is

A **test-only** PR. It adds the CI-run regression test that the merged
code fix (#139) does not have. It does NOT re-touch `service/routers/users.py`
— that file already carries the fix on main.

## cr#83 coverage check (done FIRST, per brief)

`gh pr diff 83 -R bureksirovic-web/cjena-crawler` — cr#83 ("Harden
public API registration", OPEN, Codex) does NOT cover this issue:

- Its users.py change ADDS a dedicated registration limiter
  (`_registration_limiter`, 5/hour) but still wires it as a route
  dependency: `dependencies=[Depends(enforce_registration_rate_limit)]`.
  FastAPI resolves route dependencies BEFORE body validation, so
  malformed POSTs (422) still consume the budget there.
- The diff contains ZERO occurrences of "422", "validation" or
  "malformed" — no 422-free-budget handling anywhere.
- Issue #132 was itself found ON cr#83's head by probe: 5x
  `{"name":""}` -> `[422,422,422,422,422]` then 429 on the 6th.

So cr#83 does not fix it; the lane proceeded.

## Mid-flight development (why this PR is test-only)

While this lane was implementing the fix, a PARALLEL lane (`reg422-132`,
PR #139) merged the **identical code fix** into the fork's main at
2026-12-08 11:33 (commit c2fa765, "Registration 422s no longer consume
the per-IP rate-limit budget ... (#139)"). That merge:

- moved `enforce_rate_limit` out of the router `dependencies=[...]` and
  into the handler, after every 422-raising check and before the DB path
  (`service/routers/users.py`: `register_user(request: Request, ...)`,
  `await enforce_rate_limit(request)` after `_validate_phone`);
- closed issue #132.

Re-submitting the same `users.py` change would duplicate #139, so this
lane dropped its `users.py` edit and rebased onto main. The remaining,
non-duplicative gap is a **regression test that actually runs in CI**.

## The gap #139 leaves

#139's regression test lives under `evidence/reg422-132/` — it is NOT
collected by pytest (`testpaths = ["tests"]`) and needs a per-run
scratch registration DB (`CJENA_REQUIRE_DB=1`). So on a plain
`pytest -q -o addopts=` run — and in CI's default collection — the
#132 ordering regression is NOT exercised. `git grep` over main confirms
no `tests/` file covers the 422-vs-limiter ordering.

## This PR's contribution (tests/test_register_422_budget_132.py)

A HERMETIC regression test — no registration DB required (the DB path is
stubbed; the unit under test is the limiter-vs-validation ORDERING, which
happens before any DB I/O). It runs green in every environment (no
availability skip) and is collected by pytest/CI. It pins both halves of
the #132 semantics:

1. `test_malformed_registrations_do_not_consume_budget` — the issue's
   exact probe: 5x `{"name":""}` -> `[422]*5`, then a 6th VALID
   registration -> asserts 201 (not 429). 422s are free.
2. `test_valid_registrations_still_consume_budget` — 5 valid ->
   `[201]*5`, then a 6th valid -> asserts 429 + Retry-After. The budget
   is still enforced for valid requests (guards against over-correction,
   e.g. dropping the limiter entirely).

It installs a fresh `SlidingWindowRateLimiter(max_requests=5)` as
`service.routers.v2._limiter` (the module global `enforce_rate_limit`
reads at call time), saved/restored around each test, so no other test's
hits leak in.

## Falsification

Reverting `service/routers/users.py` to its PRE-fix state (the
dependency-based limiter, i.e. main before #139) and running the new
test: `1 failed, 1 passed` — the core regression test fails exactly as
the issue describes (6th valid -> 429). With the fix in place (current
main): `2 passed`. Evidence:
`evidence/rate-limit-422-132/pytest-falsification-nofix.txt`,
`evidence/rate-limit-422-132/pytest-fix.txt`.

## Project checks

- `uv run --frozen ruff check` -> "All checks passed!"
  (`evidence/rate-limit-422-132/ruff-check.txt`)
- `uv run --frozen ruff format --check` -> "244 files already formatted"
  (`evidence/rate-limit-422-132/ruff-format-check.txt`)
- `uv run --frozen pytest -q -o addopts=` -> "1562 passed, 7 skipped,
  17 warnings in 972.69s (0:16:12)", exit 0
  (`evidence/rate-limit-422-132/pytest-full.txt`). The 7 skips are the
  pre-existing DB-availability skips; the two new tests are hermetic and
  ran (no skip).

## Interaction with cr#83 (for the merge owner)

cr#83 is OPEN and rewrites the same region of `service/routers/users.py`
(dedicated 5/hour registration limiter, generic 503s). Whichever of
cr#83 / main lands, the #132 ordering fix must stay INSIDE the handler
(after all 422-raising checks). This PR's test pins that semantics and
can be re-pointed at cr#83's `_registration_limiter` if cr#83 merges.

## Rollback

`git revert` the single commit on `lane/rate-limit-422-132` (one test
file + report/evidence). No product code, schema, config or deployment
change.