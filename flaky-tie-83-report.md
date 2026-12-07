# flaky-tie-83 report — test_reference_price_exposed flakiness (cjena-hr#83)

Lane: `flaky-tie-83`, branch `lane/flaky-tie-83`, worktree
`/home/tomi/worktrees/cjena-crawler/flaky-tie-83`.

## Verdict

FIXED, test-only. No service/ changes needed — not BLOCKED.

## Root cause (recap of issue #83, re-measured live in this lane)

The `seeded` fixture picked its anchor EAN with
`... WHERE c.code = 'lidl' AND p.anchor_price IS NOT NULL GROUP BY pr.ean
ORDER BY count(*) DESC LIMIT 1` — an arbitrary Postgres tie-break. On current
`cjena_api_test` data the tie is far larger than the issue's 5-way: **~380 EANs
tied at count=63**, and at least one tied EAN (`11210000018`) carries 636
undated anchor rows on non-lidl chains (konzum/ntl/studenac). When the tie
picks such an EAN, the endpoint correctly returns `reference_price_date:
null` for those chains and the test fails.

Note: part of the fix (the fixture `NOT EXISTS` undated-anchor filter +
deterministic `ORDER BY count(*) DESC, pr.ean`) was already merged to gh/main
in 5b8c829 (crawler-ci-green lane, PR cjena-crawler#1). This lane verified it
and hardened the test assertion itself so a future data-side change that
reintroduces ties cannot make the test flip again.

## Fix (this lane's change, tests/test_v2_public.py only)

`test_reference_price_exposed` previously compared the API value against ONE
arbitrary row (`ORDER BY p.anchor_price_date DESC LIMIT 1`) — itself a tie
hazard: several anchor rows can share the newest `anchor_price_date` with
different prices, and both the endpoint (`max` over unordered rows) and that
query pick arbitrarily among them. Now it asserts against the **tie set**:

```python
for ch in anchored:
    rows = dbq(  # all anchor rows for this ean+chain, no LIMIT
        """SELECT p.anchor_price, p.anchor_price_date FROM public.prices p
           JOIN public.chain_products cp ON cp.id = p.chain_product_id
           JOIN public.products pr ON pr.id = cp.product_id
           JOIN public.chains c ON c.id = cp.chain_id
           WHERE pr.ean = $1 AND c.code = $2 AND p.anchor_price IS NOT NULL""",
        ean, ch["chain"])
    assert rows, "anchor rows vanished between discovery and assertion"
    newest = max(r["anchor_price_date"] for r in rows)
    assert ch["reference_price_date"] == newest.isoformat()
    tie_set = {float(r["anchor_price"]) for r in rows if r["anchor_price_date"] == newest}
    assert float(ch["reference_price"]) in tie_set
```

## Acceptance criteria

### 1. 10x loop passes post-fix — PASS

```
$ CJENA_REQUIRE_V2_DB=1  # 10 sequential pytest runs of the single test
evidence/flaky-tie-83/loop.log  →  result: 10/10 passed
```

Re-run after the second `git merge --ff-only gh/main` (base df0cb8b): still
10/10.

### 2. Pre-fix flake reproduced — YES (3/3 FAIL)

Fixture query temporarily reverted to the original pre-fix form; 3/3 runs
failed, each picking EAN `11210000018` via the arbitrary tie-break and failing
at `assert ch["reference_price_date"] is not None`. On today's data the
pre-fix test fails *deterministically* (Postgres currently resolves the tie
the same way every run); the issue measured intermittent green/red flips on
2026-12-06 — same failure mode, same root cause.

```
$ cat evidence/flaky-tie-83/prefix-flake.log   # run 1-3: FAIL, anchor_ean 11210000018
```

### 3. Test still asserts the reference-price property — YES

The assertion above (quoted in "Fix") is unchanged in strength: every chain
exposing `reference_price` must also expose `reference_price_date`, and both
must match the DB's newest anchor (date equality; price membership in the
tie set of DB prices at that date). Not a tautology — proved by mutation:

```
$ # mutate: assert float(ch["reference_price"]) + 0.01 in tie_set
1 failed   # endpoint price 1c off the DB tie set → FAIL
$ # revert to real assertion
1 passed
evidence/flaky-tie-83/falsification.log
```

### 4. Full suite green; ruff + ty clean; diff confined to owned files — YES

```
$ CJENA_REQUIRE_V2_DB=1 uv run --frozen pytest -q
684 passed, 5 skipped, 17 warnings in 51.35s      # post-merge base df0cb8b
$ uv run --frozen ruff check tests/test_v2_public.py     → All checks passed!
$ uv run --frozen ruff format --check tests/test_v2_public.py → 1 file already formatted
$ uv run --frozen ty check tests/test_v2_public.py       → All checks passed!
$ git diff --stat
 tests/test_v2_public.py | 44 ++++++++++++++++++++++++++-----------------  (only the one test)
$ git status --short   → M tests/test_v2_public.py; ?? evidence/flaky-tie-83/; ?? flaky-tie-83-report.md
```

Full-suite log: `evidence/flaky-tie-83/full-suite.log` (684 passed at the
final base df0cb8b; the intermediate merge base 3435290 also ran green with
656 passed, before the #26/#24/#226 merge added new tests).

## Concurrency notes

- `git merge --ff-only gh/main` ran twice (to 3435290, then to df0cb8b, which
  brought combo-mapping #26, #193 race fix #24, search-recall #226, add-EAN
  race #112). No collision with `tests/test_v2_public.py`; full suite re-run
  green after each merge.
- No `:8123` restart. DB access read-only via `cjena_ro` cred decrypt; the
  #193 provisioning race did not bite (no auth failures observed).
- Data-side half of #83 (date the seed's undated anchor rows, 11.78M rows)
  remains open in bureksirovic-web/cjena-hr#83 — belongs to the data owner,
  out of this lane's scope.

## Rollback

`git revert` of this lane's single commit (tests/test_v2_public.py only); no
service, config or data change.