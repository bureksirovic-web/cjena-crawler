from contextlib import asynccontextmanager
import json
import logging
import os
from datetime import date, datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.exceptions import HTTPException
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

from service.routers import v2, users
from service.config import settings

# ---------------------------------------------------------------------------
# Issue #849: make the 400 for raw (un-percent-encoded) non-ASCII request
# targets honest.
#
# Measured (badrequest-849-report.md): uvicorn's HTTP parsers — h11 AND
# httptools alike — reject a request line whose target contains raw non-ASCII
# bytes (invalid per RFC 3986) and answer their own opaque 400 ("Invalid HTTP
# request received.", text/plain) BEFORE the ASGI app is invoked, so an
# app-level exception handler or middleware cannot see it. The rejection is
# correct; the silence is the bug: clients (curl, scripts, hand-built
# integrations sending ?q=šećer raw) get no hint that they must
# percent-encode.
#
# Fix: override send_400_response — the single method both uvicorn protocol
# classes call on a parse error — so the 400 carries a JSON body telling the
# client what to fix. The override is installed at IMPORT time, which covers
# every launch path that imports this module: `python -m service.main`
# (main() below) and the `uvicorn service.main:app` CLI (how the rig demo
# processes launch), because uvicorn imports the app module before it
# instantiates any protocol. No parser swap is needed: both parsers reject
# raw non-ASCII identically, and httptools is already installed via
# fastapi[standard] -> uvicorn[standard], so no dependency change is
# required. The override is idempotent and defensive: any structural
# mismatch with the installed uvicorn leaves the original behaviour in
# place and logs a warning.
# ---------------------------------------------------------------------------

_HONEST_400_BODY = json.dumps(
    {
        "error": "bad_request",
        "detail": "query string must be percent-encoded (RFC 3986)",
    }
).encode("utf-8")


def _honest_400_httptools(status_line: bytes) -> Any:
    """Build a send_400_response for uvicorn's HttpToolsProtocol (#849).

    Same wire shape as uvicorn's own httptools send_400_response (status
    line + the server's default headers), but with an application/json
    content type and the honest body instead of the opaque text/plain one.
    """

    def send_400_response(self: Any, msg: str) -> None:
        content = [status_line]
        for name, value in self.server_state.default_headers:
            content.extend([name, b": ", value, b"\r\n"])
        content.extend(
            [
                b"content-type: application/json\r\n",
                b"content-length: "
                + str(len(_HONEST_400_BODY)).encode("ascii")
                + b"\r\n",
                b"connection: close\r\n",
                b"\r\n",
                _HONEST_400_BODY,
            ]
        )
        self.transport.write(b"".join(content))
        self.transport.close()

    return send_400_response


def _honest_400_h11(reason: bytes) -> Any:
    """Build a send_400_response for uvicorn's H11Protocol (#849).

    Same h11 event sequence as uvicorn's own h11 send_400_response, but
    with an application/json content type and the honest body.
    """
    import h11

    def send_400_response(self: Any, msg: str) -> None:
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(_HONEST_400_BODY)).encode("ascii")),
            (b"connection", b"close"),
        ]
        event = h11.Response(status_code=400, headers=headers, reason=reason)
        self.transport.write(self.conn.send(event))
        self.transport.write(self.conn.send(h11.Data(data=_HONEST_400_BODY)))
        self.transport.write(self.conn.send(h11.EndOfMessage()))
        self.transport.close()

    return send_400_response


