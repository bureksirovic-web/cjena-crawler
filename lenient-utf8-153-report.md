# lenient-utf8-153 — opt-in lenient acceptance of raw UTF-8 request targets

**Verdict: DONE, locally. No blockers, no new dependencies.**
`CJENA_LENIENT_UTF8_TARGET` (default OFF) makes uvicorn accept raw
(un-percent-encoded) UTF-8 bytes in a request target; with the flag off (the
default) the strict + honest-400 behaviour of #849 is unchanged. All 16 tests
(new #153 suite + existing #849 suite) pass; ruff clean. Committed locally on
`lane/lenient-utf8-153`; NOT pushed (CI reserved, operator hold).

Issue: bureksirovic-web/cjena-crawler#153 (S3 debt, follow-up to merged #849).
Lane: `lenient-utf8-153`, worktree
`/home/tomi/worktrees/cjena-crawler/lenient-utf8-153`.
Owned files touched: `service/main.py`, `tests/test_lenient_utf8_153.py`,
`lenient-utf8-153-report.md`, `evidence/lenient-utf8-153/*`. Nothing else.

## 1. Prior art (rule P23b)

Queries run (web_search + GitHub API, 2026-12-08):

- `"uvicorn raw non-ASCII request target 400"` (web) — no direct hits; MDN
  400/percent-encoding reference pages only.
- `"h11 lenient request target utf8"` (web) — no direct hits.
- `"httptools accept raw utf8 query string"` (web) — no direct hits.
- `gh search issues "uvicorn non-ascii request target"` — top hits below.
- `gh search issues "h11 utf8 request target"` — noise (unrelated repos).
- `gh api search/repositories?q=lenient http parser utf8` — empty.
- `gh api search/repositories?q=http parser lenient language:python` — empty.

Top 3 hits (gh-api stars / last push / licence):

| Hit | Stars | Last push | Licence | Relevance |
|---|---|---|---|---|
| [encode/uvicorn](https://github.com/encode/uvicorn) (open PR [#3201](https://github.com/Kludex/uvicorn/pull/3201) "Don't crash on HEAD requests with a non-ASCII target in the zttp protocol") | 11,284 | 2026-12-07 (release 0.56.0, 2026-12-07) | BSD-3-Clause | Upstream is aware of non-ASCII targets; **no built-in lenient mode exists** — the PR is open, not merged. Confirms a custom wrapper is the current path. |
| [Kludex/zttp](https://github.com/Kludex/zttp) (issue [#285](https://github.com/Kludex/zttp/issues/285) "Add an opt-in setting to reject non-ASCII request targets") | 63 | 2026-12-08 | BSD-3-Clause | Precedent for exactly our shape: an **opt-in flag** governing non-ASCII request-target acceptance in the successor HTTP library. |
| [nodejs/llhttp](https://github.com/nodejs/llhttp) (the parser httptools wraps) | 1,954 | 2026-12-07 | MIT | The actual parser rejecting raw URL bytes ("Invalid char in url query"); its leniency knobs were checked (below) — none cover URL characters. |

No off-the-shelf lenient parser/flag was found that fits without a dependency
change, so per P23b the BUILD branch applies: a thin wrapper in owned code
(`service/main.py`), no new package.

## 2. Investigation (measured, evidence/lenient-utf8-153/parser_investigation.txt)

uvicorn 0.34.2, h11 0.16.0, httptools 0.6.4 (this worktree's `.venv`):

- **h11**: `receive_data` buffers; the raise happens at `next_event()` (uvicorn
  `handle_events()`): `RemoteProtocolError: illegal request line`.
- **httptools**: `HttpParserInvalidURLError: Invalid char in url query` at
  `feed_data`.
- **httptools `set_dangerous_leniencies()`** exposes only
  `lenient_data_after_close` and `lenient_version`; no URL-char leniency
  (probed: `lenient_quotes`, `lenient_spaces`, `lenient_responses`,
  `lenient_header_spaces` all absent).

So no parser config accepts raw non-ASCII targets: acceptance must happen
**before** the parser sees the bytes.

## 3. Implementation (service/main.py, +174 lines, mirroring the #849 pattern)

- Gate: env var `CJENA_LENIENT_UTF8_TARGET`; truthy = `1/true/yes/on`
  (case-insensitive, whitespace-trimmed). **Default OFF → nothing is
  installed at all**; the #849 strict + honest-400 path is bit-for-bit
  unchanged (also asserted by tests).
- Mechanism: import-time override of `data_received` — the single method both
  uvicorn protocol classes (`HttpToolsProtocol`, `H11Protocol`) feed socket
  bytes through — which rewrites an **origin-form request line**
  (`METHOD SP /target SP HTTP/x.y CRLF`) whose target carries raw `>=0x80`
  bytes by percent-encoding each raw byte as `%XX`, then hands the whole
  buffer to the untouched original method. Percent-encoding each raw byte is
  exactly what RFC 3986 prescribes and what starlette/FastAPI percent-decodes
  back to the original UTF-8, so the app receives `?q=šećer` unchanged.
- Defensive by design: any structural mismatch (absolute/authority/asterisk
  forms, lowercase method, malformed version, non-request-line garbage,
  request line split across socket chunks, line > 64 KiB) leaves the bytes
  untouched → current behaviour in place; install failures log a warning and
  never stop boot. Idempotent (`__cjena153__` marker), so re-import does not
  double-stack. Already-encoded targets contain no raw `>=0x80` bytes, so the
  rewrite is a no-op on them — percent-encoded requests are unaffected.
- **No new dependency**: no pyproject.toml / uv.lock change (not owned; not
  needed).

## 4. Tests (tests/test_lenient_utf8_153.py, 12 tests)

Unit (pure, no DB): percent-encode round-trip; rewrite fires only on
well-formed origin-form lines with raw bytes and passes every mismatch shape
through untouched; flag parsing (default unset = strict); install is gated
(off = no patch), idempotent, and restorable.

E2E (real `uvicorn service.main:app` subprocess against a per-run scratch DB,
raw HTTP over a socket — the #849 test pattern; both parsers via
`--http httptools|h11`):

1. **flag on**: raw `?q=šećer` target → **200** (both parsers).
2. **flag on**: percent-encoded target → **200** (unaffected, both parsers).
3. **flag on, decode proof**: raw bytes in a query *value* reach the ASGI app
   decoded — `/v2/search/?q=x&limit=<raw šećer>` → 422 with FastAPI echoing
   the exact decoded string `"šećer"` (validation runs before any DB access,
   so the empty scratch DB suffices).
4. **flag off (default)**: raw target → the #849 honest JSON 400
   (`{"error":"bad_request","detail":"query string must be percent-encoded
   (RFC 3986)"}`), unchanged.
5. **flag off**: percent-encoded → 200.

## 5. Local checks (actual output)

- `uv sync --frozen` — OK (worktree `.venv` created, exit 0).
- `pytest tests/test_lenient_utf8_153.py tests/test_request_encoding_849.py`
  — **16 passed in 22.57s** (12 new + 4 existing #849), re-run after ruff
  format: **16 passed in 28.77s**.
- `ruff check service/main.py tests/test_lenient_utf8_153.py` — All checks
  passed. `ruff format --check` — 2 files already formatted (after running
  `ruff format` on the new test file).
- E2E matrix across flag × parser (evidence/lenient-utf8-153/e2e_matrix.txt):
  flag OFF → raw 400 / encoded 200 on both parsers; flag ON → raw 200 /
  encoded 200 / decoded-422 on both parsers.

## 6. Blockers

None. No dependency was added; pyproject.toml and uv.lock untouched.

## 7. Notes

- No new UI strings: the change is parse-layer only; the honest-400 body is
  the existing #849 ASCII English string. Nothing to add to web/STRINGS-TODO.md.
- Legal canon NN 132/2026 not implicated (no client/member data; public API
  parse behaviour only).
- Rollback: unset `CJENA_LENIENT_UTF8_TARGET` (default) — behaviour reverts
  to strict + honest-400 with no redeploy artifact change; or revert the
  commit `lane/lenient-utf8-153` head locally.
- Not pushed, PR not opened (CI reserved, operator hold). lane-done not run.