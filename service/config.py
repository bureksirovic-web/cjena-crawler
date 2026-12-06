import os
from typing import TYPE_CHECKING

from dotenv import load_dotenv

if TYPE_CHECKING:
    from service.db.base import Database
    from service.db.ro import ReadOnlyDatabase

load_dotenv()


class Settings:
    """Application settings loaded from environment variables."""

    _db: "Database | None" = None
    _v2_db: "ReadOnlyDatabase | None" = None

    def __init__(self):
        self.version: str = os.getenv("VERSION", "0.1.0")
        self.archive_dir: str = os.getenv("ARCHIVE_DIR", "data")
        self.root_path: str = os.getenv("ROOT_PATH", "/")
        self.base_url: str = os.getenv("BASE_URL", "https://api.cijene.dev")
        self.host: str = os.getenv("HOST", "0.0.0.0")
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
        # The upstream lifespan re-executes psql.sql via db.create_tables() on
        # every boot. A SELECT-only role cannot run DDL (infra-config hand-off
        # #1), and the schema is applied out-of-band by ops/apply_schema.sh, so
        # the fork skips that step when this is set. Default false = upstream
        # behaviour unchanged.
        self.skip_create_tables: bool = (
            os.getenv("SKIP_CREATE_TABLES", "false").lower() == "true"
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