def _install_honest_bad_request_400() -> None:
    """Point uvicorn's parse-error 400 at the honest JSON body (issue #849).

    Patches ``send_400_response`` — the single method both uvicorn HTTP
    protocol classes call on a request-line parse error — on whichever
    classes the installed uvicorn provides (httptools, which ``auto`` picks
    when httptools is importable, and h11, the fallback parser). Idempotent
    and defensive: a structural mismatch with the installed uvicorn leaves
    the original behaviour in place and logs a warning; it never stops the
    service from booting.
    """
    patched = False

    # httptools implementation (the parser uvicorn "auto" selects here).
    try:
        from uvicorn.protocols.http.httptools_impl import (
            STATUS_LINE,
            HttpToolsProtocol,
        )

        if not getattr(HttpToolsProtocol.send_400_response, "__cjena849__", False):
            HttpToolsProtocol.send_400_response = _honest_400_httptools(
                STATUS_LINE[400]
            )
            HttpToolsProtocol.send_400_response.__cjena849__ = True  # type: ignore[attr-defined]
        patched = True
    except Exception as exc:  # pragma: no cover - defensive
        logging.warning(
            "issue #849: could not install the honest 400 on httptools "
            "(%s); keeping uvicorn's default parse-error response",
            exc,
        )

    # h11 implementation (fallback parser; also what --http h11 selects).
    try:
        from uvicorn.protocols.http.h11_impl import STATUS_PHRASES, H11Protocol

        if not getattr(H11Protocol.send_400_response, "__cjena849__", False):
            H11Protocol.send_400_response = _honest_400_h11(STATUS_PHRASES[400])
            H11Protocol.send_400_response.__cjena849__ = True  # type: ignore[attr-defined]
        patched = True
    except Exception as exc:  # pragma: no cover - defensive
        logging.warning(
            "issue #849: could not install the honest 400 on h11 (%s); "
            "keeping uvicorn's default parse-error response",
            exc,
        )

    if not patched:
        logging.warning(
            "issue #849: no uvicorn HTTP protocol found to patch; raw "
            "non-ASCII request targets will get the opaque default 400"
        )


_install_honest_bad_request_400()

# ---------------------------------------------------------------------------
# Issue #153 (S3 debt, follow-up to #849): OPT-IN acceptance of raw
# (un-percent-encoded) UTF-8 request targets.
#
# Both uvicorn HTTP parsers — h11 and httptools alike — reject a request
# target containing raw non-ASCII bytes at HTTP-parse level, before the ASGI
# app runs (measured: badrequest-849-report.md, re-confirmed in
# evidence/rawutf8-153/repro_output.txt). Issue #849 made that rejection
# honest; #153 asks whether to ALSO accept it (option 2 of #849).
#
# Decision (rawutf8-153-report.md): implement, flag-gated, no new dependency.
# A permissive-parser dependency was checked first per AGENTS.md P23b: no
# maintained ASGI HTTP parser accepts raw non-ASCII targets (uvicorn/h11,
# httptools/llhttp, hypercorn, granian, daphne all reject or match), so the
# only no-new-dependency route is a pre-parser rewriter.
#
# Mechanism: wrap ``data_received`` on BOTH uvicorn HTTP protocol classes at
# import time (same pattern as the #849 send_400_response override, so both
# launch paths are covered). Until the first CRLF of a connection arrives,
# bytes are buffered (capped); then every byte >= 0x80 in the REQUEST LINE
# only is rewritten to its %XX percent-encoding before the strict parser
# sees it. Everything after the request line — headers, body — passes
# through untouched, so POST bodies with raw UTF-8 are never corrupted.
#
# Security sketch: the rewrite only ever transforms bytes >= 0x80, and only
# within the first line. CR, LF and space are ASCII and pass through
# unchanged, so the rewriter cannot inject a request line or header; the
# output is strictly MORE valid than the input as far as the parsers are
# concerned, and every other validation (framing, headers, body) is still
# done by the unmodified parser. An unbounded first line (no CRLF) falls
# back to the original bytes after _RAW_UTF8_MAX_LINE bytes, so the buffer
# cannot be grown without bound by a slow/malicious client.
#
# Gating: env CJENA_RAW_UTF8_TARGETS (truthy: 1/true/yes/on). Default OFF —
# strict + honest-400 behaviour unchanged, so the #849 regression tests and
# every existing client see byte-identical behaviour. Known limitation:
# only the FIRST request line of a connection is rewritten (pipelined or
# keep-alive follow-up requests with raw non-ASCII still get the honest
# 400); re-arming per request would require re-implementing message
# framing, which is not worth it for a first-line-only guarantee.
# ---------------------------------------------------------------------------

RAW_UTF8_FLAG_ENV = "CJENA_RAW_UTF8_TARGETS"
_RAW_UTF8_MAX_LINE = (
    65536  # bytes; a request line longer than this is passed through as-is
)


