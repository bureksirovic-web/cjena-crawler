# Consent-634 lane report — cjena-hr#634 (consent half of #608)

Lane: `consent-634`, worktree `/home/tomi/worktrees/cjena-crawler/consent-634`,
branch `lane/consent-634`. Date of work: 2026-12-08. MEDIUM effort,
after-demo batch (freeze window 06:00 CET).

## Verdict

DONE. `POST /v2/users/` accepts an optional `consent` field and persists it:
an explicit `true` is stored as `consent=true` with a server-side
`consent_at` timestamp; `false` and absent both persist as NULL
("consent not recorded") — no fabricated values. Existing rows are untouched
(nullable columns, no default). Tests: **10 passed** in
`tests/test_consent_634.py`; register-path regression suite (67 tests incl.
`test_register_contacts.py`, `test_users_register.py`) **passed**; full repo
suite **1468 passed, 7 skipped, exit 0**; ruff check + `ruff format --check`
+ `ty check` all green. Falsification confirmed: with the fix stashed, 6 of
the 10 new tests fail.

## What was wrong (issue #634)

#608's consent half was unfixed: the registration consent checkbox sent by
`web/app/registracija/submit-registration.ts` was dropped server-side —
`service/routers/users.py` had no `consent`/`consent_at` field. GDPR Art. 7
requires provable consent, so recording absence honestly (NULL) is correct;
fabricating `false`/`true` for rows that never gave one is not.

## What this lane did

1. **Router** (`service/routers/users.py`): `RegisterRequest.consent:
   bool | None = None`; `RegisterResponse` gains `consent` (echoed AS
   STORED: `True` only when an explicit true was persisted, else `None` —
   never a fabricated false) and `consent_stored` (honest persistence flag,
   same shape as #68's `contacts_stored`). Log line carries the consent
   boolean flag only (PII discipline: lengths/flags, never values).
2. **DB layer** (`service/db/reg.py`): `insert_user(..., consent=None)`.
   Only `consent is True` reaches SQL; then `consent=true` + `consent_at =
   datetime.now(timezone.utc)` (server-side timestamp — the moment of
   registration, not client-supplied). False/None → columns omitted →
   NULL. Pre-migration degradation follows the #68 contact-column pattern
   exactly: information_schema probe, cached only when True, row still
   created, consent dropped with ONE warning naming the migration doc,
   never a 500, never half-stored. INSERT-only surface unchanged
   (`{connect, close, insert_user}`); all values parameterised; column list
   built from fixed literals in this module.
3. **Migration** (`service/db/psql.sql`): the repo's established pattern —
   additive, idempotent `ALTER TABLE users ADD COLUMN IF NOT EXISTS consent
   BOOLEAN, ADD COLUMN IF NOT EXISTS consent_at TIMESTAMPTZ;` — both
   NULLABLE with NO default, so existing rows stay NULL (no backfill, no
   fabricated values). Rollback documented in-file: `ALTER TABLE users DROP
   COLUMN consent, DROP COLUMN consent_at;`. Applied to the local scratch
   DBs (`cjena_register_test`, `cjena_api_test`, `cjena`) as postgres; CI
   applies `psql.sql` on every run (`.github/workflows/ci.yml`), so no
   separate migration runner was invented.
4. **Tests** (`tests/test_consent_634.py`, 10 tests): (a) consent=true
   persists with consent_at set and inside a now-window; consent+contacts
   combined; (b) consent=false → NULL/NULL (never fabricated), consent
   absent → NULL/NULL, explicit null → NULL/NULL; (c) migration columns are
   nullable with NO default (information_schema assertion) and no stored
   consent lacks its timestamp; plus degradation (fake pool, missing
   columns → drop + warning, no error), PII-in-logs, insert-only surface.
   `tests/test_register_contacts.py::test_response_contract_keys` updated
   for the two additive response keys (owned glob granted by orchestrator).
5. **Ownership metadata**: the lane-owners file listed
   `fork/service/routers/users.py` / `fork/service/routers/reg.py` (job-dir
   relative), which never match repo-relative staged paths under the
   pre-commit hook; appended the repo-relative equivalents
   (`service/routers/users.py`, `service/db/reg.py`). Worktree metadata
   only, no product-code scope change.

## Data honesty (GDPR Art. 7)

- Only an explicit `true` is stored; `false`/absent → NULL ("not recorded").
- No backfill: the 9,594 pre-existing rows in `cjena_register_test` keep
  NULL consent (verified: `count(consent)=0` immediately after migration;
  the 9 rows with consent in the evidence file are the ones this lane's own
  tests inserted with consent=true).
- `consent_at` is server-generated at insert time — provable when, not just
  whether.
- Response echoes the state AS STORED (`consent: None` when not recorded),
  and `consent_stored=False` tells the client when a pre-migration schema
  dropped a consent instead of silently losing it.

## Acceptance criteria → proving commands

1. consent=true persists with consent_at — `CJENA_REQUIRE_REG_DB=1
   CJENA_REQUIRE_V2_DB=1 uv run pytest tests/test_consent_634.py -q` →
   10 passed (evidence: `evidence/consent-634/pytest-consent-634.txt`).
2. false/absent → NULL, not fabricated — same run; DB-level assertion in
   `test_consent_false_persists_as_null` / `test_consent_absent_persists_as_null`.
3. Existing rows unaffected — `test_migration_columns_have_no_default`
   (nullable, no default) + `test_existing_rows_keep_null_consent`;
   evidence: `evidence/consent-634/schema-after-migration.txt` (columns
   nullable, no default; 9,594 rows, 0 with consent backfilled).
4. No regression — register-path suite 67 passed
   (`evidence/consent-634/pytest-register-tests.txt`); full suite 1468
   passed / 7 skipped exit 0 (`evidence/consent-634/pytest-full.txt`);
   ruff + ty green (`evidence/consent-634/ruff.txt`).
5. Tests fail on regression — `git stash` of the fix → 6 failed / 4 passed
   (observed during this lane; the 4 that pass are pure-helper/surface tests).

## Out of scope (not touched)

`web/` files (the checkbox already sends `consent`; server now honours it),
other routers, `service/main.py`, CI config.

## Rollback

`git revert` the single commit, or on a live DB:
`ALTER TABLE users DROP COLUMN consent, DROP COLUMN consent_at;` (documented
in `service/db/psql.sql`). Endpoints keep working pre-migration: consent is
dropped with a warning, registrations never fail.