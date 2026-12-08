from contextlib import asynccontextmanager
import json
import logging
import os
import re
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
# Issue #153: OPT-IN lenient acceptance of raw (un-percent-encoded) UTF-8
# request targets — the "option 2" debt filed from #849.
#
# #849 made the parse-error 400 honest; this goes further and actually ACCEPTS
# raw UTF-8 query bytes (?q=šećer) instead of rejecting them.
#
# Measured (evidence/lenient-utf8-153/): no uvicorn HTTP parser config accepts
# raw non-ASCII in the request target — httptools raises "Invalid char in url
# query" and its set_dangerous_leniencies() exposes no URL-char leniency
# (only lenient_data_after_close / lenient_version); h11 raises "illegal
# request line". Upstream has no built-in lenient mode either (open uvicorn PR
# Kludex/uvicorn#3201). So acceptance must happen BEFORE the parser sees the
# bytes: a wrapper around data_received — the single method both uvicorn
# protocol classes feed socket bytes through — percent-encodes the raw (>=0x80)
# bytes of an origin-form request TARGET and hands the rewritten line to the
# untouched parser. Percent-encoding each raw byte as %XX is exactly what
# RFC 3986 prescribes and what starlette/FastAPI percent-decodes back to the
# original UTF-8, so the app receives ?q=šećer unchanged.
#
# Gating: environment flag CJENA_LENIENT_UTF8_TARGET (default OFF). With the
# flag off, nothing is installed and the strict + honest-400 behaviour of #849
# is bit-for-bit unchanged. With the flag on, percent-encoded requests are
# unaffected either way: an already-encoded target contains no raw >=0x80
# bytes, so the rewrite is a no-op on it.
#
# The wrapper is installed at IMPORT time, mirroring #849, which covers every
# launch path that imports this module (`python -m service.main` and
# `uvicorn service.main:app`). It is idempotent and defensive: any structural
# mismatch (non-origin-form target, malformed line, oversized chunk, unknown
# uvicorn internals) leaves the bytes untouched and the current behaviour in
# place, and logs a warning instead of stopping the service from booting.
# No new dependency is added.
# ---------------------------------------------------------------------------

_LENIENT_UTF8_ENV = "CJENA_LENIENT_UTF8_TARGET"
_LENIENT_TRUE_VALUES = ("1", "true", "yes", "on")

# An origin-form request line: METHOD SP /target SP HTTP/version CRLF. Only
# this exact shape is ever rewritten; anything else passes through untouched
# (CONNECT/authority-form, absolute-form, OPTIONS *, malformed lines).
_LENIENT_REQUEST_LINE_RE = re.compile(
    rb"^([A-Z]+) (/[^\s]*) (HTTP/[0-9]\.[0-9])(\r?\n)$"
)

# A request line longer than this without a newline is not something we can
# rewrite safely; hand it through untouched (strict behaviour).
_LENIENT_MAX_LINE_BYTES = 65536


def _lenient_utf8_target_enabled() -> bool:
    """True when CJENA_LENIENT_UTF8_TARGET asks for lenient acceptance."""
    return os.environ.get(_LENIENT_UTF8_ENV, "").strip().lower() in _LENIENT_TRUE_VALUES


def _percent_encode_raw_bytes(target: bytes) -> bytes:
    """Percent-encode every raw (>= 0x80) byte of a request target.

    ASCII bytes (including any existing %XX triples) pass through unchanged,
    so the rewrite is a no-op on already-valid targets.
    """
    out = bytearray()
    for byte in target:
        if byte >= 0x80:
            out += b"%%%02X" % byte
        else:
            out.append(byte)
    return bytes(out)


def _lenient_rewrite_request_line(line: bytes) -> bytes:
    """Rewrite one request line if its target carries raw non-ASCII bytes.

    Returns the line unchanged for any structural mismatch — defensive by
    design (#153 never changes behaviour it does not fully understand).
    """
    match = _LENIENT_REQUEST_LINE_RE.match(line)
    if match is None:
        return line
    method, target, version, ending = match.groups()
    if all(byte < 0x80 for byte in target):
        return line  # already valid ASCII; the parsers accept it as-is
    return method + b" " + _percent_encode_raw_bytes(target) + b" " + version + ending


