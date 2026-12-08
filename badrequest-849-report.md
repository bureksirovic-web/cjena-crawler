# cjena-hr#849 — raw non-ASCII query string gets a bare empty 400

**Verdict: the 400 is NOT catchable app-level as an exception, but it IS fixable at
the app level by overriding uvicorn's parse-error responder. Option 1 (make the 400
honest) was implemented. The lenient-acceptance option (2) is filed as debt #153.**

Lane: `badrequest-849` (branch `lane/badrequest-849`, worktree
`/home/tomi/worktrees/cjena-crawler/badrequest-849`).
Issue: bureksirovic-web/cjena-hr#849 (S3) — `GET /v2/search?q=šećer` with raw
(un-percent-encoded) non-ASCII bytes returns a bare 400 with no body; percent-encoded
`?q=%c5%A1e%C4%87er` returns 200. Croatian diacritics are central to the product.

Owned files touched: `service/main.py`, `tests/test_request_encoding_849.py`,
`badrequest-849-report.md`, `evidence/badrequest-849/*`. Nothing else.

## 1. What the 400 source turned out to be (investigation)

The 400 is produced by **uvicorn's HTTP parser**, before the ASGI app is invoked.
Measured on an ephemeral port (never :3210/:3211/:8123/:8125/:8131/:3260) with a raw
UTF-8 request target `GET /v2/search?q=\xc5\xa1e\xc4\x87er HTTP/1.1`:

- **h11** (`uvicorn --http h11`): `400`, `content-type: text/plain`, body
  `Invalid HTTP request received.`
- **httptools** (`uvicorn --http httptools`): identical `400` / text/plain /
  `Invalid HTTP request received.`

Evidence: `evidence/badrequest-849/parser_investigation.txt`.

Two consequences follow, and they decide the fix:

1. **The rejection is correct, the silence is the bug.** Raw non-ASCII in a request
   target is invalid per RFC 3986, so rejecting it is right; the problem is that the
   client gets an opaque body and no hint of what to fix. That is issue #849's
   option 1 ("make the 400 honest").
2. **Swapping the parser does NOT make raw UTF-8 acceptable** — h11 and httptools
   reject it identically. So issue #849's option 2 ("some parsers are more permissive;
   httptools/llhttp is more permissive than h11") is not achievable by a plain
   `--http` swap; it needs a custom protocol class or a more permissive parser, i.e. a
   `pyproject.toml`/server-config change this lane does not own. Filed as debt #153.

A correction to the issue's evidence, measured: on the live `:8123` (uvicorn) the 400
is **not** body-less — it carries `text/plain` `Invalid HTTP request received.`
(`evidence/badrequest-849/prefix_live_8123.txt`). The truly **empty** 400 is the
`:3210` web proxy (`evidence/badrequest-849/prefix_live_3210.txt`), which is the
Next.js app in cjena-hr `web/` — a different codebase (see §5).

**Is it catchable app-level in `main.py`?** As an *exception handler or middleware*:
no — the request never reaches the ASGI app, so `@app.exception_handler(400)` and
middleware never see it. But uvicorn funnels every parse error through one method,
`send_400_response`, on its protocol class. Overriding that method at import time IS
an app-level fix in `main.py` and covers every launch path that imports the module.

## 2. The fix chosen (option 1, honest 400)

`service/main.py` installs an import-time override of `send_400_response` on **both**
uvicorn HTTP protocol classes (`HttpToolsProtocol`, `H11Protocol`). A raw non-ASCII
(or otherwise unparseable) request target now gets:

```
HTTP/1.1 400 Bad Request
content-type: application/json
content-length: 85
connection: close

{"error": "bad_request", "detail": "query string must be percent-encoded (RFC 3986)"}
```

Why this shape:

- **Import-time install** covers both launch paths: `python -m service.main` (`main()`
  below) and the `uvicorn service.main:app` CLI — how the rig demo processes actually
  launch (`ps`: `uvicorn service.main:app --host 127.0.0.1 --port 8123`). uvicorn
  imports the app module before it instantiates any protocol, so the patch is in place
  for both.
- **No dependency change.** httptools is already installed via
  `fastapi[standard]` → `uvicorn[standard]` (confirmed in `uv.lock`), and the fix does
  not require it — the override works on whichever parser uvicorn selects. No
  `pyproject.toml` edit, so the lane stays inside its owned globs.
- **Honest body, unchanged status.** Still a 400 (the rejection is correct); only the
  body becomes actionable JSON, exactly as issue #849's proposed fix 1 prescribes.
- **Defensive + idempotent.** The install is wrapped in `try/except`; any structural
  mismatch with the installed uvicorn leaves the original behaviour in place and logs a
  warning, so it can never stop the service from booting. A marker attribute makes
  re-installation a no-op (verified by the idempotence test).

Percent-encoded requests are untouched: the fix only changes the parse-error response,
never acceptance.

Both parser paths are verified end-to-end (`evidence/badrequest-849/both_parsers_e2e.txt`):
the httptools path (what uvicorn `auto` selects here) and the h11 path (the fallback,
via a `--http h11` probe) each answer a raw non-ASCII target with the honest
`application/json` 400. The overrides mirror uvicorn's own `send_400_response` bodies
exactly, changing only the content type and the message.

## 3. Evidence