def raw_utf8_enabled() -> bool:
    """Whether raw (un-percent-encoded) UTF-8 targets are accepted (#153)."""
    return os.environ.get(RAW_UTF8_FLAG_ENV, "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def percent_encode_raw_bytes(line: bytes) -> bytes:
    """Percent-encode every byte >= 0x80 of a request line (issue #153).

    ASCII bytes (including CR, LF, space, '%') pass through unchanged, so
    the rewrite cannot alter line structure or double-encode anything.
    """
    out = bytearray()
    for b in line:
        if b >= 0x80:
            out += b"%%%02X" % b
        else:
            out.append(b)
    return bytes(out)


def _raw_utf8_data_received(original: Any) -> Any:
    """Build a data_received wrapper that rewrites raw non-ASCII (#153)."""

    def data_received(self: Any, data: bytes) -> None:
        done: bool = getattr(self, "_cjena153_done", False)
        if done:
            original(self, data)
            return
        buf: bytes = getattr(self, "_cjena153_buf", b"") + data
        idx = buf.find(b"\r\n")
        if idx < 0:
            if len(buf) > _RAW_UTF8_MAX_LINE:
                # No CRLF after 64 KiB: hand the bytes to the parser as-is;
                # it will reject (honest 400) and the buffer stays bounded.
                self._cjena153_done = True
                self._cjena153_buf = b""
                original(self, buf)
            else:
                self._cjena153_buf = buf
            return
        line, rest = buf[:idx], buf[idx:]
        self._cjena153_done = True
        self._cjena153_buf = b""
        if any(b >= 0x80 for b in line):
            line = percent_encode_raw_bytes(line)
        original(self, line + rest)

    return data_received


def _install_raw_utf8_acceptance() -> None:
    """Install the #153 raw-UTF-8 rewriter when the flag env is truthy.

    Patches ``data_received`` on whichever uvicorn HTTP protocol classes the
    installed uvicorn provides. Idempotent and defensive like the #849
    override: a structural mismatch leaves the original behaviour in place
    and logs a warning; the service always boots.
    """
    if not raw_utf8_enabled():
        return
    patched = False
    for module_path, class_name in (
        ("uvicorn.protocols.http.httptools_impl", "HttpToolsProtocol"),
        ("uvicorn.protocols.http.h11_impl", "H11Protocol"),
    ):
        try:
            import importlib

            cls = getattr(importlib.import_module(module_path), class_name)
            if not getattr(cls.data_received, "__cjena153__", False):
                cls.data_received = _raw_utf8_data_received(cls.data_received)
                cls.data_received.__cjena153__ = True  # type: ignore[attr-defined]
            patched = True
        except Exception as exc:  # pragma: no cover - defensive
            logging.warning(
                "issue #153: could not install the raw-UTF-8 rewriter on %s "
                "(%s); keeping strict parsing",
                class_name,
                exc,
            )
    if not patched:
        logging.warning(
            "issue #153: %s is set but no uvicorn HTTP protocol found to "
            "patch; raw non-ASCII targets will get the honest 400",
            RAW_UTF8_FLAG_ENV,
        )


_install_raw_utf8_acceptance()

db = None if settings.public_mode else settings.get_db()
v2_db = settings.get_v2_db()
# Registration pool (issue #66): built here, connected in the lifespan only
# when REG_DB_DSN is set. The object is never pinned by the router — the
# endpoint resolves settings.get_reg_db() per request, so tests can rebind.


async def _warn_if_search_index_missing() -> None:
    index_name = "idx_chain_products_category_trgm"
    try:
        available = await v2_db.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM pg_catalog.pg_index
                WHERE indexrelid = to_regclass($1)
                  AND indrelid = to_regclass('public.chain_products')
                  AND indisvalid
            )
            """,
            f"public.{index_name}",
        )
    except Exception:
        logging.warning(
            "Could not check the search index %s", index_name, exc_info=True
        )
        return
    if not available:
        logging.warning(
            "Search index %s is missing or invalid; category searches may be slow. "
            "See service/db/migrations/889_search_category_trgm.sql.",
            index_name,
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager to handle startup and shutdown events."""
    reg_db = settings.get_reg_db()
    try:
        if db is not None:
            await db.connect()
            if not settings.skip_create_tables:
                await db.create_tables()
        await v2_db.connect()
        await _warn_if_search_index_missing()
        if settings.reg_db_dsn.strip():
            await reg_db.connect()
        else:
            logging.warning("REG_DB_DSN not set; registration will return HTTP 503")
        yield
    finally:
        await reg_db.close()
        await v2_db.close()
        if db is not None:
            await db.close()


