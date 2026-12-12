# wholesale-469 report — CAT-8 wholesale detection now scans chains[].name (#469)

Lane: `wholesale-469` (branch `lane/wholesale-469`, created from main `f232f7f3`
via lane-start; `gh/main` re-fetched before push, still `f232f7f3` — no rebase).
Issue: bureksirovic-web/necesrazbojnice-crawler#469. Decision on the issue:
option **(a) FIX** (parent DECISION comment).

## The finding (verified real at code level)

`service/search_groups.py::_is_wholesale(folded_name)` decided retail-vs-wholesale
by scanning ONLY the folded product name (`"gastro" in _tokens(folded_name)`),
while `classify_kava_leaf` already scans `all_texts = [folded] +
_chain_listing_names(chains)` (line ~214). The two code paths were inconsistent:
a row whose CHAIN LISTING marks it wholesale (e.g. a chain listing "KAVA DJAKOVO
GASTRO 1kg") but whose own product name lacks the token got `wholesale=False` in
the grouping key (line ~432) and leaked into a RETAIL card. This is the Luna
FIX round-9 finding recorded on #410 (issuecomment-7641661677); production
manifestation is unverified (0 fixture rows, no prod DB access — #423), but the
code-level inconsistency is real and the fix is additive.

## The fix

- `_is_wholesale(folded_name, chains=None)` now ALSO scans the row's
  `chains[].name` via the EXISTING `_chain_listing_names` helper, reusing
  `_tokens` — no new vocabulary, no new strings. Unnamed chain listings
  (`{"name": None}`) are skipped by the existing `_chain_listing_names`
  contract; bare-string chain entries are accepted (existing helper contract).
- `group_search_cards` passes `product.get("chains")` at the call site.
- Grouping key shape `(leaf, brand, variant, unit_family, wholesale)` UNCHANGED.
- Rows with no chains keep name-only detection (no regression; `chains=None`
  default keeps `_is_wholesale` backwards-compatible).
- `products` is never mutated — grouping stays additive/read-only (pinned).
- Enabling change (flagged for the reviewer): `_resolve_brand` now skips
  non-mapping chain entries (a bare string carries no brand vote). Without it,
  guide edge case 4 (bare-string chain entries — the shape `_chain_listing_names`
  documents as accepted) crashed with `AttributeError: 'str' object has no
  attribute 'get'` before reaching any wholesale logic. One `isinstance` guard,
  fail-soft, no behavior change for dict-shaped chains.
- Untouched: basket route, `docs/contracts/pack-unit-price.md`, other adapters,
  production data, `service/basket_opt.py`, prod config. No DB connections.
  No new Croatian display strings.

Fixture impact check (done before the change): the vendored kava/Đakovo fixture
carries 0 rows with the chain-only-GASTRO pattern — the only GASTRO row
(`konzum:90403766`, "KAVA BARCAFFE & GO GASTRO") carries the token in its NAME
too — so the grouping golden and the basket baseline pin are unaffected (both
pass unchanged).

## Red-first evidence

- Test: `tests/test_search_groups_410.py::test_chain_listing_gastro_marks_row_wholesale`
  (plus `test_chain_listing_gastro_edge_cases` for guide edge cases 2/4/5).
  Per the guide: a chains row (`chains=[{"name": "TRGOVINA NA VELIKO GASTRO"}]`,
  plain product name) and a plain row (no chains), same leaf/brand/variant/unit
  family; the chains row must land in the wholesale group, the plain row stays
  retail. A third "anchor" row (GASTRO in its NAME, no chains) gives the
  wholesale bucket the 2 members a card needs (`group_search_cards` returns only
  2+ member groups) so the flag is observable through the public API — and pins
  guide edge case 3 (name token, no chains → wholesale) at the same time.
- RED confirmed against UNMODIFIED `f232f7f3` BEFORE any code change
  (`evidence/wholesale-469/red-first.txt`): `2 failed` — the main test failed
  with `AssertionError: the chain listing 'TRGOVINA NA VELIKO GASTRO' must mark
  its row wholesale even though the product name lacks the token` (the chains
  row leaked into the retail group); the edge-case test failed on the latent
  `_resolve_brand` bare-string crash.
- GREEN after the fix: `tests/test_search_groups_410.py` — `32 passed`
  (`evidence/wholesale-469/lint-and-green.txt`).

## Full suite + linters

- `uv run pytest -q` → **3278 passed, 471 skipped, 0 failed** (exit 0;
  `evidence/wholesale-469/full-suite.txt`). The known environmental failure
  `tests/test_towns_117_fix.py::test_fixed_csv_is_a_pure_reorder_of_the_original`
  PASSED in this environment (not chased, not needed).
- `uv run ruff check` on the touched files → All checks passed.
- `uv run ruff format --check` on the touched files → 2 files already formatted.

## Edge cases (guide checklist)

1. No chains at all — name-only detection unchanged (`_is_wholesale(name)`
   default; pinned by every pre-existing test that passes unchanged).
2. Chain listing WITHOUT the gastro token — stays retail (pinned in
   `test_chain_listing_gastro_edge_cases`).
3. Name WITH the token but no chains — stays wholesale (anchor row in the main
   test; also pre-existing `test_wholesale_rows_sort_into_their_own_group`).
4. Bare-string chain entries — `_chain_listing_names` accepts them; detection
   works (pinned in `test_chain_listing_gastro_edge_cases`; `_resolve_brand`
   guard makes the shape usable end-to-end).
5. Unnamed chain listing (`{"name": None}`) — attests nothing, skipped (pinned
   in `test_chain_listing_gastro_edge_cases`).

## Prove commands

```
uv run pytest tests/test_search_groups_410.py -q        # 32 passed (green; red at f232f7f3 before the fix)
uv run pytest -q                                        # 3278 passed, 471 skipped, 0 failed
uv run ruff check service/search_groups.py tests/test_search_groups_410.py
uv run ruff format --check service/search_groups.py tests/test_search_groups_410.py
```

---

## Addendum 2026-12-12 — PR #471 Luna finding: brand guard must accept any Mapping

**Finding (verified real).** Luna on PR #471: `_resolve_brand` skipped every
non-`dict` chain entry via `isinstance(chain, dict)`. A production mapping that
is not a `dict` (e.g. a `collections.abc.Mapping` subclass or
`types.MappingProxyType`) carrying `{"brand": "ACME", ...}` had its brand vote
silently discarded (brand=None, candidates=[]), so products could be split into
incorrect cards. The sibling `_chain_listing_names` uses the same `dict`/`str`
guards; for consistency the BRAND guard accepts any Mapping.

**Red-first proof.** Regression test
`tests/test_search_groups_410.py::test_non_dict_mapping_chain_brand_is_voted_on`
was added against the UNMODIFIED `2b2a126d` and run first:
`AssertionError: assert (None, []) == ('acme', ['acme'])` — red confirmed.
Evidence: `evidence/wholesale-469/mapping-guard-red-first.txt`.

**Fix.** In `_resolve_brand`, the guard changed from `isinstance(chain, dict)`
to `isinstance(chain, Mapping)` (`from collections.abc import Mapping`). A bare
string is still NOT a Mapping, so it is still correctly skipped (carries no
brand) — the documented behaviour is preserved; the comment now reads
"non-mapping" and notes that any Mapping votes (Luna finding, PR #471).
`_chain_listing_names` (bare-string acceptance) and all other behaviour are
UNCHANGED. No new Croatian strings in code.

**Green proof.** The new test passes and the whole file is green: 33 passed
(32 pre-existing + 1 new). `uv run ruff check` and `uv run ruff format --check`
on the touched files: all clean. Evidence:
`evidence/wholesale-469/mapping-guard-green.txt`.

**Prove commands (addendum).**

```
uv run pytest tests/test_search_groups_410.py::test_non_dict_mapping_chain_brand_is_voted_on -q   # 1 passed (was red before the guard change)
uv run pytest tests/test_search_groups_410.py -q                                                  # 33 passed
uv run ruff check service/search_groups.py tests/test_search_groups_410.py                        # All checks passed
uv run ruff format --check service/search_groups.py tests/test_search_groups_410.py               # 2 files already formatted
```