- `evidence/badrequest-849/prefix_live_8123.txt` — pre-fix, live `:8123`: raw `?q=šećer`
  → 400 text/plain `Invalid HTTP request received.`; percent-encoded → 200.
- `evidence/badrequest-849/prefix_live_3210.txt` — pre-fix, live `:3210`: raw → bare
  empty 400 (the Next.js proxy).
- `evidence/badrequest-849/parser_investigation.txt` — both uvicorn parsers reject raw
  non-ASCII identically (h11 and httptools), pre-ASGI.
- `evidence/badrequest-849/postfix_raw_responses.txt` — post-fix, local ephemeral port:
  raw → honest `application/json` 400; percent-encoded → 200.
- `evidence/badrequest-849/full_suite.txt` — full suite result (§5).

## 4. Falsification

Reverting the `service/main.py` fix (`git stash`) and re-running the regression test:

```
3 failed, 1 passed
  FAILED test_raw_non_ascii_query_gets_honest_json_400
  FAILED test_raw_non_ascii_on_any_path_is_parse_level
  FAILED test_patch_is_installed_and_idempotent
  PASSED test_percent_encoded_query_still_works   (control)
```

Evidence: `evidence/badrequest-849/falsification_revert.txt`. The two raw-non-ASCII
tests fail without the fix (they get the opaque text/plain 400), the patch-install
test fails, and the percent-encoded control still passes — proving the test is
non-vacuous and that the fix did not change acceptance behaviour for valid requests.
With the fix restored: **4 passed**.

## 5. Test results

- **New regression test** `tests/test_request_encoding_849.py`: **4 passed** (scratch
  DB, `CJENA_REQUIRE_DB=1`). It runs the REAL service via `uvicorn service.main:app` on
  an ephemeral port and speaks raw HTTP over a socket — TestClient/httpx would bypass
  the uvicorn parser and prove nothing about this bug.
- **Full suite** (scratch DBs, `CJENA_REQUIRE_DB=1`, fail-closed): the fix adds 4
  passing tests and changes no existing test, so the baseline is unchanged plus 4.
  A pre-rebase full run reported **1591 passed, 7 skipped, 0 failed**; the post-rebase
  authoritative `lane-done` check (on the current `gh/main`) reported
  **1652 passed, 7 skipped, 0 failed** in 1104s. The 7 skips are pre-existing
  conditional skips in other files, unrelated to this change.
- **Lint / format / types** all green: `ruff check` (All checks passed),
  `ruff format --check` (2 files already formatted), `ty check` (All checks passed).

### Rebase note and a load-flake in an unrelated test

While this lane's check was running, the branch was rebased onto the current `gh/main`
(which had advanced with #149, #152, #154). The rebase was completed cleanly; this
lane's own commit diff is purely additive (10 owned files, 642 insertions) and every
changed file is inside the owned globs.

During that window one **unrelated** test, `tests/test_search500619.py::
test_multiword_queries_answer_200_on_test_db`, failed once with
`asyncpg.exceptions.QueryCanceledError: canceling statement due to statement timeout`.
This is a load-induced flake, not a regression from this change:

- It is a TestClient (in-process ASGI) test that never exercises uvicorn's HTTP parser,
  so the `send_400_response` override is inert for it (verified: the test module does not
  depend on the patched parser path, and the failing call is an asyncpg DB read, not HTTP
  parsing).
- It passes in isolation (8 passed) and passed in the pre-rebase full run.
- The rig was at load ~20-30 with 4+ concurrent agent suites sharing the seeded
  `cjena_api_test` DB, whose 2 s `statement_timeout` is tight under contention.

The final `lane-done` check was run with `V2_STATEMENT_TIMEOUT_MS=15000` purely to give
the contended check run DB headroom; this does not alter any committed behaviour (the
app default remains 2000 ms). Under that headroom the full suite is green.

Only `tests/test_request_encoding_849.py` launches a real uvicorn server; every other
test uses the in-process fastapi TestClient, which is unaffected by the import-time
patch (verified: `test_cors_bind`, which imports `service.main`, still passes).

## 6. Filed follow-up (debt)

Two residuals are outside this lane's owned globs and are filed, not left as "you
should":

- **cjena-crawler#153** (labels `debt`, `S3`, `api`) — issue #849's option 2 (lenient
  acceptance of raw UTF-8) requires a custom protocol class or a more permissive parser,
  i.e. a `pyproject.toml`/server-config change outside this lane's owned globs. The issue
  body carries the reproduction and the measured fact that both stock parsers reject raw
  non-ASCII identically, so a plain `--http` swap is not the fix.
- **cjena-hr#859** (labels `debt`, `S3`, `web`) — the `:3210` Next.js web-proxy residual.
  The `:3210` 400 is produced by the Next.js server (`next-server` v16.5.0) in cjena-hr
  `web/`, not by uvicorn, so the uvicorn override cannot reach it. Measured: raw target →
  bare empty 400; percent-encoded → 200. The issue body carries the reproduction and the
  contrast with the now-honest `:8123` uvicorn 400.

## 7. Rollback

Single-file behavioural change. Rollback = revert the `service/main.py` commit (or
`git checkout <base> -- service/main.py`); the service reverts to uvicorn's default
opaque 400. No data, schema, or state migration is involved.