app = FastAPI(
    title="Cijene API",
    description="Service for product pricing data by Croatian grocery chains",
    version=settings.version,
    debug=settings.debug and not settings.public_mode,
    root_path=settings.root_path,
    lifespan=lifespan,
    openapi_components={
        "securitySchemes": {"HTTPBearer": {"type": "http", "scheme": "bearer"}}
    },
)

# The browser uses the same-origin web proxy. CORS is opt-in for API clients.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=settings.cors_allow_credentials,
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type"],
)

# Include versioned routers
if not settings.public_mode:
    from service.routers import v0, v1

    app.include_router(v0.router, prefix="/v0")
    app.include_router(v1.router, prefix="/v1")
# Cjena.hr public read-only API (unauthenticated, cjena_ro, rate-limited).
app.include_router(v2.router, prefix="/v2")
# Cjena.hr registration (issue #66): the first unauthenticated WRITE route.
# Mounted under /v2 so it shares the v2 rate limiter and OpenAPI grouping;
# the write path itself is the INSERT-only cjena_reg pool, never cjena_rw.
app.include_router(users.router, prefix="/v2")


@app.exception_handler(404)
async def custom_404_handler(request: Request, exc: HTTPException):
    """Custom 404 handler with helpful message directing to API docs."""
    return JSONResponse(
        status_code=404,
        content={"detail": "Resource not found. Check documentation at /docs"},
    )


@app.get("/", include_in_schema=False)
async def root():
    """Root endpoint redirects to main website."""
    return RedirectResponse(url=settings.redirect_url, status_code=302)


@app.get("/health", tags=["Service status"])
async def health_check():
    """Health check endpoint."""
    return {"status": "healthy"}


@app.get("/health/ready", tags=["Service status"])
async def readiness_check() -> dict[str, str]:
    """Report ready only when the read-only DB has imported price data.

    ``chain_latest_price`` is the importer-maintained, one-row-per-chain
    summary. Its scalar maximum verifies the pool and exposes the actual data
    date without scanning the large ``prices`` table.
    """
    try:
        data_date = await v2_db.fetchval(
            "SELECT max(latest_price) FROM cjena.chain_latest_price"
        )
    except Exception as exc:
        logging.warning("Readiness database probe failed", exc_info=True)
        raise HTTPException(status_code=503, detail="database is not ready") from exc
    # `latest_price` is a `date` column today (cjena_schema.sql), so asyncpg
    # returns a `datetime.date`. If a future migration switches it to a
    # timestamp, `max()` would return a `datetime` (a `date` subclass) and
    # `.isoformat()` would then carry a spurious time component. Normalize to
    # the pure calendar date so the response stays a date regardless (Luna FIX
    # on PR #236). `datetime` is checked BEFORE the `date` guard because it is
    # a subclass of `date`.
    if isinstance(data_date, datetime):
        data_date = data_date.date()
    if not isinstance(data_date, date):
        raise HTTPException(status_code=503, detail="no imported price data")
    return {"status": "ready", "data_date": data_date.isoformat()}


def main():
    # Documented production launcher (README and the Dockerfile CMDs run
    # `uv run -m service.main`, which executes this function). The bare
    # `uvicorn service.main:app` CLI only imports this module and serves
    # `app` WITHOUT running main(), so it ignores UVICORN_WORKERS and starts
    # a single worker no matter what the setting says (Luna FIX, PR #236):
    # the advertised worker default is real only through this launcher —
    # start the service with `uv run -m service.main` (or pass `--workers`
    # explicitly when using the uvicorn CLI directly). Regression test:
    # tests/test_issue_181_runtime.py pins the uvicorn.run kwargs below.
    log_level = logging.DEBUG if settings.debug else logging.INFO
    logging.basicConfig(level=log_level)
    uvicorn.run(
        # Import string, not the app object: uvicorn can only spawn multiple
        # workers when the app is given as an import string.
        "service.main:app",
        host=settings.host,
        port=settings.port,
        log_level=log_level,
        reload=settings.debug,
        # Uvicorn reload and workers are mutually exclusive. Development
        # keeps its single reloader process; production defaults to one
        # worker (safe default — >1 requires shared/edge rate limiting).
        workers=1 if settings.debug else settings.uvicorn_workers,
        proxy_headers=False,  # Rate limiting must see the actual socket peer.
    )


if __name__ == "__main__":
    main()
