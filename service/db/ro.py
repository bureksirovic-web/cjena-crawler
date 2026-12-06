"""Read-only database pool for the public v2 API (Cjena.hr addition).

Why a separate pool instead of the upstream `settings.get_db()` singleton:

1. **Credential separation.** The v2 router must ONLY ever talk to PostgreSQL
   as `cjena_ro` (SELECT-only, scram-sha-256 password from the systemd
   credential store). The importer/writer credential (`cjena_rw`) belongs to
   `ops/run-import.sh`, never to the public API process. A separate DSN
   (`V2_DB_DSN`) makes that auditable — and there is deliberately NO fallback
   to `DB_DSN`: an unset `V2_DB_DSN` makes `connect()` refuse to start rather
   than silently run the public API on the writer key (issue #54). A DSN that
   names a writer/superuser role is rejected the same way.
2. **statement_timeout.** Every v2 query runs with a server-side
   `statement_timeout` (default 2000 ms, plan-v2 §11) so one expensive public
   request cannot pin a connection or the database. Set via pool
   `server_settings`, i.e. per-connection GUC — no role-level change needed
   (a role-level `ALTER ROLE cjena_ro SET statement_timeout` is recommended
   as defence in depth; tracked separately).
3. **Small pool.** Public traffic gets min 1 / max 10 connections by default
   (`V2_DB_MIN_CONNECTIONS` / `V2_DB_MAX_CONNECTIONS`), independent of the
   writer pool sizing.

The class deliberately exposes ONLY fetch/fetchrow/fetchval — there is no
execute/insert/update path on this object at all, so "public endpoints are
read-only" is enforced by the code surface, not by review alone.
"""

from __future__ import annotations

import re
from typing import Any

import asyncpg

# Roles the public API must NEVER run as, even if an operator points
# V2_DB_DSN at them: the writer role and any superuser. (Issue #54 defence in
# depth — the SELECT-only grant is the primary control; this catches the
# misconfiguration before a single query runs.)
_FORBIDDEN_V2_ROLES = {"cjena_rw", "postgres"}
_DSN_USER_RE = re.compile(r"://([^:/@?]+)(?::|@|\?|$)")


def assert_public_safe_dsn(dsn: str) -> None:
    """Refuse empty DSNs and DSNs whose role may write (issue #54)."""
    if not dsn or not dsn.strip():
        raise RuntimeError(
            "V2_DB_DSN is not set: the public /v2 API refuses to run on the "
            "writer DB_DSN (issue #54 — a silent fallback would put an "
            "unauthenticated endpoint on cjena_rw). Set V2_DB_DSN to a "
            "cjena_ro (SELECT-only) DSN, e.g. "
            "V2_DB_DSN=postgresql://cjena_ro:<password>@127.0.0.1:5432/cjena"
        )
    m = _DSN_USER_RE.search(dsn)
    user = m.group(1) if m else ""
    if user in _FORBIDDEN_V2_ROLES:
        raise RuntimeError(
            f"V2_DB_DSN uses role '{user}' — the public API must run as the "
            "SELECT-only 'cjena_ro' role (issue #54). Refusing to connect."
        )


class ReadOnlyDatabase:
    """A minimal read-only asyncpg pool with a server-side statement timeout."""

    def __init__(
        self,
        dsn: str,
        *,
        statement_timeout_ms: int = 2000,
        min_size: int = 1,
        max_size: int = 10,
        application_name: str = "cjena-v2-read",
    ) -> None:
        self.dsn = dsn
        self.statement_timeout_ms = statement_timeout_ms
        self.min_size = min_size
        self.max_size = max_size
        self.application_name = application_name
        self._pool: asyncpg.Pool | None = None

    async def connect(self) -> None:
        if self._pool is not None:
            return
        assert_public_safe_dsn(self.dsn)
        self._pool = await asyncpg.create_pool(
            self.dsn,
            min_size=self.min_size,
            max_size=self.max_size,
            server_settings={
                "statement_timeout": str(self.statement_timeout_ms),
                "application_name": self.application_name,
                # Read-only transactions by default: even a future code
                # mistake cannot write through this pool.
                "default_transaction_read_only": "on",
                # Typo tolerance for /v2/search: the pg_trgm default 0.3
                # threshold rejects one-letter typos against long product
                # names (measured: similarity('mljeko', 'mlijeko punomasno…')
                # = 0.217). Ranking still orders by score and the response
                # limit caps output, so a lower bar cannot flood a response.
                "pg_trgm.similarity_threshold": "0.15",
            },
        )

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    @property
    def connected(self) -> bool:  # pragma: no cover - trivial
        return self._pool is not None

    def _require_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("ReadOnlyDatabase.connect() was not called")
        return self._pool

    async def fetch(self, query: str, *args: Any) -> list[asyncpg.Record]:
        async with self._require_pool().acquire() as conn:
            return await conn.fetch(query, *args)

    async def fetchrow(self, query: str, *args: Any) -> asyncpg.Record | None:
        async with self._require_pool().acquire() as conn:
            return await conn.fetchrow(query, *args)

    async def fetchval(self, query: str, *args: Any) -> Any:
        async with self._require_pool().acquire() as conn:
            return await conn.fetchval(query, *args)
