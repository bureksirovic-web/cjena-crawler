import math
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
        # Product photo store root (issue #388, epic #306 item 1). Files
        # live OUTSIDE the repo and outside /tmp:
        #   <PHOTO_ROOT>/<source>/<ean>.<ext>   stored originals
        #   <PHOTO_ROOT>/thumb/<ean>.webp       320 px q75 WebP thumbs
        # The /v2/products/{ean}/photo route streams from here; the fetch
        # helper (crawler/store/photo_store.py) writes here.
        self.photo_root: str = os.getenv("PHOTO_ROOT", "/mnt/e/cjena/photos")
        # Hard budget on the number of directory entries ONE /v0/list
        # request may examine while scanning the archive directory
        # (issue #614 / PR #231, Luna FIX round 4). The bounded heap and
        # the stat() ceiling bound memory and later stats, but NOT the
        # scan itself: without this budget a very large archive
        # directory still made every allowed request walk every entry
        # (readdir yield + suffix check + is_file() on each .zip). The
        # scan stops once this many entries have been examined and the
        # truncation is logged. 20000 covers ~54 years of daily zips
        # plus junk; legitimate archive directories are far smaller.
        self.v0_list_scan_budget: int = int(os.getenv("V0_LIST_SCAN_BUDGET", "20000"))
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
        # Safe default: ONE worker (Luna FIX, PR #236 round 3). The rate
        # limiter is per-process, so per-process limits multiply across
        # workers; raising UVICORN_WORKERS above 1 requires shared or edge
        # rate limiting to be configured first (issue #181 deployment
        # prerequisite). The env override stays available for operators who
        # meet that prerequisite.
        self.uvicorn_workers: int = self._positive_int("UVICORN_WORKERS", "1")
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
        # Pool sizes are per uvicorn worker (issue #181; Luna FIX, PR #236:
        # the stated default is TWO connections per worker, and the default
        # minimum used to be 1, so four workers could open four connections
        # before reaching the ten-connection budget). BOTH bounds now derive
        # from the worker budget — max(1, budget // workers) — so the
        # aggregate minimum AND maximum stay at or below the budget for any
        # worker count. With the default ONE worker the budget yields ten
        # per worker; that is deliberate production parity, not an oversight
        # (Luna FIX round 6): the pre-change service ran exactly one worker
        # with a ten-connection v2 pool, so the default pool size is
        # unchanged by this PR. The two-per-worker figure only applied while
        # the worker default was four (10 // 4 = 2). An operator who needs a
        # larger budget must set both values explicitly, and any explicit
        # pair that breaks the budget (min > max, or either bound times the
        # worker count over the budget) fails fast at startup instead of
        # opening more connections than allowed.
        self.v2_db_connection_budget: int = self._positive_int(
            "V2_DB_CONNECTION_BUDGET", "10"
        )
        per_worker_pool_size = max(
            1, self.v2_db_connection_budget // self.uvicorn_workers
        )
        self.v2_db_max_connections: int = self._positive_int(
            "V2_DB_MAX_CONNECTIONS", str(per_worker_pool_size)
        )
        self.v2_db_min_connections: int = self._positive_int(
            "V2_DB_MIN_CONNECTIONS", str(per_worker_pool_size)
        )
        if self.v2_db_max_connections < self.v2_db_min_connections:
            raise ValueError("V2_DB_MAX_CONNECTIONS must be >= V2_DB_MIN_CONNECTIONS")
        if (
            self.v2_db_min_connections * self.uvicorn_workers
            > self.v2_db_connection_budget
        ):
            raise ValueError(
                "V2_DB_MIN_CONNECTIONS * UVICORN_WORKERS must not exceed "
                "V2_DB_CONNECTION_BUDGET"
            )
        if (
            self.v2_db_max_connections * self.uvicorn_workers
            > self.v2_db_connection_budget
        ):
            raise ValueError(
                "V2_DB_MAX_CONNECTIONS * UVICORN_WORKERS must not exceed "
                "V2_DB_CONNECTION_BUDGET"
            )
        self.v2_lookup_cache_ttl_seconds: float = self._positive_float(
            "V2_LOOKUP_CACHE_TTL_SECONDS", "300"
        )
        # Cap for the per-worker topology lookup cache (Luna FIX, PR #236):
        # the public /v2 surface lets unauthenticated callers enumerate
        # arbitrary town ids, so the cache must stay bounded (LRU eviction
        # past the cap; expired entries are swept first).
        self.v2_lookup_cache_max_entries: int = self._positive_int(
            "V2_LOOKUP_CACHE_MAX_ENTRIES", "1024"
        )
        # Server-side statement timeout for every v2 query (plan-v2 §11).
        self.v2_statement_timeout_ms: int = int(
            os.getenv("V2_STATEMENT_TIMEOUT_MS", "2000")
        )
        self.search_category_intent: bool = os.getenv("SEARCH_CATEGORY_INTENT") == "1"
        # Per-IP sliding-window budget for /v2 (plan-v2 §11 "rate limits").
        self.v2_rate_limit_per_min: int = int(os.getenv("V2_RATE_LIMIT_PER_MIN", "120"))
        # Dedicated per-IP sliding-window budget for SIGNED SSR loopback calls
        # (RC5-T1, issue #290). The Next.js SSR proxy multiplexes many shoppers
        # through one loopback peer, so a signed SSR call gets its own, larger
        # bucket instead of sharing the public per-IP budget with the shopper's
        # direct calls. Unsigned loopback and public callers keep
        # `v2_rate_limit_per_min`. Only consulted when the SSR secret is set.
        self.v2_ssr_rate_limit_per_min: int = int(
            os.getenv("V2_SSR_RATE_LIMIT_PER_MIN", "1200")
        )
        self.public_mode: bool = os.getenv("PUBLIC_MODE", "0").lower() in ("1", "true")
        # Enable only behind an edge that controls the corresponding header.
        self.trust_cf_ip: bool = os.getenv("TRUST_CF_IP", "0").lower() in ("1", "true")
        self.trust_x_forwarded_for: bool = os.getenv(
            "TRUST_X_FORWARDED_FOR", "0"
        ).lower() in ("1", "true")
        # Trust X-Cjena-Client-IP from a LOOPBACK peer (PR #83 review,
        # Hydrogen BLOCK). Opt-in, DEFAULT OFF: the header is
        # browser-spoofable, so an unconditional trust let any local request
        # pick its own rate-limit key. Enable (=1) only when the local web
        # proxy sets the header from its trusted edge input and discards any
        # browser-supplied value.
        self.trust_client_ip_header: bool = os.getenv(
            "TRUST_CLIENT_IP_HEADER", "0"
        ).lower() in ("1", "true")
        # Authenticate Next.js SSR identity from loopback for the v2 limiter
        # independently of the unsigned proxy trust toggle.
        self.ssr_client_ip_secret: str = os.getenv("CJENA_SSR_CLIENT_IP_SECRET", "")

        # --- Cjena.hr registration (issues #66/#67) — additive ---
        # Dedicated INSERT-only DSN for the registration endpoint, the
        # project's first unauthenticated WRITE surface. It MUST point at
        # the narrow cjena_reg role (INSERT + SELECT on users only); never
        # cjena_rw — a silent fallback would put the full writer credential
        # behind a public form (the #54 shape, from the other direction).
        # NO fallback to db_dsn: an unset REG_DB_DSN makes the endpoint
        # answer 503 (and RegisterDatabase.connect()
        # refuses at startup when the variable IS set but unsafe).
        self.reg_db_dsn: str = os.getenv("REG_DB_DSN", "")
        # The role the registration DSN must connect as; verified again
        # post-connect via SELECT current_user (#51 pattern, #66 fix 3).
        self.reg_db_role: str = os.getenv("REG_DB_ROLE", "cjena_reg")
        self.reg_db_statement_timeout_ms: int = int(
            os.getenv("REG_DB_STATEMENT_TIMEOUT_MS", "2000")
        )
        self.reg_db_min_connections: int = int(os.getenv("REG_DB_MIN_CONNECTIONS", "1"))
        self.reg_db_max_connections: int = int(os.getenv("REG_DB_MAX_CONNECTIONS", "5"))

        # The upstream lifespan re-executes psql.sql via db.create_tables() on
        # every boot. A SELECT-only role cannot run DDL (infra-config hand-off
        # #1), and the schema is applied out-of-band by ops/apply_schema.sh, so
        # the fork skips that step when this is set. Default false = upstream
        # behaviour unchanged.
        self.skip_create_tables: bool = (
            os.getenv("SKIP_CREATE_TABLES", "false").lower() == "true"
        )

        # --- CORS (issue #57) ---
        # The same-origin web proxy needs no browser CORS grant.
        self.cors_origins: list[str] = [
            o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()
        ]
        self.cors_allow_credentials: bool = (
            os.getenv("CORS_ALLOW_CREDENTIALS", "false").lower() == "true"
        )
        if "*" in self.cors_origins:
            raise ValueError("CORS_ORIGINS must list explicit origins or be empty.")

    @staticmethod
    def _positive_int(name: str, default: str) -> int:
        value = int(os.getenv(name, default))
        if value < 1:
            raise ValueError(f"{name} must be at least 1")
        return value

    @staticmethod
    def _positive_float(name: str, default: str) -> float:
        value = float(os.getenv(name, default))
        # NaN and the infinities are not caught by `value <= 0` (both
        # comparisons are False), and a NaN TTL would never expire a cache
        # entry — Luna FIX round 5 on PR #236. Require a finite positive
        # value; `math.isfinite` rejects NaN, +inf and -inf in one check.
        if not math.isfinite(value) or value <= 0:
            raise ValueError(f"{name} must be a finite number greater than 0")
        return value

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
