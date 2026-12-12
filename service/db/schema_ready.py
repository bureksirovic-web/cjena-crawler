"""Fork-side schema-readiness check used by ``create_tables()`` (issue #58).

WHY THIS FILE EXISTS
--------------------
Upstream's ``PostgresDatabase.create_tables()`` executes
``service/db/psql.sql`` unconditionally. That file is pure DDL: ``CREATE
TABLE``, ``CREATE INDEX``, ``ALTER TABLE`` and ``CREATE OR REPLACE FUNCTION``.
Our deployment runs the importer as ``cjena_rw``, which by design holds DML
only — ``ops/grant_cjena_rw.sql`` says "NO DDL (no CREATE on schema/database)"
— and the tables are owned by ``postgres``.

Measured, not assumed. As ``cjena_rw`` against a scratch database whose schema
was already fully applied (``cjena_importer_pg18``, 2026-12-06, PostgreSQL
18.6), and re-measured in throwaway ``postgres:<v>-alpine`` containers on
16.16, 17.11 and 18.7:

    CREATE TABLE IF NOT EXISTS users (...)              -> permission denied for schema public
    CREATE INDEX IF NOT EXISTS idx_users_api_key ...    -> must be owner of table users
    ALTER TABLE stores ADD COLUMN IF NOT EXISTS lat ... -> must be owner of table stores

So for those statement classes PostgreSQL checks the *privilege* before the
``IF [NOT] EXISTS`` *existence* check. A role that is not the object owner can
therefore never pass ``create_tables()``, even against a perfectly current
schema. (``CREATE EXTENSION IF NOT EXISTS`` is the exception: its existence
check runs first, so those four lines succeed for ``cjena_rw``. The first
statement that actually fails is ``CREATE TABLE IF NOT EXISTS users``.)

Two corrections to how issue #58 was filed follow from this:

* The defect is **not PostgreSQL-18-specific**. It reproduces identically on
  16, 17 and 18. The ordering above is long-standing PostgreSQL behaviour.
* The causal claim "the privilege checks fire before the IF NOT EXISTS checks"
  is true for TABLE / INDEX / ALTER, and false for CREATE EXTENSION.

WHY THE FIX IS HERE AND NOT ELSEWHERE
-------------------------------------
* Not "grant ``cjena_rw`` DDL": that would collapse the role split, and it
  would actively re-break a fix we already made. ``CREATE OR REPLACE FUNCTION
  immutable_unaccent`` resets the function's ``proconfig``, so every successful
  run of ``psql.sql`` undoes ``SET search_path = public, pg_catalog`` and the
  trigram index ``idx_chain_products_name_trgm`` stops working — the exact
  defect ``ops/apply_schema.sh`` documents and ``ops/ensure_unaccent_trigger.sql``
  papers over. A DDL-capable runtime role would trip it on every boot.
* Not a post-hoc migration: the failing statement runs *before* any migration
  could, inside the same ``conn.execute()``.
* Not an upstream-only fix: correct in the long run and filed as such, but our
  pin is ``c88ca36`` and the documented import path has to work today.

So: try the DDL exactly as upstream does. Only when PostgreSQL refuses it for
privilege reasons do we verify that the schema is already present and current,
and treat the bootstrap as satisfied. Anything else re-raises, so a genuinely
missing or stale schema still fails loudly instead of being silently skipped.

MAINTENANCE
-----------
``REQUIRED_*`` below is derived from ``upstream/service/db/psql.sql`` at the
pinned commit. **Update it whenever the pin moves**, or the verification will
report a current schema as stale (fail-loud, never fail-silent). One
documented exception: the fork-side columns of issue #177 (geo_source,
geo_quality, county on ``stores``), added by ``service/db/geo_migration_177.sql``
and listed in ``REQUIRED_COLUMNS`` — they are part of the schema this fork
requires, so a database without the migration is reported not-current.
"""

from __future__ import annotations

import logging

import asyncpg