def _lenient_data_received(orig: Any) -> Any:
    """Wrap a uvicorn protocol's data_received with the #153 rewrite.

    The request line can straddle socket chunks, so bytes are held until the
    first newline arrives; the line is then rewritten (or left untouched) and
    the whole buffered chunk is handed to the original method in one call.
    A connection that never completes a request line within
    _LENIENT_MAX_LINE_BYTES gives up rewriting and passes everything through.
    """

    def data_received(self: Any, data: bytes) -> None:
        pending = getattr(self, "__cjena153_pending", b"")
        if pending:
            data = pending + data
        newline = data.find(b"\n")
        if newline < 0:
            if len(data) <= _LENIENT_MAX_LINE_BYTES:
                self.__cjena153_pending = data
                return
            orig(self, data)  # oversized: not a line we can rewrite safely
            return
        self.__cjena153_pending = b""
        line, rest = data[: newline + 1], data[newline + 1 :]
        orig(self, _lenient_rewrite_request_line(line) + rest)

    return data_received


def _install_lenient_utf8_target() -> None:
    """Install the #153 lenient raw-target acceptance when the flag is on.

    Patches ``data_received`` — the single method both uvicorn HTTP protocol
    classes feed socket bytes through — on whichever classes the installed
    uvicorn provides (httptools, which ``auto`` picks when httptools is
    importable, and h11, the fallback parser). Idempotent and defensive: a
    structural mismatch with the installed uvicorn leaves the original
    behaviour in place and logs a warning; it never stops the service from
    booting. With the flag off (the default) nothing is patched at all.
    """
    if not _lenient_utf8_target_enabled():
        return

    installed = False

    # httptools implementation (the parser uvicorn "auto" selects here).
    try:
        from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

        if not getattr(HttpToolsProtocol.data_received, "__cjena153__", False):
            HttpToolsProtocol.data_received = _lenient_data_received(
                HttpToolsProtocol.data_received
            )
            HttpToolsProtocol.data_received.__cjena153__ = True  # type: ignore[attr-defined]
        installed = True
    except Exception as exc:  # pragma: no cover - defensive
        logging.warning(
            "issue #153: could not install lenient raw-target acceptance on "
            "httptools (%s); keeping uvicorn's strict parse behaviour",
            exc,
        )

    # h11 implementation (fallback parser; also what --http h11 selects).
    try:
        from uvicorn.protocols.http.h11_impl import H11Protocol

        if not getattr(H11Protocol.data_received, "__cjena153__", False):
            H11Protocol.data_received = _lenient_data_received(
                H11Protocol.data_received
            )
            H11Protocol.data_received.__cjena153__ = True  # type: ignore[attr-defined]
        installed = True
    except Exception as exc:  # pragma: no cover - defensive
        logging.warning(
            "issue #153: could not install lenient raw-target acceptance on "
            "h11 (%s); keeping uvicorn's strict parse behaviour",
            exc,
        )

    if not installed:
        logging.warning(
            "issue #153: no uvicorn HTTP protocol found to patch; raw "
            "non-ASCII request targets will keep the strict #849 honest 400"
        )


_install_lenient_utf8_target()

db = None if settings.public_mode else settings.get_db()
v2_db = settings.get_v2_db()
# Registration pool (issue #66): built here, connected in the lifespan only
# when REG_DB_DSN is set. The object is never pinned by the router — the
# endpoint resolves settings.get_reg_db() per request, so tests can rebind.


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


def main():
    log_level = logging.DEBUG if settings.debug else logging.INFO
    logging.basicConfig(level=log_level)
    uvicorn.run(
        "service.main:app",
        host=settings.host,
        port=settings.port,
        log_level=log_level,
        reload=settings.debug,
        proxy_headers=False,  # Rate limiting must see the actual socket peer.
    )


if __name__ == "__main__":
    main()
