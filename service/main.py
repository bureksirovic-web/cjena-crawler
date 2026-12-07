from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.exceptions import HTTPException
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

from service.routers import v2, users
from service.config import settings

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
