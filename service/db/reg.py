"""INSERT-only database pool for the registration endpoint (Cjena.hr addition).

Why a separate pool instead of the writer `settings.get_db()` singleton:

1. **Credential separation (issue #66).** The registration endpoint is the
   project's FIRST unauthenticated WRITE surface. Handing it the writer
   credential (`cjena_rw`) would put full write privileges — able to poison
   `prices`, `price_spans` and `fold_runs` — behind a public form, for the
   sake of one `INSERT INTO users`. This pool connects only as the narrow
   role `cjena_reg` (INSERT + SELECT on `users`, nothing else), so the blast
   radius of the public form is one table.
2. **No fallback to the writer DSN (issue #66, mirroring the landed #54 fix
   at service/config.py).** An unset `REG_DB_DSN` makes `connect()` refuse
   with an error naming the variable; a DSN whose role is `cjena_rw` or a
   superuser is refused the same way. A silent fallback would be the #54
   shape walking back in through the door, from the other direction.
3. **Role guard per the #51 pattern (issue #66 fix 3).** After connecting,
   the pool verifies `SELECT current_user` equals the expected role. A DSN
   string comparison alone is bypassable; the post-connect check asserts the
   role that actually holds the connection.
4. **INSERT-only code surface.** Like `ReadOnlyDatabase` exposing only
   fetch/fetchrow/fetchval, this class exposes ONLY `insert_user()` — there
   is no execute/update/delete/fetch path on the object at all, so
   "registration writes exactly one table" is enforced by the code surface,
   not by review alone. The role's grants are the second layer.

The statement timeout mirrors the v2 pool (default 2000 ms): one public
request cannot pin a connection.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import asyncpg

logger = logging.getLogger("service.regdb")

# Roles the registration path must NEVER run as, even if an operator points
# REG_DB_DSN at them (issue #66 — defence in depth on top of the grants;
# same set as service/db/ro.py's _FORBIDDEN_V2_ROLES, plus any role other
# than the expected one is refused by the role guard below).
_FORBIDDEN_REG_ROLES = {"cjena_rw", "postgres"}
_DSN_USER_RE = re.compile(r"://([^:/@?]+)(?::|@|\?|$)")

# Issue #68 (owner decision 2026-12-07, #68 comment 7471803187): registration
# collects optional contact details. The columns arrive with the migration
# documented in reg-contacts-report.md:
#   ALTER TABLE users ADD COLUMN IF NOT EXISTS email VARCHAR(320);
#   ALTER TABLE users ADD COLUMN IF NOT EXISTS phone VARCHAR(32);
# Both or neither: a partial migration is treated as "columns missing" (the
# contact details are then dropped with a warning, never half-stored).
_CONTACT_COLUMNS = ("email", "phone")
_CONTACT_COL_CHECK_SQL = (
    "SELECT count(*) FROM information_schema.columns "
    "WHERE table_schema = 'public' AND table_name = 'users' "
    "AND column_name = ANY($1::text[])"
)


def assert_reg_safe_dsn(dsn: str, expected_role: str) -> None:
    """Refuse empty DSNs, writer/superuser roles and role mismatches (#66)."""
    if not dsn or not dsn.strip():
        raise RuntimeError(
            "REG_DB_DSN is not set: the registration endpoint refuses to run "
            "on the writer DB_DSN (issue #66 — a silent fallback would put "
            "the first unauthenticated WRITE surface on cjena_rw). Set "
            "REG_DB_DSN to a cjena_reg (INSERT-only on users) DSN, e.g. "
            "REG_DB_DSN=postgresql://cjena_reg:<password>@127.0.0.1:5432/cjena"
        )
    m = _DSN_USER_RE.search(dsn)
    user = m.group(1) if m else ""
    if user in _FORBIDDEN_REG_ROLES:
        raise RuntimeError(
            f"REG_DB_DSN uses role '{user}' — the registration endpoint must "
            f"run as the INSERT-only '{expected_role}' role (issue #66). "
            "Refusing to connect."
        )
    if user != expected_role:
        raise RuntimeError(
            f"REG_DB_DSN uses role '{user}' but registration expects "
            f"'{expected_role}' (REG_DB_ROLE, issue #66). Refusing to "
            "connect."
        )


class RegisterDatabase:
    """A minimal INSERT-only asyncpg pool for the `users` table.

    Deliberately exposes ONLY ``insert_user`` — the single write the
    registration path is allowed to perform (issue #66).
    """

    def __init__(
        self,
        dsn: str,
        *,
        expected_role: str = "cjena_reg",
        statement_timeout_ms: int = 2000,
        min_size: int = 1,
        max_size: int = 5,
        application_name: str = "cjena-reg-write",
    ) -> None:
        self.dsn = dsn
        self.expected_role = expected_role
        self.statement_timeout_ms = statement_timeout_ms
        self.min_size = min_size
        self.max_size = max_size
        self.application_name = application_name
        self._pool: asyncpg.Pool | None = None
        self._lock = asyncio.Lock()
        # Issue #68: cached answer to "does public.users carry the optional
        # email/phone columns?" (None = not checked yet). Checked once per
        # pool; a schema change requires a pool restart to be noticed.
        self._contact_columns: bool | None = None

    async def connect(self) -> None:
        """Create the pool, then verify the connected role (#51 guard).

        Refuses (RuntimeError, naming the variable/role) on: empty DSN,
        writer/superuser role, any role other than ``expected_role``, or a
        ``current_user`` mismatch after connecting.
        """
        async with self._lock:
            if self._pool is not None:
                return
            assert_reg_safe_dsn(self.dsn, self.expected_role)
            pool = await asyncpg.create_pool(
                self.dsn,
                min_size=self.min_size,
                max_size=self.max_size,
                server_settings={
                    "statement_timeout": str(self.statement_timeout_ms),
                    "application_name": self.application_name,
                },
            )
            try:
                async with pool.acquire() as conn:
                    current = await conn.fetchval("SELECT current_user")
                if current != self.expected_role:
                    raise RuntimeError(
                        f"REG_DB_DSN connected as '{current}' but the "
                        f"registration path expects role "
                        f"'{self.expected_role}' (issue #66 role guard, #51 "
                        "pattern). Refusing to use the pool."
                    )
            except Exception:
                await pool.close()
                raise
            self._pool = pool
            # Log the ROLE NAME only — never the DSN, never a credential.
            logger.info(
                "registration pool connected as role '%s' (role guard passed)",
                current,
            )

    async def close(self) -> None:
        async with self._lock:
            if self._pool is not None:
                await self._pool.close()
                self._pool = None

    @property
    def connected(self) -> bool:  # pragma: no cover - trivial
        return self._pool is not None

    def _require_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("RegisterDatabase.connect() was not called")
        return self._pool

    async def _contact_columns_present(self, conn: asyncpg.Connection) -> bool:
        """Check whether public.users has email+phone columns.

        Issue #68: the contact columns arrive with a migration that may not
        be applied yet on every deployment. The check reads information_schema
        (visible to cjena_reg: the role holds table-level grants on users).
        A failed check degrades to "missing" — registration must not break
        because a probe query failed; the warning names the migration.

        Review of PR #150 (S2 #5): only a True result is cached. A False —
        including one from a transient probe failure — is re-probed on the
        next registration, so contacts resume automatically once the
        migration lands instead of staying dropped until a restart.
        """
        if self._contact_columns is not True:
            try:
                n = await conn.fetchval(_CONTACT_COL_CHECK_SQL, list(_CONTACT_COLUMNS))
                self._contact_columns = n == len(_CONTACT_COLUMNS)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning(
                    "contact-column probe failed (%s); treating users.email/"
                    "users.phone as absent for this attempt — contact details "
                    "will be retried on the next registration",
                    exc.__class__.__name__,
                )
                self._contact_columns = False
        return self._contact_columns is True

    async def insert_user(
        self,
        name: str,
        api_key: str,
        email: str | None = None,
        phone: str | None = None,
    ) -> dict[str, Any]:
        """The ONLY write this pool can perform: one row into public.users.

        Parameterised ($1..$4) — the free-text ``name``, ``email`` and
        ``phone`` can never reach SQL structure (issue #67; auth-threat-
        report §4.7). RETURNING works with INSERT privilege alone, so the
        role needs no extra grant for the contact columns (table-level
        INSERT/SELECT grants cover them).

        Issue #68: ``email``/``phone`` are OPTIONAL. When the users table
        carries the contact columns (migration applied) they are stored
        verbatim (NULL when not provided). When the columns are absent the
        row is still created (backwards compatibility: old clients posting
        name-only, and new clients on a pre-migration schema) and the
        contact details are dropped with ONE warning naming the migration —
        never half-stored, never an error.

        Returned dict: ``id``, ``created_at`` and ``contacts_stored`` —
        True when every contact detail sent was persisted (vacuously True
        when none were sent; False when contacts were sent but the columns
        are missing).
        """
        provided = email is not None or phone is not None
        async with self._require_pool().acquire() as conn:
            if provided:
                columns_ok = await self._contact_columns_present(conn)
                if not columns_ok:
                    logger.warning(
                        "users.email/users.phone columns missing — contact "
                        "details NOT stored for this registration; apply the "
                        "migration documented in reg-contacts-report.md "
                        "(ALTER TABLE users ADD COLUMN email VARCHAR(320), "
                        "phone VARCHAR(32))"
                    )
            else:
                columns_ok = True
            if provided and columns_ok:
                row = await conn.fetchrow(
                    "INSERT INTO users (name, api_key, email, phone) "
                    "VALUES ($1, $2, $3, $4) "
                    "RETURNING id, created_at",
                    name,
                    api_key,
                    email,
                    phone,
                )
            else:
                # Name-only (the original pre-#68 path) OR contacts dropped:
                # the two-column INSERT — no contact column is referenced, so
                # a pre-migration table still accepts these registrations.
                row = await conn.fetchrow(
                    "INSERT INTO users (name, api_key) VALUES ($1, $2) "
                    "RETURNING id, created_at",
                    name,
                    api_key,
                )
        return {
            "id": row["id"],
            "created_at": row["created_at"].isoformat(),
            "contacts_stored": columns_ok,
        }
