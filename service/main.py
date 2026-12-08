from contextlib import asynccontextmanager
import json
import logging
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
