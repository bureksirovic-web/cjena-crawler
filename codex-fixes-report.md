# codex-fixes lane report — issues #100 (P1+P2) and #107 (gate unblock)

- **Lane:** `codex-fixes` (worktree `/home/tomi/worktrees/cjena-crawler/codex-fixes`, branch `lane/codex-fixes`)
- **Repo:** `bureksirovic-web/cjena-crawler` (fork of senko/cijene-api, AGPL-3.0)
- **Base:** rebased onto `gh/main` = `24a35af` (includes town-filter PR #2) before lane-done
- **Date:** 2026-12-07 (Europe/Zagreb). DATA_DAY of the seeded test DB = 2026-12-06.
- **Verdict:** both #100 findings fixed with pass + falsification proofs; the three #107
  test fixes are applied and the full suite is green. No blockers.

Every number below is measured on this rig; none is invented. Proofs are saved under
`evidence/codex-fixes/`.

---

## 1. P1 — registration sequence grant (issue #100, finding 1)

**Finding (Codex, on merged cjena-crawler#1):** `service/db/reg.py:166` — a SERIAL insert
into `users` needs `USAGE` on `users_id_seq`. Production works today only because the grant
was applied by hand; a fresh deploy without it breaks registration.

**Fix:** `ops/provision-reg-role.sql` (new, idempotent). It checks `pg_roles` in a `DO` block
and grants `CONNECT`, `USAGE` on the schema, `INSERT`+`SELECT` on `users`, **and
`GRANT USAGE ON SEQUENCE public.users_id_seq TO cjena_reg;`** (line 46). Re-running it is a
no-op. `cjena_reg` keeps INSERT+SELECT on `users` only (no DELETE) — that privilege shape is
preserved deliberately (see §4 design note).

**Proof (pass):** `tests/test_codex_fixes.py` applies the upstream `service/db/psql.sql`
schema plus **only** this provision SQL to a fresh scratch DB, then runs a POST-style
`RegisterDatabase.insert_user` and reads the row back.
`evidence/codex-fixes/p1-passes-with-provision-sql.txt` → `2 passed in 2.97s`.

**Falsification (the grant is load-bearing):** with line 46 (`GRANT USAGE ON SEQUENCE`)
removed from `ops/provision-reg-role.sql`, the insert MUST fail. Measured directly:
`evidence/codex-fixes/p1-falsification-sequence-grant-removed.txt` →
`1 failed in 1.48s`, `asyncpg.exceptions.InsufficientPrivilegeError: permission denied for
sequence users_id_seq` (SQLSTATE **42501**). The same falsification is automated inside the
suite as the second test (`test_insert_fails_without_sequence_grant` strips the grant line
before applying it and asserts SQLSTATE 42501), so a future deletion of the grant line from
the SQL file fails CI in both directions. Removing the grant breaks registration; keeping it
fixes it. Both directions measured.

**CI availability gate:** the proof needs a local postgres (`sudo -u postgres`), which GitHub
runners do not have. Following the repo's established pattern (`tests/conftest.py`,
`tests/test_users_register.py`), a module-scoped autouse fixture probes postgres and SKIPs
when it is unreachable (visible skip count, never silent), and fails closed when
`CJENA_CODEXFIX_REQUIRE_DB=1` is set (rig proving commands always set it). Verified in all
three directions on 2026-12-07: rig + `REQUIRE=1` → `2 passed`; postgres unreachable →
`2 skipped`; postgres unreachable + `REQUIRE=1` → hard fail (2 errors). CI therefore skips
these two tests exactly like the other DB-backed tests, and the rig gate stays fail-closed.

**Tolerated pre-existing quirk (documented, not fixed):** on a truly fresh DB,
`service/db/psql.sql` emits `ERROR: function unaccent(unknown, text) does not exist` while
inlining `immutable_unaccent` — an upstream ordering artifact. The `users` table and
`users_id_seq` are created *before* that statement, so the provision + insert still work.
The test tolerates this by **exact** error-string match (not a blanket ignore), so a new or
different schema error still fails the test.

---

## 2. P2 — importer dedupe order (issue #100, finding 2)

**Finding (Codex, on merged cjena-crawler#1):** `service/db/import.py:186` — the
unchanged-row filter (#43) runs *before* the last-row-wins dedupe, so an input order `B` then
`A` over a stored `A` persists `B` (stale product metadata).

**Fix:** `service/db/import.py` now dedupes `products_data` **last-row-per-`product_id`-wins**
(lines 171–176) *before* the unchanged-row filter loop (lines 184–200). Order of operations
corrected; the filter logic itself is unchanged.

**Scope note (measured, per lead ruling):** this path is `add_many_chain_products` — the
`chain_products` write, already guarded by a `DO UPDATE` per #82. The fix is confined to the
`chain_products` dedupe; it does **not** touch the `products`-table EAN insert race (that is
a separate finding, filed as #112 in §3).

**Falsification (the reordering is load-bearing):**
`tests/service/db/test_import.py::test_stale_duplicate_row_does_not_overwrite_stored_row`
reproduces the `B`-then-`A`-over-stored-`A` case. Against the pre-fix ordering it fails with
`assert 2 == 1` (the stale row overwrites the stored row).
`evidence/codex-fixes/p2-falsification-prefix-fails.txt` → `1 failed, 5 passed in 0.06s`.
With the fix applied: `evidence/codex-fixes/p2-passes-with-fix.txt` → `6 passed in 0.04s`.
A second test, `test_duplicate_code_last_row_wins_is_written`, pins the last-row-wins
semantics directly. Both directions measured.

---

## 3. products-table EAN insert race — follow-up finding, filed not fixed

**What:** `service/db/psql.py:340-353` `add_ean` does a bare
`INSERT INTO products (ean) VALUES ($1) RETURNING id` against
`products.ean VARCHAR(50) UNIQUE NOT NULL` (`service/db/psql.sql:75`). Two importers writing
different chains concurrently that share an EAN collide → one gets
`UniqueViolationError` (`products_ean_key`). Callers: `service/db/import.py:215`,
`service/db/enrich.py:119`.

**Measured collisions (all three, plus a fourth):**
- `HANDOFF.md:224` — bipa: "products failed on `products_ean_key` UniqueViolation **racing pid
  1580546**".
- `HANDOFF.md` coverage-load status (~line 244) — "FAILED on `products_ean_key` races: **spar,
  bipa, plodine**. Now retrying spar+plodine SERIALLY." / "EAN race **reproduced 3x**
  (spar, bipa, plodine) → forwarded to codex-fixes as #100 P2 evidence; serial retry works
  around it; permanent fix is codex-fixes P2."
- `ops/scratch-db-ledger.md` (bipa-load lane) — "The `products_ean_key` UniqueViolation
  observed **4x across lanes** this night (bipa/spar/plodine/**dm** EANs)." (dm is the fourth,
  independently observed.)
- CSV measurement in `crawl-root/data/2026-12-06`: EAN `9062300131380`
  (KASICA PILETINA/RAJ/KRU.220 G HIPP) appears in **both** `plodine/products.csv` and
  `spar/products.csv`; EAN `4008600433750` (BILLY BOY PREZERVATIVI SENSUAL MIX 10/1) appears
  in **both** `bipa/products.csv` and `spar/products.csv`.
  *(Correction to the earlier note in the brief, which had the two EANs attributed to
  bipa/spar respectively: measured, `9062300131380` is plodine+spar and `4008600433750` is
  bipa+spar.)*

**Why not fixed here:** `service/db/psql.py` is not in any live lane's ownership globs
(`$gd/lane-owners`), so the codex-fixes lane cannot commit to it. The accepted workaround is
serial retry (coverage-load re-ran spar+plodine serially and succeeded).

**Filed:** `bureksirovic-web/cjena-hr#112` (label `finding`, severity S2), with a comment
adding the dm corroboration. Proposed fix: conflict-tolerant `add_ean`
(`ON CONFLICT (ean) DO UPDATE SET ean = EXCLUDED.ean RETURNING id`) plus a two-connection
concurrent-insert scratch test. Needs a lane that owns `service/db/psql.py`.

---

## 4. Gate unblock — issue #107 (three test fixes)

**Framing: these three fixes unblock `lane-done` for ALL crawler lanes, not just #100.**
`lane-check` runs the full pytest suite; two date bombs in `tests/test_v2_public.py` and one
stale-state test in `tests/test_users_register.py` fail on any run day after 2026-12-06, so
every lane's gate was red on the rig. This PR is the top repo-wide gate unblock.

### 4a. `test_freshness_from_fold_runs` (date bomb) — fixed
Old assertion `by_chain["lidl"]["stale_days"] == 0` only held on the seed day itself
(2026-12-06); on 2026-12-07 the endpoint correctly reports `stale_days = 1` and the test
failed `assert 0 == 1` (after rebase; `assert 1 == 0` pre-rebase wording). **Fix:** assert the
identity the endpoint actually defines — `stale_days == (today - latest_price_date).days` —
against lidl's **actual** `latest_price_date`, which is already validated against
`cjena.fold_runs` at line 488. Correct on any run day and with any folded day newer than the
seed. *Deviation from #107's proposal (derive from `max(price_date)`):* asserting the identity
against the endpoint's own validated field is equivalent in robustness and strictly stronger —
it checks the endpoint's arithmetic rather than recomputing it from a second query.

### 4b. `test_history_town_scope_matches_prices` (date bomb) — fixed
The history endpoint defaults `date_to` to `today`, and folded spans are open (`valid_to IS
NULL`), so on any later "today" the next ISO week leaks into the weekly rollup and the
`week_start` assertions stop holding. **Fix:** pin the window to the data day —
`params={"product": ean, "town": TOWN, "from": day, "to": day}` with `day = DATA_DAY`. The
window is then exactly the folded day on any run date; the weekly assertions are **unchanged,
not weakened**. *Deviation from #107's proposal (compute `week_start` from `current_date`):*
pinning the window keeps the existing assertions byte-for-byte and is simpler.

### 4c. `test_role_can_insert_into_users` (stale state) — fixed
The probe inserted a fixed `api_key` `'role-probe-key-<role>'` with no cleanup, so a second
run on a **reused** scratch DB violated `users_api_key_key`. **Fix (lead-approved deviation):**
append `os.urandom(8).hex()` to the key so each run inserts a unique key.

**Design note (why urandom, not cleanup/ON CONFLICT):** `cjena_reg` has **INSERT+SELECT only,
no DELETE** on `users`, so post-test cleanup is impossible (a `DELETE` would 42501). `ON
CONFLICT DO NOTHING` would weaken the proof (a conflicting insert proves nothing). A unique
key per run proves a **fresh** INSERT every time and is idempotent against a reused DB. Rows
accumulate in the scratch DB — acceptable for a disposable test DB.

**Idempotency re-verified now (2026-12-07, measured):** run twice back-to-back against the
**current dirty** `cjena_register_test` (which already held 6 legacy fixed-key rows): both
`1 passed`. The two new rows carry unique hex keys
(`role-probe-key-cjena_reg-f62ca00ecdba7820`, `...-e23cd8f6a33c3937`); probe-row count went
6→8 with 3 distinct api_keys (6 legacy sharing 1 key + 2 new unique). Passing against a DB
that already contains colliding legacy rows is a stronger proof than a fresh DB.

---

## 5. Measured baselines (no invented numbers)

| state | suite result |
|---|---|
| base `5b8c829` (= gh/main at the time), before fixes | `3 failed, 319 passed` (3rd failure = leftover register row from a prior run — the stale-state bug) |
| after the three fixes, pre-rebase | `322 passed` |
| after rebase onto `24a35af` (town-filter PR #2 merged), full suite | `329 passed, 1 skipped` |
| `lane-check` gate command, measured 2026-12-07 00:58 (3 deselects) | `326 passed, 1 skipped, 3 deselected` |

The rebase added 8 tests (town-filter PR #2), one of which is the documented intentional skip
(§6), so 322 → 330 total.

---

## 6. Intentional skip — recorded, not "fixed"

The single skip in the full suite is `tests/test_town_filter.py`'s own **documented,
intentional** skip (not this lane's, not accidental): the test DB has no varazdin-mapped
stores with `earth_point` (measured 0 of 2396 stores with lat/lon), so the radius proof is
skipped and the test says "rerun with TEST_DB=cjena for the live-DB radius proof". Recorded
here per the zero-accidental-skips rule; the town-filter files are **not** owned by this lane,
so it is not modified.

---

## 7. `lane-check` deselects — kept, with a post-merge removal plan

`lane-check` (shared infra in `fork/.git`, common to every lane worktree) currently
deselects exactly the **three** #107 tests this PR fixes (verified by reading the file and
by running it: `326 passed, 1 skipped, 3 deselected`, 2026-12-07 00:58). An earlier fourth
deselect (`test_v1_still_requires_auth`) was removed from the shared file at 00:52 — that
test is a pure auth check with no date dependency and passes in the full suite, so its
deselect was stale; it now runs un-deselected at the gate and is green.

- The three remaining deselects are **kept as-is**: every other lane worktree still has the
  unfixed tests until this PR merges and they rebase onto main, so removing the deselects
  now would break their gates. My gate is stricter than strictly necessary, which is the
  safe direction.
- `lane-check` is shared infrastructure, so this lane does **not** edit it. **Post-merge plan
  (for the lane/lead owning `lane-check`):** once this PR is merged and the other lanes
  rebase, remove all three deselects — the three #107 tests are fixed here and green.

---

## 8. Coordination with basket-endpoint (lead ruling b)

Per the lead's ruling, the three #107 fixes are applied in this PR and `basket-endpoint` was
messaged to rebase onto `lane/codex-fixes` after the push.

- **Message sent:** 2026-12-07 ~00:50 CET via `send_message` to `basket-endpoint` (delivery
  confirmed). It states the push happens via `lane-done` within minutes and asks basket-endpoint
  to rebase onto `origin/lane/codex-fixes` once it lands, and to reply with its outcome.
- **Outcome at report time:** no reply yet (basket-endpoint is still running). The rebase is on
  their side post-push; my diff touches only the two test files plus `import.py` and the
  provision SQL, so no conflicts are expected. This outcome is recorded here either way, per
  the ruling; the final report to the lead will restate it.

---

## 9. Checks — all green (measured)

- `uv run --frozen ruff check` → clean.
- `uv run --frozen ruff format --check --diff` → `92 files already formatted`.
- `uv run --frozen ty check` → `All checks passed!`.
- Full suite `uv run pytest` → `329 passed, 1 skipped` (the skip is §6, intentional).
- `lane-check` gate command → `326 passed, 1 skipped, 3 deselected` (green; measured
  2026-12-07 00:58 — the shared file's stale 4th deselect was removed at 00:52).
- CI (`.github/workflows/ci.yml`) runs the same ruff/format/ty/pytest set; expected green.

---

## 10. Files changed / ownership

Committed (all within `$gd/lane-owners`):
- `service/db/import.py` — P2 dedupe reorder.
- `tests/service/db/test_import.py` — two regression tests (P2).
- `ops/provision-reg-role.sql` — new, P1 idempotent provision SQL.
- `tests/test_codex_fixes.py` — new, P1 pass + falsification proofs.
- `tests/test_v2_public.py` — two #107 date-bomb fixes.
- `tests/test_users_register.py` — #107 idempotency fix.
- `evidence/codex-fixes/*` — four proof transcripts.
- `codex-fixes-report.md` — this file.

**Not touched (ownership respected):**
- `service/db/psql.py` — not lane-owned; products race filed as #112 instead (§3).
- `uv.lock` — owned by the dep-bump lane; verified clean/untouched.
- `lane-check` — shared infra; deselects kept, removal planned post-merge (§7).
- `HANDOFF.md` — the lead's file; communicated via `send_message`, not edited.
- town-filter files (`service/routers/v2.py`, `tests/test_town_filter.py`) — not owned; the
  intentional skip is recorded, not modified (§6).

**No credentials/DSNs in any committed file.** `cjena_reg`'s password is read from
`/etc/cjena/reg-db-password.cred` via `sudo -n systemd-creds decrypt` into the test process's
environment only; never written to a file, never quoted in an assertion.

---

## 11. Scratch-DB ledger

Scratch DBs for the P1 proofs are recorded in
`ops/scratch-db-ledger.md` (job repo), committed as job-repo commit `6225dfd`:
- `cjena_codexfix_p1_test` and `cjena_codexfix_p1_noseq_test` — transient, created and dropped
  by `tests/test_codex_fixes.py` teardown.
- `cjena_probe_scratch_test` — capability probe only; **dropped 2026-12-07 00:40 CET**,
  `pg_database` confirms 0 rows (was 7,593 kB).

---

## 12. Rollback

Single merge commit on `cjena-crawler` main. Rollback:
`git revert -m 1 <merge-sha>` (or reset main to `24a35af`). No live-`cjena` writes by this
lane; all changes are test/provision-SQL/import-order, revert-safe.