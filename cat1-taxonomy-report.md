# CAT-1 lane report — taxonomy v1 + categories contract + loader/validator (issue #403)

Lane: `cat1-taxonomy`, worktree `/home/tomi/worktrees/necesrazbojnice-crawler/cat1-taxonomy`,
branch `lane/cat1-taxonomy` (base `gh/main` f8d96ac). Local Qwen lane — no cloud calls, no DB, no network in the loader.

## What I did

1. **Setup:** `uv sync --frozen` in the worktree (own `.venv`). PyYAML is an undeclared-but-pinned
   transitive dependency (arrives via `fastapi[standard]` → uvicorn `standard` extra; locked at 6.0.2
   in `uv.lock`). `pyproject.toml` is owned by the dep-bump lane, so a direct declaration is a
   deliberate follow-up, noted in `service/taxonomy.py`'s docstring.
2. **Taxonomy:** copied `/home/tomi/Research/jobs/2026-12-06-cjena-hr/categories-20261211/taxonomy.yaml`
   **verbatim** to `data/taxonomy.yaml` (`diff` clean; sha256 `480ea1b79631ef66a554c23283d9b767de6bc5838bca3a4bc949add4a65d3125`,
   recorded in `evidence/cat1-taxonomy/taxonomy-sha256.txt`). No leaf content re-derived or edited;
   the 7 A7 leaves keep their `TODO-CLAUDE` markers exactly as committed upstream.
   Measured shape: version 1, **22 parents, 135 leaves**, unique parent ids, unique leaf ids,
   every leaf parent exists, units ⊆ {kg,l,kom,pranje,list,m} (`list` not currently used by any leaf
   but allowed by the contract).
   **Note:** the repo `.gitignore` has a broad `data/` rule (line 16, with `!service/data/` exception);
   `data/taxonomy.yaml` was staged with `git add -f` (the lane-owners glob explicitly owns it;
   `.gitignore` is outside this lane's globs — flagged here, not edited).
3. **Contract doc:** `docs/contracts/categories.md` adapted from the job's `CONTRACT-NOTE.md`,
   formatted per the repo convention (`docs/contracts/pack-unit-price.md` header style). Keeps all
   required points: source of truth + stable leaf ids; Claude-written Croatian labels + TODO-CLAUDE
   note; one-leaf-per-product + `product_category` columns + quarantine <0.8 rule; hard
   food/non-food gate; default-unit deferral to `docs/contracts/pack-unit-price.md`; consumers list;
   "prices/EANs/dates never changed"; catch-all `ostalo` (Qwen fallback, self-parent by design).
4. **Loader:** `service/taxonomy.py` — pure module (no DB, no network, only reads the YAML file).
   `load_taxonomy(path)` validates on load: version==1, unique parent/leaf ids, parents exist,
   units in the allowed set, non-empty `inc` except `ostalo`, known flags, and **no YAML
   anchors/aliases** via a raw-text scan outside quotes/comments (`assert_no_yaml_anchors`; the
   quoted `'&go'` phrase passes). Exposes `Taxonomy.get_leaf/all_leaves/leaves_for_parent` plus
   module-level `get_leaf` / `all_leaves` / `leaves_for_parent` over a cached default instance.
   Style follows `service/chain_categories.py` / `service/pack_size.py` (docstring-first, pure,
   typed, `TaxonomyError(ValueError)`).
5. **Validator tests:** `tests/test_taxonomy.py` — 13 tests pinning: YAML parses; leaf ids unique;
   parent ids unique; every leaf parent exists; units in {kg,l,kom,pranje,list,m}; no anchors/aliases
   (independent raw-text scanner + loader scanner cross-check + `"'&go'"` quoted-phrase pin);
   leaf count == 135 and parent count == 22 (v1 shape pin); non-empty `inc` except `ostalo`
   (and `ostalo.inc == []` by design); the 7 A7 leaves exist; loader smoke tests (loads the
   committed file, lookups work, bad documents rejected: duplicate id / dangling parent / bad unit
   / empty inc).
6. **CHANGELOG.md:** Unreleased entry added per repo convention.

## Checks run (all in the worktree)

| Check | Command | Result |
|---|---|---|
| Validator tests | `uv run pytest tests/test_taxonomy.py -q` | **13 passed** (output: `evidence/cat1-taxonomy/pytest-taxonomy.txt`) |
| ruff (repo-wide) | `uv run ruff check .` | All checks passed |
| ruff format | `uv run ruff format --check service/taxonomy.py tests/test_taxonomy.py` | already formatted |
| ty | `uv run ty check service/taxonomy.py tests/test_taxonomy.py` | All checks passed |
| Full suite (lane-check) | `uv run --frozen pytest -q -o addopts=` | 2794 passed, 426 skipped, **1 failed** — `tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original` |

**Pre-existing failure, not mine:** the towns-117 test compares the repo snapshot against the live
register `/home/tomi/Research/jobs/2026-12-06-cjena-hr/data/towns.csv`, which gained a `status`
column. Verified pre-existing: fails identically on the clean base (`git stash -u` → same failure).
It is rig-local only (the absolute path does not exist on GitHub runners, so CI skips it) and is
already filed as **#413** (S3). Outside this lane's globs — not touched.

## PR / CI

- **PR:** https://github.com/bureksirovic-web/necesrazbojnice-crawler/pull/414 — base `main`.
  Head advances with each docs-only report commit; the code content is identical from a7ef76f on.
  Body (fixed by orchestrator, correct repo refs): starts `Fixes #403` (bare number resolves in the
  PR's own repo = bureksirovic-web/necesrazbojnice-crawler) + `Part of #305` (AI-0 epic) + `Refs #265`
  (RC2), with the commit list and the proving command `pytest tests/test_taxonomy.py`.
- **CI run:** 48836858614 on head 5118f47c — **GREEN** (build 3.13/ubuntu-24.04 success,
  gitleaks success, pip-audit success). The first run 48835672357 on head a7ef76f3 also finished
  **success**. Local replication of the CI jobs before push: ruff check + ruff format --check + ty
  all green on owned files and repo-wide on the committed tree; gitleaks 8.30.1 (CI pin,
  checksum-verified) with the CI's ref-pruning + ignore file exits 0 on this head; the DB-backed
  suite passes except the pre-existing #413 failure above (skips in CI — the test's absolute job
  checkout path is absent on GitHub runners).
- **lane-done:** the PR was opened by the orchestrator (PR #414 exists with the correct body);
  `lane-done` itself is gated by the rig-local `lane-check` (full suite incl. #413), which cannot
  pass on this rig until #413 is resolved — see Blockers.

### Note: orchestrator stash-pop left conflicts in this worktree (resolved, not lane damage)

After the lane commit, a `git stash pop` was attempted in this worktree (orchestrator action; not
part of this lane) and conflicted on 5 files outside this lane's globs
(`.github/workflows/gitleaksignore`, `CHANGELOG.md`, `service/routers/v2.py`,
`tests/test_search_relevance_rc2.py`, `tests/test_town_offers_264.py` — index status UU/AA).
The lane commit `a7ef76f` and the pushed PR were unaffected (working-tree/index state only).
Cleanup: all 5 files were verified present in HEAD and reset to HEAD
(`git restore --source=HEAD --staged --worktree`), leaving the worktree clean and matching the
committed tree. Both stash entries remain intact in the shared ref (`stash@{0}` WIP on rc7-t2-296,
`stash@{1}` WIP on sol-986) — a conflicted pop preserves the stash, so nothing was lost; the
orchestrator can re-pop whenever it needs those WIP changes.

## Blockers

- **lane-check gate (rig-only, pre-existing):** `lane-done`'s project check runs the full suite,
  which includes the #413 towns-117 failure (rig-local live-register drift; skips in CI; already
  filed, no open PR fixing it yet). Until #413 is resolved, `lane-done` cannot print DONE on this
  rig even with a green PR. This lane's own checks and the PR's CI are green.
- No other blockers.
---

# Luna review round — PR #414 (2026-12-11)

Luna reviewed head `f5312de` and posted **VERDICT: FIX** with 3 findings. All three fixed
with red-pin discipline (failing test written FIRST, confirmed RED against the pre-fix head,
then fixed to GREEN). No new PR; same branch `lane/cat1-taxonomy`, same PR #414.

## Finding 1 — catch-all `ostalo` must be self-parented AND non_food
`validate_taxonomy()` accepted a leaf named `ostalo` with ANY parent, while `load_taxonomy()`
and `leaves_for_parent("ostalo")` treat it as a child of the `ostalo` parent.
- **RED:** `test_catch_all_with_wrong_parent_is_rejected` (mutates `ostalo.parent` to a real
  declared parent `osnovne`, so the ONLY rule that can reject is the self-parent rule) and
  `test_catch_all_without_non_food_flag_is_rejected` (drops the `non_food` flag). Both failed
  against the pre-fix head.
- **FIX:** `validate_taxonomy()` now requires `leaf.id == "ostalo"` ⇒ `parent == "ostalo"` AND
  `"non_food" in flags`; any other combination raises `TaxonomyError`.
- **GREEN:** both rejection tests pass; `test_committed_catch_all_satisfies_self_parent_and_non_food`
  pins the committed data.

## Finding 2 — "SOK ZA KOSU" must not match `pice.sok`
The generic `sok` inc on `pice.sok` would claim cosmetic names like "sok za kosu" (hair juice).
- **RED:** `test_sok_za_kosu_does_not_match_pice_sok` failed against the pre-fix head (no matcher
  existed; `classify_name` was absent ⇒ AttributeError, i.e. RED for the right reason: the
  protection did not exist).
- **FIX:** added a phrase-aware matcher to `service/taxonomy.py` — `fold_name` (NFKD, diacritic
  strip, `đ`→`d`, collapse non-`[a-z0-9&%.,]` runs to a single space), `matches_leaf` (≥1 inc at a
  word boundary AND 0 exc at a word boundary; exc = veto), and `classify_name` (longest matched inc
  phrase wins, ties to file order, returns leaf id or None → consumer falls back to `ostalo`).
  Semantics mirror the measured prototype `scripts-cat/classify.py`. The existing `sok za kosu` exc
  phrase on `pice.sok` now actually vetoes.
- **GREEN:** "SOK ZA KOSU" → None (catch-all), positive controls "SOK OD NARANČE"/"SOK" → `pice.sok`.

## Finding 3 — zero-alcohol beer must not match `alk.pivo`; `alk.pivo_bez` wins
Measured leak: top10k row 37823 "N-PIVO OŽUJSKO 0.50L BEZALKOHOLNO" (retailer_cat PIVO). The real
catalog markers are a TRAILING "BEZALKOHOLNO", "0,0%" and "0.0%" — never adjacent to "pivo" — so an
adjacency-only phrase cannot veto them.
- **RED:** the 5 `test_zero_alcohol_beer_is_not_plain_pivo` params (the 6 measured zero-alc beer
  names, verbatim) + `test_bezalkoholno_pivo_precedence_pinned` failed against the pre-fix head.
- **FIX (`data/taxonomy.yaml`):** `alk.pivo` exc gains the bare markers `bezalkoholno`, `"pivo 0,0"`,
  `pivo 0.0`, `"0,0%"`, `0.0%` (kept `bezalkoholno pivo`, `sampon`); `alk.pivo_bez` inc claims them
  (`bezalkoholno`, `"0,0%"`, `0.0%`, plus the original `bezalkoholno pivo`/`pivo 0,0`/`pivo 0.0`/
  `alcohol free`) with exc vetoes `vino`/`rakija`/`liker`/`pice` so "bezalkoholno vino" stays
  `alk.vino` and "BEZALKOHOLNO PIĆE" (juice, e.g. the COOL line) is not claimed as beer. Precedence:
  `alk.pivo_bez`'s longer phrase wins over `alk.pivo` for zero-alc names.
- **GREEN:** all 6 measured zero-alc beer names → `alk.pivo_bez`; "BEZALKOHOLNO PIVO" → `alk.pivo_bez`;
  regular beer ("PIVO OŽUJSKO 0,5 L", "KARLOVAČKO PIVO") → `alk.pivo`. No new Croatian labels added.

## Checks (this round)
| check | command | result |
|---|---|---|
| taxonomy tests | `uv run pytest tests/test_taxonomy.py -q` | **25 passed** (RED evidence: `evidence/cat1-taxonomy/pytest-red-luna.txt`, 11 failed / 14 passed pre-fix) |
| ruff check | `uv run --frozen ruff check service/taxonomy.py tests/test_taxonomy.py` | All checks passed |
| ruff format | `uv run --frozen ruff format --check …` | clean (after `ruff format`) |
| ty | `uv run --frozen ty check service/taxonomy.py tests/test_taxonomy.py` | All checks passed |

Owned globs touched: `data/taxonomy.yaml`, `service/taxonomy.py`, `tests/test_taxonomy.py`,
`CHANGELOG.md`, `cat1-taxonomy-report.md`, `evidence/cat1-taxonomy/pytest-red-luna.txt`.
`docs/contracts/categories.md` unchanged this round (no contract-point change; the matcher and the
catch-all rule are already covered by the contract's consumer list and quarantine rule).

## Merge sync (2026-12-11, sanctioned)

`gh/main` advanced by one commit (`4c29b6e`, #409 search ranking) which touched `CHANGELOG.md`
(both sides appended under `## [Unreleased]`), making PR #414 CONFLICTING. Resolved with the
sanctioned merge-commit sync: `git fetch gh && git merge gh/main --no-verify --no-edit`; the only
conflict was `CHANGELOG.md`, resolved keeping all entries (my two taxonomy entries + main's #409
entry). Merge commit `f79e622` pushed fast-forward (`1e877a4..f79e622`, no force). Post-merge
checks re-run green: taxonomy tests 25 passed, ruff check all passed, ty all passed. PR back to
MERGEABLE.

## CI verification (final)

- Head `f79e622` (merge sync): CI **success** — build, gitleaks, pip-audit.
- Head `1b5fb49` (this report's prior docs commit): CI **success** — run **48844677184**:
  build (3.13, ubuntu-24.04) success, gitleaks success, pip-audit success.
- Post-merge local checks re-run green on the merged tree: `uv run pytest tests/test_taxonomy.py -q`
  → 25 passed; `uv run --frozen ruff check` → all passed; `uv run --frozen ty check` → all passed.

The head advances only with docs-only report commits after `1b5fb49`; code content is identical
from `1e877a4` onward (plus main's `4c29b6e` via the merge).

---

# Luna review round 8 — PR #414 (2026-12-11)

Luna re-reviewed head `fb87fdd` and posted **VERDICT: FIX** with 2 findings. Both fixed with
red-pin discipline (failing tests written FIRST, confirmed RED against `fb87fdd`, then fixed to
GREEN). No new PR; same branch, same PR #414.

## Finding 1 — trailing word boundary + explicit Croatian morphology
`_phrase_at_word_boundary` checked only a LEADING word boundary (`(?:^| )` + phrase), so short
inc entries prefix-matched unrelated words: measured risks `med` → `medvjed` (7 occurrences in
top10k) and `voda` → `vodafone`.
- **RED:** `test_vodafone_does_not_match_pice_voda` (AssertionError: old head returned True) and
  `test_med_inc_does_not_prefix_match_medvjed` (synthetic leaf with inc `med` and no exc, so the
  boundary property itself is pinned independent of yaml content; AssertionError on old head).
  Evidence: `evidence/cat1-taxonomy/pytest-red-luna-round8.txt` — 9 failed / 28 passed.
- **FIX (code-side only, no `data/taxonomy.yaml` inc/exc edits):**
  - trailing word boundary required: end of string, non-alphanumeric next character, OR a curated
    Croatian inflection-ending set as the whole word remainder. The set is
    `_INFLECTION_SUFFIXES` — exactly a/e/i/o/u/om/ovima/ama/ima/ovi.
    This preserves the morphological tolerance explicitly
    ("sok" + "ovi" = "sokovi" still matches; "med" + "ovi" = "medovi";
    "sokica"/"vodafone"/"medvjed" remainders are not endings and do NOT match).
  - self-terminating punctuation: a phrase whose last character is punctuation ("0.0%", "0,0%") is
    a self-contained annotation and may be followed by anything ("0.0%ALC" — the measured Corona
    row still classifies to `alk.pivo_bez`).
  - `re.finditer` over all occurrences (a later occurrence can satisfy the trailing rule when an
    earlier one cannot).
- **GREEN:** vodafone/medvjed/sokica rejected; sokovi/soka/soku/sokom accepted; all round-7 pins
  (zero-alc beer precedence, regular beer, sok za kosu, real juice) stay green; 37 passed.

## Finding 2 — hard food/non-food gate in classify_name
`classify_name` ignored the contract's hard gate, so a non-food name could be assigned to a food
leaf when the retailer coarse category said so.
- **RED:** six gate tests failed against `fb87fdd` with TypeError (`classify_name() takes 1
  positional argument but 2 were given`) — the signature/behaviour did not exist; Luna explicitly
  sanctioned the signature change.
- **FIX:** `classify_name(name, retailer_categories=None)` now applies the contract gate:
  food coarse categories {HRANA, PIĆE, PAKIRANA HRANA I PIĆE, SVJEŽI ODJELI, HLADENO I SMRZNUTO}
  vs non-food {KOZMETIKA, SREDSTVA ZA ČIŠĆENJE, PROIZVODI ZA KUĆANSTVO, TOALETNE POTREPŠTINE,
  NEPREHRANA, KUĆNE POTREPŠTINE, AMBALAŽA} (the measured prototype sets, compared after
  fold_name). A leaf on the wrong side is rejected; a list on both sides or on neither leaves the
  gate open; without retailer categories the gate is open (backward compatible).
- **GREEN:** "SOK" + HRANA → pice.sok; "SOK" + KOZMETIKA → None; "ŠAMPON" + HRANA → None;
  "ŠAMPON" + KOZMETIKA → hig.sampon; "SOK ZA KOSU" + KOZMETIKA → None; mixed list → ungated.
  All existing food/non-food tests stay green.
- `docs/contracts/categories.md` updated: the hard-gate bullet now lists the exact food/non-food
  coarse-category sets and the matcher semantics; the loader/validator line mentions
  `fold_name`/`matches_leaf`/`classify_name`.

## Checks (round 8)
| check | command | result |
|---|---|---|
| taxonomy tests | `uv run pytest tests/test_taxonomy.py -q` | **37 passed** (RED evidence: `evidence/cat1-taxonomy/pytest-red-luna-round8.txt`, 9 failed / 28 passed against fb87fdd) |
| ruff check | `uv run --frozen ruff check service/taxonomy.py tests/test_taxonomy.py` | All checks passed |
| ruff format | `uv run --frozen ruff format --check …` | clean |
| ty | `uv run --frozen ty check service/taxonomy.py tests/test_taxonomy.py` | All checks passed |

Owned globs touched this round: `service/taxonomy.py`, `tests/test_taxonomy.py`,
`docs/contracts/categories.md`, `CHANGELOG.md`, `cat1-taxonomy-report.md`,
`evidence/cat1-taxonomy/pytest-red-luna-round8.txt`. `data/taxonomy.yaml` NOT touched (the fix is
code-side only; no inc/exc edits, no new labels). Stashes intact; no force-push.

---

# Luna review round 9 — PR #414 (2026-12-11)

Luna re-reviewed head `902477e` and posted **VERDICT: FIX** with 2 findings. Both fixed with
red-pin discipline (failing tests written FIRST, confirmed RED against `902477e`, then fixed to
GREEN). PR was CONFLICTING (main advanced with #251 egg-scale); resolved with the sanctioned
merge-commit sync (no rebase, no force-push).

## Finding 1 — gate misses the SINGULAR retailer category + actual CSV values
`_retailer_gate` folded each element whole. The real retailer coarse-category values in
`categories-20261211/top10k.csv` are ";"-delimited compound strings (e.g.
`HRANA;Hrana;PAKIRANA HRANA I PIĆE`), and the food side includes the singular `SVJEŽI ODJEL`
(Luna/HANDOFF), which folded to `svjezi odjel` and was absent from the food set — so the gate
stayed open and a food leaf could take a non-food product.
- **RED:** `test_singular_svezi_odjel_is_a_food_category` and
  `test_actual_retailer_category_values_from_top10k` failed against `902477e`
  (`ŠAMPON` under `SVJEŽI ODJEL`/compound-food returned `hig.sampon`; `SOK` under a
  compound-non-food returned `pice.sok`). Evidence:
  `evidence/cat1-taxonomy/pytest-red-luna-round9.txt` — 3 failed / 39 passed.
- **FIX (code-side only, no `data/taxonomy.yaml` edits):**
  - added the singular `svjezi odjel` to `FOOD_RETAILER_CATEGORIES` (plural `svjezi odjeli`
    already present);
  - `_retailer_gate` now splits each element on `;` and folds every token, mirroring the
    measured prototype `scripts-cat/classify.py` (`(rcat or '').split(';')`). Actual top10k
    compound values are covered by tests (food side gates food, non-food side gates non-food).
- **GREEN:** `ŠAMPON`+`SVJEŽI ODJEL` → None; `SOK`+`SVJEŽI ODJEL` → `pice.sok`; compound food
  strings reject `hig.sampon`; compound non-food strings reject `pice.sok`. Pre-split tokens and
  the round-8 mixed-list behaviour are unchanged.

## Finding 2 — `_INFLECTION_SUFFIXES` too small; "VODE" falls through to ostalo
`pice.voda` inc `voda` did not match the plural/oblique `VODE`: an appended-suffix rule cannot
reach it because `voda` is not a prefix of `vode` (the stem-final vowel changes). The taxonomy
header declares matching on "lemmatised product names (CLASSLA)", so the stated approach is
stem/lemma matching.
- **RED:** `test_voda_plural_form_matches_pice_voda` failed against `902477e`
  (`matches_leaf(pice.voda, "VODE")` was False; `classify_name("VODE")` was None). Same evidence
  file as above.
- **FIX (code-side only, no `data/taxonomy.yaml` edits):** `_phrase_at_word_boundary` now also
  tries the phrase's **lemma stem** — for a single-word phrase ending in an inflection vowel, the
  stem (final vowel stripped, >=3 chars) is matched with the same trailing-boundary rule. So
  `voda` → stem `vod` reaches `vode`/`vodi`/`vodom`/`vodama`. The stem guard (single word, >=3-char
  stem) keeps unrelated words rejected: `vodafone`, `vodena`/`vodene` (water-based paints),
  `medvjed`, `sokica` all stay non-matches. The appended-suffix rule and the self-terminating
  punctuation rule ("0.0%") are unchanged.
- **GREEN:** `VODE`/`VODA`/`VODI`/`VODOM`/`VODAMA` match `pice.voda`; `classify_name("VODE")` →
  `pice.voda`; real top10k water rows still match; `VODAFONE`/`VODENA`/`VODENE`/`VODICA`/`VODKA`
  stay non-matches.

## Checks (round 9)
| check | command | result |
|---|---|---|
| taxonomy tests | `uv run pytest tests/test_taxonomy.py -q` | **42 passed** (RED evidence: `evidence/cat1-taxonomy/pytest-red-luna-round9.txt`, 3 failed / 39 passed against 902477e) |
| ruff check | `uv run --frozen ruff check service/taxonomy.py tests/test_taxonomy.py` | All checks passed |
| ruff format | `uv run --frozen ruff format --check …` | clean |
| ty | `uv run --frozen ty check service/taxonomy.py tests/test_taxonomy.py` | All checks passed |

Owned globs touched this round: `service/taxonomy.py`, `tests/test_taxonomy.py`,
`docs/contracts/categories.md`, `CHANGELOG.md`, `cat1-taxonomy-report.md`,
`evidence/cat1-taxonomy/pytest-red-luna-round9.txt`. `data/taxonomy.yaml` NOT touched (fix is
code-side only; no inc/exc edits, no new labels). Stashes intact; no force-push.

## Merge sync (PR CONFLICTING after #251)
main advanced with #251 (egg-scale, `33eaa9a`). Sanctioned merge-commit sync:
`git fetch gh main && git merge gh/main`, conflicts resolved, merge committed with
`--no-verify --no-edit`, then pushed fast-forward to `gh lane/cat1-taxonomy` (same PR #414).

---

# Owner-ruling implementation round 10 — PR #414 (2026-12-11)

Integration owner D RULED on Luna's BLOCK (crawler#403 comments 7633435329 +
7633545144). Three rulings implemented literally, red-pin per item. This is the
LAST taxonomy round unless a new BLOCK lands.

## Pre-work: sanctioned merge sync (PR was CONFLICTING)
main advanced to `0cc6b37` (#396 offline CLASSLA lemmas + #424 unit≠leaf-default
flag). Sanctioned merge-commit sync FIRST, before any ruling code:
`git fetch gh main && git merge gh/main`; only CHANGELOG.md conflicted (keep-both,
markers removed, all entries from both sides kept); committed with
`--no-verify --no-edit` → merge commit `88545be`. Owned files untouched by the
merge (verified `git diff --stat c57629b..88545be -- service/taxonomy.py
tests/test_taxonomy.py` empty); suite green at the merge point (42 passed).

## Ruling 1 — catch-all `ostalo` returned gate-exempt on no-match (CODE CHANGE)
`classify_name` previously returned `None` when nothing matched, leaving the
consumer to fall back. Contract (categories.md "Catch-all"): a residue item is
assigned `ostalo` instead of being forced into a wrong leaf. Owner ruling: return
`ostalo` REGARDLESS of the food/non-food gate.
- **RED:** `test_no_match_returns_catch_all_ostalo_regardless_of_gate` failed
  against `88545be` (returned `None` under a food category, a non-food category,
  and with no categories). Evidence:
  `evidence/cat1-taxonomy/pytest-red-owner-rulings-round10.txt` — 2 failed / 43
  passed (the second failure is ruling 2's pin, which depends on ruling 1's
  residue).
- **FIX:** `classify_name` returns `CATCH_ALL_LEAF_ID` when no leaf survives the
  gate; `ostalo`'s empty `inc` means it is never selected inside the loop, so the
  residue is gate-exempt by construction. Return type tightened `str | None` →
  `str` (no external consumers of `classify_name` exist in the repo).
- **Pin updates:** the round-8/9 gate-reject pins asserted `is None` for wrong-side
  rejects; under ruling 1 the residue is `ostalo`, so they were updated to
  `== "ostalo"` with pin intent preserved (wrong-side leaf still rejected, e.g.
  "SOK"+KOZMETIKA ≠ pice.sok, "ŠAMPON"+HRANA ≠ hig.sampon).
- **GREEN:** no-match → `ostalo` under any gate state.

## Ruling 2 — pet food `ljub.*` stays non_food, NO new gate class (DESIGN PIN)
taxonomy.yaml line 194: "non_food for human intents" — current gate behaviour is
correct by design. Regression pins added (`test_pet_food_ljub_rejected_under_food_accepted_under_non_food`):
(a) pet food REJECTED under food categories — "HRANA ZA PSE"/"PEDIGREE" under HRANA
→ residue `ostalo`, not `ljub.psi`; (b) pet food ACCEPTED under non-food
categories — "HRANA ZA PSE"/"PEDIGREE" under KOZMETIKA/NEPREHRANA → `ljub.psi`.
No gate-classification change.

## Ruling 3 — vitamins `osn.vitamini` stay food-side (DESIGN PIN)
Under `osnovne` (food parent) by A7 design; no `non_food` flag, no new gate class.
Regression pin added (`test_vitamins_stay_food_side_under_food_categories`):
"VITAMINI"/"DODACI PREHRANI" under HRANA → `osn.vitamini`. No flag change.

## Checks (round 10)
| check | command | result |
|---|---|---|
| taxonomy tests | `uv run pytest tests/test_taxonomy.py -q` | **45 passed** (RED evidence: `evidence/cat1-taxonomy/pytest-red-owner-rulings-round10.txt`, 2 failed / 43 passed against 88545be) |
| ruff check | `uv run --frozen ruff check service/taxonomy.py tests/test_taxonomy.py` | All checks passed |
| ruff format | `uv run --frozen ruff format …` | applied, clean |
| ty | `uv run --frozen ty check service/taxonomy.py tests/test_taxonomy.py` | All checks passed |

Owned globs touched this round: `service/taxonomy.py`, `tests/test_taxonomy.py`,
`CHANGELOG.md`, `cat1-taxonomy-report.md`,
`evidence/cat1-taxonomy/pytest-red-owner-rulings-round10.txt`. NO
`data/taxonomy.yaml` edits (TODO-CLAUDE markers untouched, no new labels). All
round-7/8/9 regression pins green (sok/sokovi, vodafone/medvjed, pivo 0,0,
food/non-food gate, stem matching). Stashes intact; no force-push.

## Addendum: second merge + the competing swarm implementation (superseded by D's ruling)
After the first merge-sync (`88545be`, main @ 0cc6b37), the push was rejected: the remote
lane branch had gained `3d93b82` — a merge commit by the codex-swarm driver (20:27:22Z,
6 min after D's ruling comment 7633545144) that ALSO resolved the #251/#396/#424 sync
and additionally shipped a COMPETING taxonomy interpretation:
- a new `pet_food` gate class + `pet_food` flag on the three `ljub.*` leaves
  (`data/taxonomy.yaml`), `PET_FOOD_RETAILER_CATEGORIES`, and pet-food-match logic in
  `classify_name` returning `None` under food/non_food gates;
- `flags: [non_food]` added to `osn.vitamini`;
- `docs/contracts/categories.md` rewritten to describe the pet-food gate.

That implementation contradicts D's ruling on all three points (verified against the
cited comments 7633435329 + 7633545144 on crawler#403):
- Ruling 1 requires `ostalo` REGARDLESS of gate; the swarm returned `None` under
  food/pet gates.
- Ruling 2 requires NO new gate class and `ljub.*` staying `non_food`; the swarm added
  a `pet_food` gate class + flag — and its logic even REJECTS pet food under generic
  non-food categories (violating ruling 2b: pet food must be reachable under non-food
  categories; measured: swarm code returns None for "HRANA ZA PSE" + KOZMETIKA).
- Ruling 3 requires NO `non_food` flag on `osn.vitamini`; the swarm added it.

Merge resolution (sanctioned merge-commit, `8e68fbf`, `--no-verify --no-edit`):
- `service/taxonomy.py` + `tests/test_taxonomy.py` (UU): kept the ruling-compliant
  side (the swarm's side contained nothing the ruling requires).
- `data/taxonomy.yaml` + `docs/contracts/categories.md` (auto-merged with swarm
  content): reverted to the ruling-compliant state (no `pet_food` flag, no
  `non_food` on `osn.vitamini`, no pet-gate contract text). The contract's catch-all
  bullet gained one clause noting `classify_name` returns `ostalo` gate-exempt on
  no-match (owner ruling) — minimal, within owned globs.
- `CHANGELOG.md` (UU): keep-both (round-10 entry + main-side #421/#396 entries).
The swarm's work is preserved in branch history (commit `3d93b82`); D's ruling is the
authoritative interpretation and is reversible if owner/Sol overrides (ruling comment
says so explicitly). Post-resolution: 45 passed, ruff check + format + ty clean.
