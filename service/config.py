import os
from typing import TYPE_CHECKING

from dotenv import load_dotenv

if TYPE_CHECKING:
    from service.db.base import Database
    from service.db.reg import RegisterDatabase
    from service.db.ro import ReadOnlyDatabase

load_dotenv()


class Settings:
    """Application settings loaded from environment variables."""

    _db: "Database | None" = None
    _v2_db: "ReadOnlyDatabase | None" = None
    _reg_db: "RegisterDatabase | None" = None

    def __init__(self):
        self.version: str = os.getenv("VERSION", "0.1.0")
        self.archive_dir: str = os.getenv("ARCHIVE_DIR", "data")
        self.root_path: str = os.getenv("ROOT_PATH", "/")
        self.base_url: str = os.getenv("BASE_URL", "https://api.cijene.dev")
        # Bind address (issue #57). Default is LOOPBACK ONLY: this project's
        # authorised scope is a rig demo (no VPS, no public launch), and a
        # 0.0.0.0 default would expose uvicorn directly to the whole
        # tailnet/LAN — no edge proxy means no rate limiting at the edge, no
        # TLS termination, and access logs wherever stdout goes. The intended
        # rig shape is loopback behind Caddy. TRADE-OFF: if the demo is
        # currently reached from another machine via the rig's LAN/tailnet IP
        # with a bare `uvicorn service.main:app` launch, that access STOPS
        # working after this change; the operator must then either put Caddy
        # in front (preferred) or widen explicitly with HOST=0.0.0.0 (or a
        # specific interface address). Loopback access on the rig itself is
        # unchanged.
        self.host: str = os.getenv("HOST", "127.0.0.1")
        self.port: int = int(os.getenv("PORT", "8000"))
        self.debug: bool = os.getenv("DEBUG", "false").lower() == "true"
        self.timezone: str = os.getenv("TIMEZONE", "Europe/Zagreb")
        self.redirect_url: str = os.getenv("REDIRECT_URL", "https://cijene.dev")

        # Database configuration
        self.db_dsn: str = os.getenv(
            "DB_DSN",
            "postgresql://postgres:postgres@localhost/cijene",
        )
        self.db_min_connections: int = int(os.getenv("DB_MIN_CONNECTIONS", "5"))
        self.db_max_connections: int = int(os.getenv("DB_MAX_CONNECTIONS", "20"))

        # --- Cjena.hr v2 (public API) configuration — additive, upstream-defaults ---
        # Dedicated read-only DSN for the /v2 router. It MUST point at the
        # SELECT-only role (cjena_ro); falling back to DB_DSN keeps single-DSN
        # deployments working. Never set this to cjena_rw.
        # NO fallback to db_dsn (issue #54): a silent fallback would put the
        # public, unauthenticated /v2 API on the WRITER key whenever
        # V2_DB_DSN is forgotten — the worst possible failure direction.
        # An unset V2_DB_DSN makes ReadOnlyDatabase.connect() refuse to start,
        # naming the variable.
        self.v2_db_dsn: str = os.getenv("V2_DB_DSN", "")
        self.v2_db_min_connections: int = int(os.getenv("V2_DB_MIN_CONNECTIONS", "1"))
        self.v2_db_max_connections: int = int(os.getenv("V2_DB_MAX_CONNECTIONS", "10"))
        # Server-side statement timeout for every v2 query (plan-v2 §11).
        self.v2_statement_timeout_ms: int = int(
            os.getenv("V2_STATEMENT_TIMEOUT_MS", "2000")
        )
        # Per-IP sliding-window budget for /v2 (plan-v2 §11 "rate limits").
        self.v2_rate_limit_per_min: int = int(
            os.getenv("V2_RATE_LIMIT_PER_MIN", "120")
        )
        # Honour X-Forwarded-For for the rate-limit key. Off by default so a
        # directly-bound client cannot spoof the header; the edge proxy must
        # set it (see service/ratelimit.py).
        self.trust_x_forwarded_for: bool = (
            os.getenv("TRUST_X_FORWARDED_FOR", "false").lower() == "true"
        )

        # --- Cjena.hr registration (issues #66/#67) — additive ---
        # Dedicated INSERT-only DSN for the registration endpoint, the
        # project's first unauthenticated WRITE surface. It MUST point at
        # the narrow cjena_reg role (INSERT + SELECT on users only); never
        # cjena_rw — a silent fallback would put the full writer credential
        # behind a public form (the #54 shape, from the other direction).
        # NO fallback to db_dsn: an unset REG_DB_DSN makes the endpoint
        # answer 503 naming this variable (and RegisterDatabase.connect()
        # refuses at startup when the variable IS set but unsafe).
        self.reg_db_dsn: str = os.getenv("REG_DB_DSN", "")
        # The role the registration DSN must connect as; verified again
        # post-connect via SELECT current_user (#51 pattern, #66 fix 3).
        self.reg_db_role: str = os.getenv("REG_DB_ROLE", "cjena_reg")
        self.reg_db_statement_timeout_ms: int = int(
            os.getenv("REG_DB_STATEMENT_TIMEOUT_MS", "2000")
        )
        self.reg_db_min_connections: int = int(
            os.getenv("REG_DB_MIN_CONNECTIONS", "1")
        )
        self.reg_db_max_connections: int = int(
            os.getenv("REG_DB_MAX_CONNECTIONS", "5")
        )

        # The upstream lifespan re-executes psql.sql via db.create_tables() on
        # every boot. A SELECT-only role cannot run DDL (infra-config hand-off
        # #1), and the schema is applied out-of-band by ops/apply_schema.sh, so
        # the fork skips that step when this is set. Default false = upstream
        # behaviour unchanged.
        self.skip_create_tables: bool = (
            os.getenv("SKIP_CREATE_TABLES", "false").lower() == "true"
        )

        # --- CORS (issue #57) ---
        # Comma-separated list of allowed origins; "*" permits any origin.
        # The public API is unauthenticated (/v2) or authenticates with an
        # Authorization HEADER, not cookies (/v1), so it needs NO credentialed
        # CORS: credentials default OFF. With allow_credentials=True and a
        # wildcard origin, Starlette reflects the request's Origin whenever
        # the request carries a cookie — effectively "any website on the
        # internet may make credentialed cross-origin requests" (measured
        # against Starlette 0.46.2, issue #57). Wildcard + credentials is
        # refused at boot below; an explicit CORS_ORIGINS list is required to
        # turn credentials on.
        self.cors_origins: list[str] = [
            o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()
        ]
        self.cors_allow_credentials: bool = (
            os.getenv("CORS_ALLOW_CREDENTIALS", "false").lower() == "true"
        )
        if self.cors_allow_credentials and "*" in self.cors_origins:
            raise ValueError(
                "CORS_ALLOW_CREDENTIALS=true requires an explicit CORS_ORIGINS "
                "list: wildcard '*' + credentials is the issue-#57 "
                "misconfiguration (any website could make credentialed "
                "cross-origin requests). Set CORS_ORIGINS to the deploying "
                "site(s), or leave credentials off (default)."
            )

    def get_v2_db(self) -> "ReadOnlyDatabase":
        """Get the read-only database pool used by the /v2 router."""
        from service.db.ro import ReadOnlyDatabase

        if self._v2_db is None:
            self._v2_db = ReadOnlyDatabase(
                self.v2_db_dsn,
                statement_timeout_ms=self.v2_statement_timeout_ms,
                min_size=self.v2_db_min_connections,
                max_size=self.v2_db_max_connections,
            )

        return self._v2_db

    def get_reg_db(self) -> "RegisterDatabase":
        """Get the INSERT-only registration pool (issues #66/#67)."""
        from service.db.reg import RegisterDatabase

        if self._reg_db is None:
            self._reg_db = RegisterDatabase(
                self.reg_db_dsn,
                expected_role=self.reg_db_role,
                statement_timeout_ms=self.reg_db_statement_timeout_ms,
                min_size=self.reg_db_min_connections,
                max_size=self.reg_db_max_connections,
            )

        return self._reg_db

    def get_db(self) -> "Database":
        """
        Get the database instance based on the configured settings.

        This method initializes the singleton database connection
        if it hasn't been done yet, and returns the instance.

        Returns:
            An instance of the Database subclass based on the DSN.

        """
        from service.db.base import Database

        if self._db is None:
            self._db = Database.from_url(
                self.db_dsn,
                min_size=self.db_min_connections,
                max_size=self.db_max_connections,
            )

        return self._db


settings = Settings()