# Tables created by psql.sql.
REQUIRED_TABLES: tuple[str, ...] = (
    "users",
    "chains",
    "chain_stats",
    "stores",
    "products",
    "chain_products",
    "prices",
    "chain_prices",
    # issue #178: canonical EU 1169/2011 label facts, one row per valid EAN.
    # Added to psql.sql in the same lane; a database WITHOUT it (e.g. prod
    # before the operator applies the migration) is reported not-current so
    # the gap fails loud instead of silently serving an empty product_info.
    "product_info",
    # issue #388 (epic #306 item 2): stored product photos, one row per
    # (ean, source). Same fail-loud rule as product_info: a database
    # WITHOUT it (e.g. prod before the operator applies
    # service/db/migrations/2026-12-11_product_photo.sql) is reported
    # not-current instead of silently serving an empty photo index.
    "product_photo",
)

# Columns psql.sql adds with ALTER TABLE ... ADD COLUMN IF NOT EXISTS. The
# first three are also in CREATE TABLE stores; listing them covers databases
# that predate the ALTER.
REQUIRED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("stores", "lat"),
    ("stores", "lon"),
    ("stores", "phone"),
    ("stores", "earth_point"),
    ("prices", "available"),
    ("prices", "special_sale_type"),
    ("prices", "anchor_price_date"),
    # Provenance columns added by psql.sql for cjena-hr#660 part 1.
    ("prices", "source_file"),
    ("prices", "source_row"),
    ("prices", "published_date"),
    ("prices", "source_url"),
    # Fork-side columns added by service/db/geo_migration_177.sql (issue
    # #177, store map locations) — NOT from psql.sql at the pin. Listing
    # them here means a database whose migration has not been applied is
    # reported not-current (fail loud) instead of being silently accepted;
    # the operator applies the migration before running the import.
    ("stores", "geo_source"),
    ("stores", "geo_quality"),
    ("stores", "county"),
)

# Columns psql.sql forces to NOT NULL with ALTER TABLE ... SET NOT NULL.
REQUIRED_NOT_NULL: tuple[tuple[str, str], ...] = (("prices", "regular_price"),)

# Indexes psql.sql creates. idx_chain_products_name_trgm is created by
# ops/apply_schema.sh step 3 because upstream's own statement fails on the
# unaccent defect; it is part of the schema we require.
REQUIRED_INDEXES: tuple[str, ...] = (
    "idx_users_api_key",
    "idx_stores_earth_point",
    "idx_products_ean",
    "idx_chain_products_product_id",
    "idx_chain_products_name_trgm",
    "idx_prices_price_date_chain_product",
)

REQUIRED_EXTENSIONS: tuple[str, ...] = (
    "cube",
    "earthdistance",
    "pg_trgm",
    "unaccent",
)

REQUIRED_FUNCTIONS: tuple[str, ...] = ("immutable_unaccent",)

# immutable_unaccent must carry search_path = public, pg_catalog, or the
# trigram index expression cannot resolve unaccent() when inlined. This is
# ops/apply_schema.sh step 2; checked here so a schema that was applied without
# the workaround is reported as not current rather than silently accepted.
REQUIRED_FUNCTION_PROCONFIG: tuple[str, str] = ("immutable_unaccent", "search_path")

_log = logging.getLogger(__name__)

# RC5-T7 (issue #291): the freshness summary table. NOT part of
# REQUIRED_TABLES — its absence does not make the schema not-current
# (assert_schema_current must stay non-raising for it; the endpoint serves
# an honest empty shape instead) — but a startup hook logs ERROR when it is
# missing or empty, so an un-migrated or un-seeded database fails loud at
# boot. Migration: service/db/migrations/2026-12-08_chain_latest_price.sql;
# seed/repair: scripts/backfill_freshness.py.
SUMMARY_SCHEMA = "cjena"
SUMMARY_TABLE = "chain_latest_price"

# The freshness summary read is bounded to ~1 s (service/routers/v2.py,
# _FRESHNESS_SUMMARY_TIMEOUT_MS). The startup probe reads at most one row
# (existence or emptiness), so it cannot plausibly exceed a few ms; 5 s is
# pure headroom for a pathologically loaded catalog, and a probe that
# itself errors must not crash startup (the endpoint already degrades).
_FRESHNESS_PROBE_TIMEOUT_MS = "5000"


