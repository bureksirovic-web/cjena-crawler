# cjena-crawler #153 — raw (un-percent-encoded) UTF-8 request targets

**Status: IMPLEMENTED** (flag-gated, default OFF, no new dependency).
Issue: bureksirovic-web/cjena-crawler#153 (S3 debt, follow-up to #849).
Decision: **option (a) — pre-parser rewriter**, not a permissive-parser dependency.

## 1. Reproduction (step 1) — confirmed

Both uvicorn HTTP parsers reject `GET /v2/search?q=<raw UTF-8 šećer>` at
HTTP-parse level, before the ASGI app runs; the percent-encoded control
returns 200. With #849's override in place the 400 is now the honest JSON
one (this is the current default behaviour). Evidence:
`evidence/rawutf8-153/repro_output.txt` (script: `repro_reject.py`; real
service on ephemeral ports, scratch DB, raw HTTP over a socket; live ports
:3210/:8123/:8125 untouched).

```
parser=h11      raw -> 400 application/json {"error":"bad_request",...}
                encoded -> 200
parser=httptools raw -> 400 application/json {"error":"bad_request",...}
                 encoded -> 200
```

Root cause: h11 and httptools (llhttp) both implement RFC 3986/Octet strict
request-target parsing; a byte >= 0x80 in the target is a parse error, and
the error surfaces from `data_received` before any ASGI middleware can see it.

## 2. Assessment of the two directions (step 2)

### (b) Permissive parser dependency — prior art per AGENTS.md P23b

Question: does a maintained, drop-in permissive ASGI HTTP parser exist?

Empirical probe (raw socket, minimal ASGI echo app, ephemeral ports; scripts
in `evidence/rawutf8-153/`):

| server | raw non-ASCII target |
|--------|----------------------|
| uvicorn + h11 / + httptools (repo deps, 0.34.2) | 400 |
| daphne (Twisted) | 400, bare empty body |
| hypercorn | 400 |
| granian (Rust, http-parser-rs) | **200** — accepts and echoes the raw query |

Repo metadata (gh api, 2026-12-08): uvicorn 11,284★ BSD-3 (latest 0.56.0,
2026-12-07); httptools 1,333★ MIT (pushed 2026-10-09); h11 575★ MIT
(pushed 2025-04-24); hypercorn 1,623★ MIT; daphne 2,689★ BSD-3;
granian 5,828★ BSD-3 (pushed 2026-12-04). GitHub searches
"asgi http parser language:python" and "lenient http parser language:python":
no maintained standalone permissive ASGI HTTP parser (top hits: 2★/0★/0★
projects). Full table + queries: `evidence/rawutf8-153/prior_art.txt`.

Conclusion for (b): the ONLY server that accepts raw non-ASCII targets is
granian — but granian is a **full ASGI server swap** (Rust binary replacing
uvicorn, its uvloop/websockets config and launch path), not a parser
drop-in. Adopting it for a client-convenience fix would churn the entire
server surface. No maintained permissive *parser* dependency exists.

### (a) Pre-parser rewriter — chosen

Wrap `data_received` on uvicorn's two HTTP protocol classes at import time
(same pattern as #849's `send_400_response` override, so both launch paths —
`python -m service.main` and `uvicorn service.main:app` — are covered).
Until the first CRLF of a connection arrives, bytes are buffered (capped at
64 KiB); then every byte >= 0x80 **in the request line only** is rewritten
to its `%XX` percent-encoding before the strict parser sees it. Headers and
bodies pass through untouched.

Invasiveness: ~80 non-comment lines in `service/main.py`, no new dependency,
works identically for both parsers (it sits below both of them, at the
protocol boundary). Default OFF via env `CJENA_RAW_UTF8_TARGETS`, so strict
+ honest-400 behaviour is unchanged for every existing client.

### Security surface

- **No request-line/header injection**: the rewrite only transforms bytes
  >= 0x80, and only within the first line. CR, LF, space and `%` are ASCII
  and pass through unchanged, so line structure cannot be altered; an
  already-percent-encoded target is pure ASCII and passes through
  bit-identical (no double-encoding). The output is strictly *more* valid
  than the input; all other validation (framing, headers, body, method) is
  still done by the unmodified parser.
- **No unbounded buffering**: a request line with no CRLF falls back to
  passing the bytes through as-is after 64 KiB (the parser then rejects —
  honest 400 — and the buffer stays bounded).
- **Bodies never touched**: verified by test — a POST body carrying raw UTF-8
  arrives byte-intact (Pydantic 422 echoes `šećer` verbatim).

## 3. Decision and implementation (step 3)

Implemented. Gating: `CJENA_RAW_UTF8_TARGETS` (truthy: 1/true/yes/on).
Default OFF → byte-identical behaviour to today.

Known limitation (documented in code): only the **first** request line of a
connection is rewritten; pipelined/keep-alive follow-up requests with raw
non-ASCII still get the honest 400. Re-arming per request would require
re-implementing message framing — not worth it for a first-line guarantee.

### Test results

`tests/test_rawutf8_153.py` — 13 tests, all pass:

- flag ON (httptools AND h11): raw `?q=šećer` → 200; request line split
  across TCP segments (mid multi-byte char) → 200; percent-encoded control → 200.
- flag ON: POST body with raw UTF-8 byte-intact (422 echo = `šećer`).
- flag OFF (default): raw target still gets the #849 honest JSON 400;
  percent-encoded still 200.
- unit tests: `percent_encode_raw_bytes` semantics (ASCII/CR/LF/space/`%`
  untouched; no double-encoding), flag parsing (default OFF), install
  idempotence (no wrapper stacking on reload).

Regression: `tests/test_request_encoding_849.py` — 4/4 pass (flag OFF keeps
#849 behaviour). Lint/format/typecheck green (`ruff check`, `ruff format
--check`, `ty check`).

**Falsification** (`evidence/rawutf8-153/falsification.txt`): commenting out
the `_install_raw_utf8_acceptance()` call → the 5 fix-dependent tests fail
(raw → 200 tests, chunk-split, idempotence); the 8 controls (flag-OFF honest
400, percent-encoded, body integrity, pure unit tests) still pass. Installer
restored → 13/13.

### Full suite

`CJENA_REQUIRE_DB=1 uv run pytest -q` → **1710 passed, 5 failed, 6 skipped**
(10:20). The 5 failures are **pre-existing** (verified identical on the
stashed baseline): `test_search_relevance_128` (2), `test_search_trgm` (1),
`test_v2_nobrand_785` (1), `test_search_trgm::test_live_issue_queries_...` —
all live-DB statement-timeout/data-dependent tests using TestClient (which
bypasses the uvicorn parser entirely), unrelated to this change. No new
failures introduced.

## 4. Residuals / follow-ups

- The :3210 web proxy (cjena-hr `web/`, Next.js) shares the root cause and
  was already filed as cjena-hr#859; if raw-UTF-8 acceptance is ever enabled
  there, parity should be checked (this repo's fix does not reach it).
- If the flag is ever turned on in production, the demo/systemd units need
  `Environment=CJENA_RAW_UTF8_TARGETS=1`; until then nothing changes.

## Owned files touched

`service/main.py`, `tests/test_rawutf8_153.py`, `rawutf8-153-report.md`,
`evidence/rawutf8-153/*`. No other file modified; no live ports or live DB
touched.