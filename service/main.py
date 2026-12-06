from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.exceptions import HTTPException
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

from service.routers import v0, v1, v2
from service.config import settings

db = settings.get_db()
v2_db = settings.get_v2_db()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan context manager to handle startup and shutdown events."""
    await db.connect()
    if settings.skip_create_tables:
        # Cjena.hr fork: the schema is applied out-of-band (ops/apply_schema.sh)
        # and the API may run as the SELECT-only role, which cannot execute
        # DDL. SKIP_CREATE_TABLES=1 skips the upstream boot-time psql.sql run.
        logging.info("SKIP_CREATE_TABLES set: not running db.create_tables()")
    else:
        await db.create_tables()
    await v2_db.connect()
    yield
    await v2_db.close()
    await db.close()


app = FastAPI(
    title="Cijene API",
    description="Service for product pricing data by Croatian grocery chains",
    version=settings.version,
    debug=settings.debug,
    root_path=settings.root_path,
    lifespan=lifespan,
    openapi_components={
        "securitySchemes": {"HTTPBearer": {"type": "http", "scheme": "bearer"}}
    },
)

# CORS (issue #57): the API is public and unauthenticated — credentialed CORS
# is OFF by default (service/config.py). Origins are configurable via
# CORS_ORIGINS; methods and headers are limited to what the routes actually
# use (every route is GET; /v1 authenticates with an Authorization header).
# The previous wildcard-everything + allow_credentials=True combination let
# any website make credentialed cross-origin requests the moment a cookie
# ever appeared (Starlette reflects the Origin for cookie-bearing requests —
# measured on Starlette 0.46.2, see cors-fix-report.md).
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=settings.cors_allow_credentials,
    allow_methods=["GET"],
    allow_headers=["Authorization"],
)

# Include versioned routers
app.include_router(v0.router, prefix="/v0")
app.include_router(v1.router, prefix="/v1")
# Cjena.hr public read-only API (unauthenticated, cjena_ro, rate-limited).
app.include_router(v2.router, prefix="/v2")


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
    )


if __name__ == "__main__":
    main()