class SchemaNotCurrent(RuntimeError):
    """The schema create_tables() was asked to bootstrap is not present.

    Raised when PostgreSQL refused the DDL for privilege reasons *and* the
    verification found the schema incomplete. The message names the missing
    objects and the command that creates them, so the operator is not left
    guessing which of the two it is.
    """


def _values() -> str:
    rows: list[str] = []
    for t in REQUIRED_TABLES:
        rows.append(f"    ('table', '{t}', NULL, NULL)")
    for table, col in REQUIRED_COLUMNS:
        rows.append(f"    ('column', NULL, '{table}', '{col}')")
    for table, col in REQUIRED_NOT_NULL:
        rows.append(f"    ('notnull', NULL, '{table}', '{col}')")
    for i in REQUIRED_INDEXES:
        rows.append(f"    ('index', '{i}', NULL, NULL)")
    for e in REQUIRED_EXTENSIONS:
        rows.append(f"    ('extension', '{e}', NULL, NULL)")
    for f in REQUIRED_FUNCTIONS:
        rows.append(f"    ('function', '{f}', NULL, NULL)")
    return ",\n".join(rows)


# One read-only query. pg_attribute / pg_class / pg_indexes / pg_proc /
# pg_extension are all readable by any role, so this works for cjena_rw,
# which has no DDL rights and no ownership.
MISSING_SQL = f"""
WITH required(kind, name, tbl, col) AS (
  VALUES
{_values()}
)
SELECT r.kind || ':' || coalesce(r.name, r.tbl || '.' || r.col) AS missing
FROM required r
WHERE NOT (
      (r.kind = 'table' AND EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = r.name AND c.relkind IN ('r', 'p')))
   OR (r.kind = 'column' AND EXISTS (
        SELECT 1 FROM pg_attribute a
          JOIN pg_class c ON c.oid = a.attrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = r.tbl
          AND a.attname = r.col AND a.attnum > 0 AND NOT a.attisdropped))
   OR (r.kind = 'notnull' AND EXISTS (
        SELECT 1 FROM pg_attribute a
          JOIN pg_class c ON c.oid = a.attrelid
          JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = r.tbl
          AND a.attname = r.col AND a.attnum > 0 AND NOT a.attisdropped
          AND a.attnotnull))
   OR (r.kind = 'index' AND EXISTS (
        SELECT 1 FROM pg_indexes WHERE schemaname = 'public' AND indexname = r.name))
   OR (r.kind = 'function' AND EXISTS (
        SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public' AND p.proname = r.name))
   OR (r.kind = 'extension' AND EXISTS (
        SELECT 1 FROM pg_extension WHERE extname = r.name))
)
ORDER BY 1
"""


async def missing_schema_items(conn: asyncpg.Connection) -> list[str]:
    """Return the required schema objects that are absent, in a stable order.

    Empty list means the schema psql.sql would produce is already present.
    Read-only: safe to run against a database nobody wants written to.
    """
    return [row["missing"] for row in await conn.fetch(MISSING_SQL)]


