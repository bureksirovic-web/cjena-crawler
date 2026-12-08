# Intersport adapter — issue #92 fix report

**Verdict: FIXED.** cjena-crawler#92 — the merged Intersport adapter treated
an HTTP 403 from the `fetchPriceLists` API as a ban and ended the chain.

## What changed
- `crawler/store/intersport.py`: adopted the Pevex precedent —
  `BLOCKED_STATUS = frozenset()`, `RETRY_STATUS = frozenset({408, 425, 429, 403})`;
  docstring corrected (the API is challenged intermittently, not "no challenge").
- `tests/crawler/store/test_intersport.py`: 3 new tests pin the attributes and
  the retry path with `httpx.MockTransport` (no network).
- `evidence/adapter-intersport/issue-92-403-measurement.md`: the measurement
  behind the fix (CI runner 403 vs rig 200, minutes apart, 2026-12-08).

## Checks
- `uv run --frozen ruff check` — All checks passed.
- `uv run --frozen pytest -q -o addopts= tests/crawler/store/test_intersport.py` — 21 passed.
- `uv run --frozen ruff format --check` — already formatted.
- `uv run --frozen ty check` — All checks passed.

## Blockers
None.
