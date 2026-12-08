# reg422-132 report — registration 422s no longer consume the rate-limit budget

Issue: bureksirovic-web/cjena-crawler#132 (debt, S2, security)
Lane: reg422-132, worktree /home/tomi/worktrees/cjena-crawler/reg422-132, branch lane/reg422-132
Date: 2026-12-08

## Bug

The registration rate limiter was a route dependency (`dependencies=[Depends(enforce_rate_limit)]`
on the users router, service/routers/users.py) evaluated BEFORE body validation. Malformed
registration POSTs (HTTP 422) therefore consumed the per-IP registration budget. Probe from the
issue: 5x `{"name":""}` -> `[422,422,422,422,422]` then 429 on the 6th attempt. Impact under the
public topology (#628): 5 typo'd submissions (or a cheap attacker probe) lock a shared CGNAT/office
IP out of registration for up to an hour.

## Fix (minimal, surgical)

service/routers/users.py only (no limiter redesign, service/ratelimit.py untouched):

1. Removed the router-level `dependencies=[Depends(enforce_rate_limit)]`.
2. Added `request: Request` to `register_user` and call `await enforce_rate_limit(request)`
   INSIDE the handler, after every 422-raising validation check (pydantic bounds, blank-after-strip
   name, email/phone validators) and before the DB path.

Result: a request that fails body validation (422) does NOT increment the per-IP counter; a request
that passes validation and reaches the DB does. The same v2 limiter instance is reused (#67 posture
kept); `enforce_rate_limit` still raises 429 with Retry-After.

### Coordination with cr#83 (codex/j2-api-security, OPEN)

cr#83 also edits service/routers/users.py and service/ratelimit.py. Its diff (read via
`gh pr diff 83 --patch`) does NOT reorder the limiter: it keeps the route-level dependency pattern
and adds a dedicated `_registration_limiter` (5/hour, `preserve_active_keys=True`) behind
`enforce_registration_rate_limit`. This lane's change is therefore complementary, not duplicate:

- Conflict surface: the `dependencies=[...]` line on the users router and the `register_user`
  signature. On merge, cr#83's dedicated registration limiter should be enforced the same way —
  called inside the handler after validation (i.e. `await enforce_registration_rate_limit(request)`
  in the same position as this fix's `await enforce_rate_limit(request)`), not as a route
  dependency. This PR's body notes that for the merge.
- cr#83's ratelimit.py changes (OrderedDict eviction, preserve_active_keys) are untouched by this
  lane; no edit to service/ratelimit.py was needed.
- Noted in the PR body.

## Acceptance / proof

### 1. Regression test (per-run scratch DB, CJENA_REQUIRE_DB=1)

Test file: evidence/reg422-132/test_register_422_budget_132.py (lane owns evidence/reg422-132/*;
tests/ is not in this lane's owned globs, so the test lives under evidence/ and is run by explicit
path). It provisions a per-run scratch DB + private role via tests/_db_provision.py (issue #193
pattern; local PG 18.6 at /run/postgresql:5432 via sudo -u postgres; live cjena DB never touched)
and asserts:

- test_malformed_422s_do_not_consume_budget: 6 malformed bodies (including the issue's probe
  `{"name": ""}`, whitespace-only name, missing field, over-length name, bad email, short phone)
  all answer 422 against a budget of 5, then a valid registration returns 201 AND inserts a row
  (verified by row count via the provisioning superuser).
- test_valid_registrations_consume_budget: 5 valid POSTs -> [201]*5, 6th -> 429 with Retry-After.
- test_malformed_then_valid_then_exhaust: the issue's exact probe (5x `{"name":""}` -> [422]*5),
  then a valid registration succeeds (bug answer was 429 on the 6th attempt), then the budget is
  exhausted by valid submissions and the 6th valid attempt 429s.

Proving command:

    cd /home/tomi/worktrees/cjena-crawler/reg422-132 && CJENA_REQUIRE_DB=1 uv run --frozen pytest \
        evidence/reg422-132/test_register_422_budget_132.py -q

Result WITH fix: `3 passed` (evidence/reg422-132/pytest-fix.txt).
Falsification WITHOUT fix (git stash of users.py): `2 failed, 1 passed` — the two budget tests
fail, the valid-consumption test still passes (evidence/reg422-132/pytest-nofix.txt).

### 2. Existing registration/ratelimit tests still pass

    CJENA_REQUIRE_DB=1 CJENA_REQUIRE_V2_DB=1 CJENA_REQUIRE_REG_DB=1 uv run --frozen pytest \
        tests/test_users_register.py tests/test_register_contacts.py tests/test_consent_634.py \
        tests/test_ratelimit_logging.py tests/test_threat_controls.py -q

Result: `80 passed` (evidence/reg422-132/pytest-existing.txt). Includes
test_rate_limit_429_fires (valid POSTs still consume the budget and 429 with Retry-After) and the
v2 429/Retry-After threat-control tests.

### 3. ruff clean

    uv run --frozen ruff check   ->  All checks passed!  (evidence/reg422-132/ruff.txt)

### Full suite

Full-suite runs (lane-check equivalent, `pytest -q -o addopts=` with CJENA_REQUIRE_*_DB=1):
- Run 1: 1495 passed, 2 failed, 7 skipped (14:31). The 2 failures are
  tests/crawler/store/test_babycenter.py::test_import_into_scratch_db and
  tests/crawler/store/test_europa92.py::test_import_into_scratch_db — heavy scratch-DB import
  proofs sensitive to machine load, exercising the crawler importer path untouched by this diff
  (service/routers/users.py only). Both passed on isolated rerun (`2 passed in 927.36s`,
  evidence/reg422-132/pytest-crawler-rerun.txt).
- Run 2 (after the fix, full suite): **1497 passed, 7 skipped, 0 failed** (19:32),
  evidence/reg422-132/pytest-full.txt.

## Files changed

- service/routers/users.py (owned) — the fix.
- evidence/reg422-132/test_register_422_budget_132.py (owned glob) — regression test.
- evidence/reg422-132/*.txt — evidence captures.
- reg422-132-report.md (owned) — this report.

No other file committed (pre-commit hook enforces owned globs; it was not bypassed).

## Rollback

`git revert` of the two commits on this branch (3b77874 the fix, 6e1ab24 the formatting-only
follow-up CI required — the CI build runs `ruff format --check`, the lane-check only `ruff check`)
restores the route-dependency limiter.

PR: https://github.com/bureksirovic-web/cjena-crawler/pull/139 (coordination note with cr#83 in
the PR body). CI on head 82b1566: GREEN (build 2m59s, gitleaks, pip-audit). PR #139 merged as
c2fa765. The duplicate PR #142 (opened by lane-done's second run while its local check was still
running and #139 had already merged) was closed with a comment; its head content is identical to
what #139 merged (verified: empty diff of the owned paths against gh/main).