# cjena-hr #602 — alias route evidence (POST /v2/basket-lines/)

The web frontend's primary CTA (web/components/PasteListPanel.tsx,
`LIVE_URL = "/api/v2/basket-lines/"`) posts `?town=<slug>` with body
`{lines}`; the API only had `POST /v2/basket/lines` (body `{town, lines}`),
so the frontend fell back to invented mock prices. This lane adds a THIN
alias route delegating to the same handler (`service/basket_lines.py`).

## Before (live deployed build, :8123, read-only probe)

The deployed build (pre-#278) 404s BOTH routes — the exact trigger for the
frontend's mock fallback:

- `before-alias-route.txt`: `POST /v2/basket-lines/?town=djakovo`
  body `{"lines":[{"query":"mlijeko"},{"query":"kruh"}]}` → **HTTP 404**
  `{"detail":"Resource not found. Check documentation at /docs"}`
- `before-canonical-route.txt`: `POST /v2/basket/lines`
  body `{"town":"djakovo","lines":[...]}` → **HTTP 404** (same)

## After (local server, worktree build, 127.0.0.1:8126, read-only cjena_ro DSN)

Started with `SKIP_CREATE_TABLES=true` + `V2_DB_DSN`/`DB_DSN` = the
SELECT-only `cjena_ro` role (public data only; no writes, no imports).

- `after-canonical-200.json`: `POST /v2/basket/lines`
  `{"town":"djakovo","lines":[{"query":"mlijeko"},{"query":"kruh"}]}` →
  **HTTP 200** (32 stores; ranking: store 324 total 2.24 €, 2602 4.81 €,
  2459 6.20 €; split null — no pair completes both lines under the F8
  threshold).
- `after-alias-200.json`: `POST /v2/basket-lines/?town=djakovo`
  `{"lines":[{"query":"mlijeko"},{"query":"kruh"}]}` → **HTTP 200**.
- **Identity check: `after-alias-200.json == after-canonical-200.json`
  (byte-identical JSON, verified with python json equality → True).**
- `after-alias-404-unknown-town.json` vs
  `after-canonical-404-unknown-town.json`: unknown town slug → **404**
  with the SAME detail on both routes (verified identical → True).

## Tests (targeted only, per brief — full suite NOT re-run)

- `tests/test_alias602.py`: 4 passed — alias==canonical JSON (same
  body+town); frozen-contract body (with `town` key) accepted, query wins;
  unknown town → same 404 shape; malformed body → 422 field errors
  (incl. missing `town` query param, empty lines list).
- Allow-list guards updated for the new POST route (fail-closed, per the
  #278 lane's precedent): `tests/test_v2_public.py::test_v2_has_no_write_routes`
  and `tests/test_threat_controls.py::test_v2_router_has_no_mutating_routes`
  — both pass (6 passed total across the three files).
- `ruff check` + `ruff format --check` + `ty check` clean on all touched files.

Server stopped after capture (PID looked up via `ss` on :8126 only).
