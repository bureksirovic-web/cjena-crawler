# alias-602 report — THIN alias route POST /v2/basket-lines/ (cjena-hr #602)

**Status: DONE.** Demo blocker cleared: the web frontend's primary CTA works
unchanged against the API; no more invented mock prices.

## The gap

- Frontend (bureksirovic-web/cjena-hr#602): `web/components/PasteListPanel.tsx`
  posts `POST /api/v2/basket-lines/?town=<slug>` with body `{lines}`
  (`LIVE_URL`, line 51) — the shape "agreed on #278".
- API (cjena-crawler): only `POST /v2/basket/lines` existed (body
  `{town, lines}`, cr#70 / cjena-crawler#70, merged as c4820f8).
- Result: the frontend's live call 404'd and fell back to
  `lib/paste-list-mock.ts` (loudly banner-flagged, but fake).

## What shipped (minimal, mechanical diff)

- `service/routers/v2.py`: `BasketLinesAliasRequest` (body = the frozen
  contract's `lines` array; a `town` key in the body is accepted and ignored
  — the query parameter is the single source of truth, so a frozen-contract
  body posts unchanged) + `POST /v2/basket-lines/` with `town` as a REQUIRED
  query parameter (`min_length=1, max_length=200`, same bounds as the body
  field). The route delegates to the SAME handler
  (`service.basket_lines.basket_lines_response`) — zero new logic, identical
  response shape, identical 404 (unknown town slug) and 422 (malformed
  lines / missing town) behaviour. Registered with the same
  `@router.post(...)` convention as `/basket/lines`; router-level rate limit
  inherited via the existing router dependency.
- `tests/test_alias602.py`: 4 targeted offline tests (the fake-DB harness is
  REUSED from `tests/test_basket_lines.py`): alias==canonical byte-identical
  JSON for the same body+town; frozen-contract body shape accepted (query
  wins); unknown town → same 404 detail on both routes; malformed body →
  422 field errors (incl. missing `town` query param, empty lines).
- Allow-list guards updated for the new POST route (fail-closed, per the
  #278 lane's precedent — these files were outside the lane's original
  ownership globs but are part of correctly adding the route):
  `tests/test_v2_public.py::test_v2_has_no_write_routes` and
  `tests/test_threat_controls.py::test_v2_router_has_no_mutating_routes`
  now sanction `POST /v2/basket-lines/` with the #278 threat note (same
  handler → same threat class; no new logic, no new bounds).
- `evidence/alias-602/`: before/after JSON + summary (below).

## Evidence (see evidence/alias-602/summary.md)

- BEFORE (live deployed build :8123, read-only probe): both
  `/v2/basket-lines/?town=djakovo` and `/v2/basket/lines` → HTTP 404
  (the deployed build predates #278) — the exact mock-fallback trigger.
- AFTER (local server, worktree build, 127.0.0.1:8126 — a free port; PID
  looked up via `ss` and killed, nothing else touched; `SKIP_CREATE_TABLES=true`,
  `V2_DB_DSN`/`DB_DSN` = SELECT-only `cjena_ro`, public data only):
  - `POST /v2/basket/lines` `{"town":"djakovo","lines":[{"query":"mlijeko"},
    {"query":"kruh"}]}` → 200 (`after-canonical-200.json`; 32 stores;
    ranking 324/2602/2459; split null).
  - `POST /v2/basket-lines/?town=djakovo` `{"lines":[...]}` → 200
    (`after-alias-200.json`); **python json equality vs canonical: True**.
  - Unknown town `?town=nedostoji` → 404 on BOTH routes, identical detail
    (`after-alias-404-unknown-town.json` == `after-canonical-404-unknown-town.json`).

## Checks

- `uv run pytest tests/test_alias602.py` → 4 passed (targeted only; the
  full suite is lane-done's own gate, not re-run ad hoc by this lane).
- The two allow-list guard tests pass with the new route sanctioned.
- `ruff check` + `ruff format --check` + `ty check` clean on every touched
  file (service/routers/v2.py, tests/test_alias602.py,
  tests/test_v2_public.py, tests/test_threat_controls.py).

## Hydrogen second opinion

NOT RUN — backend auth failure (agy: "authentication failed or timed out",
status ERROR, 0 turns; one attempt per the brief).

## Stack note

The lane started stacked on the lines-278 code (merge f8c5b1d). cr#70
(cjena-crawler#70, lane/lines-278) MERGED as c4820f8 with a tree identical
to f8c5b1d, so the branch was rebased onto gh/main: the PR now contains
only the alias commit(s); no stacked dependency remains to merge first.