async def warn_chain_latest_price_startup(conn: asyncpg.Connection) -> str:
    """Log ERROR at startup when cjena.chain_latest_price is missing/empty.

    RC5-T7 (issue #291): the freshness endpoint no longer falls back to the
    legacy grouped scan — it serves an honest empty shape while this table
    is missing or unseeded. That silent degradation is only acceptable if
    the operator hears about it, so this explicit startup hook logs an
    ERROR when the table is absent or has zero rows. Returns the observed
    state ("ok" | "missing" | "empty" | "error") for callers/tests; it
    never raises — a startup probe must not take the app down, and a
    failing probe still leaves the endpoint's honest-empty degradation
    intact.

    The probe reads at most one row under a short statement_timeout so it
    cannot hang boot on a loaded catalog.
    """
    try:
        exists = await conn.fetchval(
            "SELECT 1 FROM pg_class c JOIN pg_namespace n "
            "ON n.oid = c.relnamespace "
            "WHERE n.nspname = $1 AND c.relname = $2 "
            "AND c.relkind IN ('r', 'p')",
            SUMMARY_SCHEMA,
            SUMMARY_TABLE,
        )
        if not exists:
            _log.error(
                "cjena.chain_latest_price is MISSING: the freshness summary "
                "table has not been migrated. GET /v2/freshness/ serves the "
                "honest empty shape (chains: []) until it lands. Apply "
                "service/db/migrations/2026-12-08_chain_latest_price.sql "
                "and seed it (scripts/backfill_freshness.py)."
            )
            return "missing"
        rows = await conn.fetch(
            "SELECT 1 FROM cjena.chain_latest_price LIMIT 1",
            timeout=float(_FRESHNESS_PROBE_TIMEOUT_MS) / 1000.0,
        )
        if not rows:
            _log.error(
                "cjena.chain_latest_price is EMPTY: the freshness summary "
                "table exists but has zero rows. GET /v2/freshness/ serves "
                "the honest empty shape (chains: []) until it is seeded. "
                "Run scripts/backfill_freshness.py to seed/repair it."
            )
            return "empty"
        return "ok"
    except Exception:  # best-effort probe: never crash startup on it
        _log.error(
            "Could not probe cjena.chain_latest_price at startup; the "
            "freshness summary state is unknown. GET /v2/freshness/ degrades "
            "to the honest empty shape if the table is unreadable.",
            exc_info=True,
        )
        return "error"


async def missing_function_proconfig(conn: asyncpg.Connection) -> list[str]:
    """Required functions whose ``search_path`` proconfig was not pinned."""
    rows = await conn.fetch(
        """
        SELECT p.proname
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = 'public' AND p.proname = ANY($1::text[])
          AND (p.proconfig IS NULL
               OR NOT EXISTS (
                 SELECT 1 FROM unnest(p.proconfig) AS cfg
                 WHERE cfg LIKE $2 || '%')
          )
        """,
        list(REQUIRED_FUNCTIONS),
        REQUIRED_FUNCTION_PROCONFIG[1],
    )
    return [row["proname"] for row in rows]


async def assert_schema_current(
    conn: asyncpg.Connection, cause: BaseException | None = None
) -> None:
    """Raise :class:`SchemaNotCurrent` unless the schema is complete.

    Used only from the privilege-refused path in ``create_tables()``; the
    happy path never calls it, so upstream behaviour is unchanged whenever the
    connecting role does hold DDL rights. ``cause`` is chained so the original
    ``InsufficientPrivilegeError`` stays visible in the traceback.

    RC5-T7 (issue #291): the freshness summary hook runs here on the
    PRIVILEGE-REFUSED path — ``warn_chain_latest_price_startup`` logs ERROR
    when cjena.chain_latest_price is missing or empty, BEFORE the
    completeness check, so the ERROR is emitted even when this function goes
    on to raise SchemaNotCurrent. The hook never raises itself. The hook is
    deliberately kept here (not moved) AND also called from the happy-path
    branch of ``create_tables()``: the two call sites are mutually exclusive
    (the privilege-refused branch returns before the happy path is reached),
    so a boot logs the hook exactly once regardless of which path it takes.
    """
    await warn_chain_latest_price_startup(conn)
    missing: list[str] = await missing_schema_items(conn)
    unstamped = await missing_function_proconfig(conn)
    if not missing and not unstamped:
        return
    parts = []
    if missing:
        parts.append("missing objects: " + ", ".join(missing))
    if unstamped:
        parts.append(
            "function(s) without a pinned search_path: " + ", ".join(unstamped)
        )
    raise SchemaNotCurrent(
        "PostgreSQL refused the schema DDL for privilege reasons (the connecting "
        "role is not the schema owner), and the existing schema is not complete "
        "— " + "; ".join(parts) + ". Apply the schema as a role that owns it, "
        "e.g. `sudo -u postgres ops/apply_schema.sh <database>` (superuser), "
        "then re-run the import. Refusing to skip a bootstrap that did not "
        "happen is deliberate: a silently absent schema fails later, far from "
        "its cause."
    ) from cause
