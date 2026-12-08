# uvlock-587 report — restore exclude-newer supply-chain hardening (cjena-hr#587)

**Lane:** `uvlock-587` (branch `lane/uvlock-587`) · **Date:** 2026-12-08 · **Repo:** bureksirovic-web/cjena-crawler (gh remote) · **uv:** 0.13.4

## Verdict

**DONE.** The `[options]` hardening PR #115's rev-5 re-lock dropped is restored — but in its
**durable form**, not the frozen absolute timestamp. Measured: the frozen
`2026-09-22T15:26:23.358302462Z` value alone downgrades 31 packages below their #95
advisory floors and reintroduces **65 vulnerabilities in 6 packages** (pip-audit); the
rolling `P7D` span produces **7 patch-level downgrades**, all above advisory floors, and
pip-audit stays at **0 findings**. Full suite: 1460 passed / 7 skipped — identical to the
pre-change baseline.

## What was lost and why

- The pre-#115 lock (896ce7f, rev 3) carried:
  `[options] exclude-newer = "2026-09-22T15:26:23.358302462Z"` + `exclude-newer-span = "P7D"`.
- The crawler's rev-5 re-lock (039e826, dep-bump #95/#7) dropped it; cjena-hr's PR #115
  mirrored that lock byte-identically into fork/uv.lock, inheriting the loss.
- Root cause (measured): `exclude-newer` was env-var-driven at the original lock time and
  never persisted in pyproject.toml; uv auto-removes the lock's `[options]` on any re-lock
  without config ("Resolving despite existing lockfile due to removal of global exclude
  newer"). The dep-bump lane documented the removal as deliberate at the time (all its
  advisory targets were newer than the then-cutoff).

## The fix (pyproject.toml `[tool.uv]`)

```toml
exclude-newer = { timestamp = "2026-09-22T15:26:23.358302462Z", span = "P7D" }
```

Both original 896ce7f values are preserved in the config; the `span = "P7D"` is what makes
the hardening survive future re-locks. uv serializes this into the lock as:

```toml
[options]
exclude-newer = "0001-01-01T00:00:00Z" # backwards-compat placeholder
exclude-newer-span = "P7D"
```

### Why the rolling span and not the frozen timestamp (measured, not assumed)

The original hardening **was** a rolling window: f1b75d4 (the commit that introduced it,
2026-05-07T08:46Z) has lock cutoff 2026-04-30T08:43:49Z = commit time − 7d. The absolute
timestamp was a derived artifact of lock time; the `P7D` span is the durable policy.

Empirical comparison (scratch dirs, uv 0.13.4, evidence in `evidence/uvlock-587/`):

| form | package churn | pip-audit |
|---|---|---|
| frozen timestamp only | **31 downgrades**, incl. starlette 1.10.0→1.6.0, virtualenv 21.16.0→**21.9.1** (< floor 21.14.10), certifi→2026.7.22 (< floor 2026.10.18), dnspython→2.8.0 (< floor 2.9.2), soupsieve→2.9.2 (< floor 4.0.0), filelock→3.32.7 (< floor 4.3.0) | **65 vulns / 6 pkgs** (filelock 40, virtualenv 16, soupsieve 4, dnspython 2, certifi 2, msgpack 1) — FAILS the 0-findings bar |
| rolling `P7D` span (chosen) | **7 patch-level downgrades**, all ≥ advisory floors | **0 findings** (rc=0, `--strict`) — PASSES |

Five of #95's advisory floors (certifi 2026.10.18, dnspython 2.9.2, soupsieve 4.0.0,
filelock 4.3.0, virtualenv 21.14.10) were themselves published **after** the 2026-09-22
cutoff (PyPI upload dates measured), so the frozen cutoff is unsatisfiable alongside the
advisory fixes — the same conflict the dep-bump lane hit.

## Version-churn assessment (intended cooling-off effect)

Old vs new uv.lock: 91 package entries both sides, **no adds/removes, exactly 7 changes —
all downgrades** (the cooling-off effect, as intended):

| package | old | new | #95 advisory floor | still ≥ floor |
|---|---|---|---|---|
| fastapi-cloud-cli | 0.29.0 | 0.28.1 | — | n/a |
| filelock | 4.3.3 | 4.3.2 | 4.3.0 | ✅ |
| idna | 3.21 | 3.20 | 3.15 | ✅ |
| pydantic-settings | 2.16.4 | 2.16.3 | — | n/a |
| python-discovery | 1.9.10 | 1.9.9 | — | n/a |
| soupsieve | 4.1.4 | 4.1.3 | 4.0.0 | ✅ |
| virtualenv | 21.16.0 | 21.15.14 | 21.14.10 | ✅ |

Security-critical packages **untouched**: fastapi 0.136.3, starlette 1.10.0, pydantic
(2.11.4/2.14.4 dual entries), httpx 0.28.1, asyncpg 0.30.0, lxml 6.2.1 — all published
before the rolling cutoff (now−7d = 2026-12-01T02:55Z at lock time).

## Verification (all four task criteria)

1. **Config restored** — pyproject.toml `[tool.uv]` carries the original 896ce7f values
   (`timestamp` + `span`); regenerated lock carries `[options]` with `exclude-newer-span = "P7D"`.
2. **Test suite** — full suite against the new lock, DB-backed, fail-closed flags:
   **1460 passed, 7 skipped** in 17m36s — byte-identical result to the pre-change baseline
   (1460 passed / 7 skipped run on the old lock before this change). Zero regressions.
3. **pip-audit** — CI method (`uv export --frozen --no-emit-project` → 90 pinned
   requirements → `uvx pip-audit==2.10.1 --strict`): **rc=0, "No known vulnerabilities
   found"**. (Export contains 85 unique package names; 5 have dual Python-version entries.
   The issue's "65 deps" figure is approximate; measured counts are in the evidence.)
4. **Data honesty** — no forced lock: the frozen-timestamp alternative was measured,
   rejected on evidence (65 vulns), and the rolling-span restoration kept every advisory
   floor and the green suite.

## Follow-up (NOT done here, per task scope)

- cjena-hr `fork/uv.lock` must re-mirror this crawler lock byte-identically (the #115
  mirror invariant), and `.github/fork-audit-package-set.txt` regenerated there if the
  exported set changed (it did: 7 version changes). That is a separate cjena-hr lane.
- Future re-locks in this repo keep the hardening automatically (config-persisted); no
  `UV_EXCLUDE_NEWER` env var needed.

## Rollback

`git revert` of this lane's single commit on the fork (restores old uv.lock +
pyproject.toml), or in cjena-hr restore the previous `fork/uv.lock`. No DB or service
state was changed.

## Evidence

- `evidence/uvlock-587/version-churn.txt` — old-vs-new package version comparison.
- `evidence/uvlock-587/lock-options.txt` — restored `[options]` block + config line.
- `evidence/uvlock-587/frozen-timestamp-alternative.txt` — the rejected alternative and
  its 65-vulnerability pip-audit output (full audit log included).