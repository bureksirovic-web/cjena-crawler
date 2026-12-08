"""cjena-hr#868 (S3) — regression tests for GET /v2/towns/ query folding.

Diagnosis (measured 2026-12-08, evidence/searchfold-868/):

  * The issue's literal repro strings were CLIENT-SIDE mis-encodings:
    "%C4%8CPIN" decodes to ČPIN (the E is missing — Č is U+010C = C4 8C)
    and "%C8%8CA" contains U+020C (LATIN CAPITAL LETTER O WITH DOUBLE
    GRAVE), not Č. The server correctly returned 0 for those non-towns.
    Properly-encoded ČEPIN / ČEPINSK / POPOVAČA resolve.
  * cjena.f_unaccent (unaccent extension 1.1 + the standard rules file,
    which also carries the combining marks U+0301/U+030C) was measured
    COMPLETE: every one of the 6,791 register names, upper-cased, folds
    via cjena.f_unaccent(lower(...)) to exactly its stored name_norm
    (0 mismatches, 0 LIKE-misses); NFD/decomposed input folds too.
    So f_unaccent was NOT changed — no re-fold/re-import is needed.
  * The real server-side dead-end: leading/trailing whitespace in q.
    "Čepin " / " ČEPIN" folded to padded patterns no name_norm contains
    and dead-ended the LIKE (0 results) — same class as #820, and the
    same guard v1 product search already applies (service/routers/v1.py:
    `if not q.strip(): return ...[]`). Fix: trim q in search_towns.

These tests run against a per-run scratch DB (tests/_db_provision.py)
with the REAL service/db/cjena_schema.sql — the generated name_norm
column and the real cjena.f_unaccent — and the issue's case towns seeded.
The endpoint coroutine is called directly with an asyncpg-backed _v2db
double (the established tests/test_basket_store_type_800.py pattern: no
HTTP server, no port, nothing shared).

Run (from the repo root):
    CJENA_REQUIRE_DB=1 uv run --frozen pytest tests/test_search_fold_868.py -v
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest

from tests._db_provision import (
    ci_admin_dsn,
    deprovision,
    provision_scratch,
    require_local_postgres,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_SQL = REPO_ROOT / "service" / "db" / "cjena_schema.sql"

# The towns the issue names (live-register equivalents, seeded so the tests
# are deterministic and do not depend on cjena_api_test's row count).
CASE_TOWNS = [
    # (slug, name, municipality, county)
    ("cepin", "Čepin", "Čepin", "Osječko-baranjska"),
    ("cepinski-martinci", "Čepinski Martinci", "Đurđevac", "Koprivničko-Križevačka"),
    ("sibenik", "Šibenik", "Šibenik", "Šibensko-Kninska"),
    ("sibenik-2", "Sibenik", "Veliki Grđevac", "Bjelovarsko-Bilogorska"),
    ("djakovo", "Đakovo", "Đakovo", "Osječko-baranjska"),
]


def _su(sql: str, database: str) -> str:
    """Run SQL as the provisioning superuser (CI mode: TCP psql).

    Same pattern as tests/test_provenance_db.py::_su.
    """
    admin = ci_admin_dsn()
    if admin:
        parts = urlsplit(admin)
        dsn = urlunsplit(parts._replace(path=f"/{database}"))
        cmd = ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-tAc", sql]
    else:
        cmd = [
            "sudo",
            "-n",
            "-u",
            "postgres",
            "psql",
            "-d",
            database,
            "-v",
            "ON_ERROR_STOP=1",
            "-tAc",
            sql,
        ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, f"superuser SQL failed: {r.stderr}"
    return r.stdout


@pytest.fixture(scope="module")
def scratch_db():
    """Per-run scratch DB: psql.sql (unaccent extension) + the REAL
    cjena_schema.sql (generated name_norm + real cjena.f_unaccent) + the
    #868 case towns. Seeded once for the module; tests only read."""
    require_local_postgres()
    assert SCHEMA_SQL.is_file(), f"missing {SCHEMA_SQL}"
    prov = provision_scratch(with_schema=True)
    try:
        # cjena_schema.sql must load as the superuser (it DROP/CREATEs the
        # cjena schema), exactly like psql.sql in provision_scratch.
        admin = ci_admin_dsn()
        if admin:
            parts = urlsplit(admin)
            dsn = urlunsplit(parts._replace(path=f"/{prov.database}"))
            cmd = ["psql", dsn, "-v", "ON_ERROR_STOP=1", "-q"]
        else:
            cmd = [
                "sudo",
                "-n",
                "-u",
                "postgres",
                "psql",
                "-d",
                prov.database,
                "-v",
                "ON_ERROR_STOP=1",
                "-q",
            ]
        s = subprocess.run(
            cmd,
            input=SCHEMA_SQL.read_text(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert s.returncode == 0, f"cjena_schema.sql failed: {s.stderr}"

        # Seed the case towns as superuser (name_norm is GENERATED — the
        # real f_unaccent folds them at INSERT time).
        rows = ", ".join("('%s', '%s', '%s', '%s')" % t for t in CASE_TOWNS)
        _su(
            f"INSERT INTO cjena.towns (slug, name, municipality, county) VALUES {rows}",
            prov.database,
        )
        # The private role reads cjena.towns through the endpoint double.
        _su(f"GRANT USAGE ON SCHEMA cjena TO {prov.role}", prov.database)
        _su(f"GRANT SELECT ON cjena.towns TO {prov.role}", prov.database)
        yield prov
    finally:
        deprovision(prov)


def _call(dsn: str, coro_factory):
    """Run an endpoint coroutine against the scratch DB (no HTTP server).

    Mirrors tests/test_basket_store_type_800.py::_call; search_towns uses
    fetchval (the fold) + fetch (the rows), so the double exposes both.
    """

    async def _go():
        conn = await asyncpg.connect(dsn)
        try:

            class _DB:
                async def fetch(self, sql, *args, **kw):
                    return await conn.fetch(sql, *args, **kw)

                async def fetchrow(self, sql, *args, **kw):
                    return await conn.fetchrow(sql, *args, **kw)

                async def fetchval(self, sql, *args, **kw):
                    return await conn.fetchval(sql, *args, **kw)

            db = _DB()
            import service.routers.v2 as v2

            with mock.patch.object(v2, "_v2db", lambda: db):
                return await coro_factory()
        finally:
            await conn.close()

    return asyncio.run(_go())


def _search(dsn: str, q: str, limit: int = 10) -> list[dict]:
    import service.routers.v2 as v2

    return _call(dsn, lambda: v2.search_towns(q=q, limit=limit))["towns"]


# ---------------------------------------------------------------------------
# The issue's cases: all-uppercase accented queries must resolve.
# (Regression guards — they passed BEFORE the trim fix too, because the
# fold itself was measured complete; they pin it against future breakage.)
# ---------------------------------------------------------------------------


def test_uppercase_accented_query_resolves(scratch_db):
    """q=ČEPIN / q=ČEPINSK (all-uppercase accented) return the town(s)."""
    slugs = [t["slug"] for t in _search(scratch_db.dsn, "ČEPIN")]
    assert "cepin" in slugs, f"q=ČEPIN must resolve cepin, got {slugs}"
    slugs = [t["slug"] for t in _search(scratch_db.dsn, "ČEPINSK")]
    assert "cepinski-martinci" in slugs, (
        f"q=ČEPINSK must resolve cepinski-martinci, got {slugs}"
    )


def test_existing_case_variants_still_resolve(scratch_db):
    """Every variant the issue lists as resolving keeps resolving, and the
    exact match ranks first."""
    for q in ("Čepin", "čepin", "CEPIN", "Cepin"):
        towns = _search(scratch_db.dsn, q)
        assert towns, f"q={q!r} must still resolve"
        assert towns[0]["slug"] == "cepin", (
            f"q={q!r}: exact match must rank first, got {towns[0]['slug']!r}"
        )
    slugs = [t["slug"] for t in _search(scratch_db.dsn, "ŠIBENIK")]
    assert "sibenik" in slugs, f"q=ŠIBENIK must resolve, got {slugs}"
    slugs = [t["slug"] for t in _search(scratch_db.dsn, "ĐAKOVO")]
    assert "djakovo" in slugs, f"q=ĐAKOVO must resolve, got {slugs}"


# ---------------------------------------------------------------------------
# The fix: whitespace padding must not dead-end (same class as #820).
# These FAIL without the trim fix in search_towns (falsification axis).
# ---------------------------------------------------------------------------


def test_trailing_whitespace_does_not_dead_end(scratch_db):
    """q='ČEPIN ' (trailing space) must behave exactly like q='ČEPIN'."""
    plain = _search(scratch_db.dsn, "ČEPIN")
    assert plain, "baseline q=ČEPIN must resolve"
    padded = _search(scratch_db.dsn, "ČEPIN ")
    assert [t["slug"] for t in padded] == [t["slug"] for t in plain], (
        f"q='ČEPIN ' dead-ended (#868/#820 class): {padded} vs {plain}"
    )


def test_leading_and_mixed_whitespace_does_not_dead_end(scratch_db):
    """Leading / tab / multi-space padding must not dead-end either."""
    plain = _search(scratch_db.dsn, "cepin")
    assert plain, "baseline q=cepin must resolve"
    for q in (" cepin", "cepin\t", "  cepin  ", "\tcepin"):
        got = _search(scratch_db.dsn, q)
        assert [t["slug"] for t in got] == [t["slug"] for t in plain], (
            f"q={q!r} dead-ended (#868/#820 class): {got} vs {plain}"
        )


def test_whitespace_only_query_returns_empty_list(scratch_db):
    """An all-whitespace query returns no towns (not a whitespace LIKE
    pattern, not an error)."""
    assert _search(scratch_db.dsn, "   ") == []
    assert _search(scratch_db.dsn, "\t ") == []


# ---------------------------------------------------------------------------
# The fold itself: name_norm (generated column) agrees with the current
# cjena.f_unaccent for every seeded row — the property that makes a
# query-side fold safe WITHOUT re-folding stored rows.
# ---------------------------------------------------------------------------


def test_stored_name_norm_agrees_with_uppercase_fold(scratch_db):
    """The #868 DB-side property, pinned on the seeded rows:

    1. every stored name_norm is the diacritic-free lowercase key
       (generated column, folded by the REAL cjena.f_unaccent);
    2. the UPPER-CASED form of each name folds via
       cjena.f_unaccent(lower(upper(name))) to the SAME key — i.e. the
       query-side fold of an all-uppercase accented query lands on the
       stored rows, so no re-fold/re-import of stored rows is needed.
    """

    async def _rows():
        conn = await asyncpg.connect(scratch_db.dsn)
        try:
            return await conn.fetch(
                """
                SELECT slug, name, name_norm,
                       cjena.f_unaccent(lower(upper(name))) AS upper_fold
                FROM cjena.towns ORDER BY slug
                """
            )
        finally:
            await conn.close()

    rows = asyncio.run(_rows())
    assert len(rows) == len(CASE_TOWNS)
    for r in rows:
        slug, norm, upper_fold = r["slug"], r["name_norm"], r["upper_fold"]
        # name_norm must be ASCII-only (diacritic-free) and lowercase.
        assert all(ord(c) < 128 for c in norm), (
            f"{slug}: name_norm still carries non-ASCII: {norm!r}"
        )
        assert norm == norm.lower(), f"{slug}: name_norm not lower: {norm!r}"
        # The uppercase form must fold to the SAME key — the #868 question.
        assert upper_fold == norm, (
            f"{slug}: upper-case fold {upper_fold!r} != stored {norm!r} "
            "(stored rows were folded with a different function; a "
            "re-fold/re-import would be needed)"
        )
    # Explicit issue cases on the stored data.
    by_slug = {r["slug"]: r for r in rows}
    assert by_slug["cepin"]["name_norm"] == "cepin"
    assert by_slug["cepinski-martinci"]["name_norm"] == "cepinski martinci"
    # unaccent folds Đ -> D (standard rules), not DJ: the stored key and the
    # folded query agree on 'dakovo' (q=ĐAKOVO resolves djakovo/radakovo).
    assert by_slug["djakovo"]["name_norm"] == "dakovo"
    assert by_slug["sibenik"]["name_norm"] == "sibenik"
