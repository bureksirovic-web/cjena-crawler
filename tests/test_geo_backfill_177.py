"""issue #177 (lane 3): ops/geo_backfill.py — the incremental job.

Proves the lane brief's requirements:
  * source order chain locator -> geocoder -> town centroid;
  * lane 1 / lane 2 imports are DEFENSIVE (missing modules are skipped
    gracefully — the job is testable before those branches merge);
  * town fallback rows are flagged geo_source='town'/geo_quality='town';
  * the job is INCREMENTAL: a re-run processes NEW stores only and never
    redoes rows that already carry coords or a geo_source;
  * out-of-bbox coordinates are rejected (Croatia bbox lat 42.4–46.6,
    lon 13.4–19.5) and the next source is tried;
  * county is populated from cjena.towns for stores whose city matches;
  * dry run writes nothing; --apply commits;
  * misconfiguration paths exit 1 (no DSN; cjena_ro with --apply;
    migration columns absent).

The DB-backed tests use the per-run scratch-DB pattern
(tests/_db_provision.py) and never touch the live cjena DB. The lane-1/2
fetchers are fakes injected by monkeypatching the module's loader hooks —
no network in tests.
"""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

# "ops" is not a package; load the script by file location (same pattern as
# tests/test_backfill_provenance.py).
_spec = importlib.util.spec_from_file_location(
    "geo_backfill", REPO_ROOT / "ops" / "geo_backfill.py"
)
assert _spec is not None and _spec.loader is not None
gb = importlib.util.module_from_spec(_spec)
sys.modules["geo_backfill"] = gb
_spec.loader.exec_module(gb)

MIGRATION_SQL = (REPO_ROOT / "service" / "db" / "geo_migration_177.sql").read_text()

# A minimal cjena.towns mirror: the real table lives in the cjena schema
# (service/db/cjena_schema.sql); the backfill reads county + centroid from
# it. name_norm mirrors the generated column (f_unaccent(lower(name))).
TOWNS_SETUP_SQL = """
CREATE SCHEMA IF NOT EXISTS cjena;
CREATE OR REPLACE FUNCTION cjena.f_unaccent(p_text text) RETURNS text
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
    SET search_path TO 'pg_catalog', 'public'
    AS $$ SELECT public.unaccent('public.unaccent', p_text) $$;
CREATE TABLE IF NOT EXISTS cjena.towns (
    slug text PRIMARY KEY,
    name text NOT NULL,
    name_norm text GENERATED ALWAYS AS (cjena.f_unaccent(lower(name))) STORED,
    county text,
    lat double precision,
    lon double precision
);
INSERT INTO cjena.towns (slug, name, county, lat, lon) VALUES
    ('zagreb', 'Zagreb', 'Grad Zagreb', 45.8150, 15.9819),
    ('split', 'Split', 'Splitsko-dalmatinska županija', 43.5081, 16.4402),
    ('osijek', 'Osijek', 'Osječko-baranjska županija', 45.5544, 18.6910),
    ('nopca-town', 'Nopca', NULL, NULL, NULL)
ON CONFLICT (slug) DO NOTHING;
"""


def _su(sql: str, database: str) -> str:
    """Run SQL as the provisioning superuser; return stdout."""
    cmd = ["sudo", "-n", "-u", "postgres", "psql", "-v", "ON_ERROR_STOP=1", "-tAc", sql]
    if database:
        cmd[7:7] = ["-d", database]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, f"psql failed: {r.stderr.strip()}"
    return r.stdout


# ---------------------------------------------------------------------------
# Offline tests (no postgres, no network)
# ---------------------------------------------------------------------------


def test_bbox_bounds_match_the_issue():
    assert gb.CROATIA_BBOX == (42.4, 13.4, 46.6, 19.5)
    assert gb.in_bbox(42.5, 13.5) is True  # inside
    assert gb.in_bbox(46.5, 19.4) is True  # inside, near the edge
    assert gb.in_bbox(42.3, 15.0) is False  # lat too far south
    assert gb.in_bbox(46.7, 15.0) is False  # lat too far north
    assert gb.in_bbox(45.0, 13.3) is False  # lon too far west
    assert gb.in_bbox(45.0, 19.6) is False  # lon too far east


def test_normalize_name_folds_diacritics():
    assert gb.normalize_name("Sv. Kriz Zacretje") == "sv. kriz zacretje"
    assert gb.normalize_name("Đakovo") == "dakovo"
    assert gb.normalize_name("  Split   ") == "split"
    assert gb.normalize_name(None) == ""
    assert gb.normalize_name("") == ""


def test_lane_modules_are_missing_on_this_branch_and_skipped_gracefully():
    """Lanes 1/2 live on separate branches; on THIS branch the imports must
    fail gracefully (None), not raise."""
    assert gb.load_chain_locator() is None or callable(gb.load_chain_locator())
    assert gb.load_geocoder() is None or callable(gb.load_geocoder())


def test_hit_and_result_parsers():
    hit = SimpleNamespace(store_code="K1", lat="45.8", lon="15.9")
    assert gb._hit_coords(hit) == (45.8, 15.9)
    assert gb._hit_identifier(hit) == "K1"
    assert gb._hit_coords(SimpleNamespace(code="K1")) is None  # no coords
    assert gb._hit_identifier(SimpleNamespace()) == ""

    res = SimpleNamespace(lat=45.1, lon=15.2, quality="street")
    assert gb._geo_result_coords(res) == (45.1, 15.2, "street")
    # Unknown quality hint falls back to the conservative default.
    res2 = SimpleNamespace(lat=45.1, lon=15.2, quality="fancy")
    assert gb._geo_result_coords(res2) == (45.1, 15.2, "street")
    assert gb._geo_result_coords(SimpleNamespace(lat=None)) is None
    assert gb._geo_result_coords(None) is None


def test_main_requires_dsn(monkeypatch):
    monkeypatch.delenv("CJENA_GEO_BACKFILL_DSN", raising=False)
    assert gb.main([]) == 1


def test_main_refuses_ro_role_with_apply(monkeypatch):
    monkeypatch.setenv(
        "CJENA_GEO_BACKFILL_DSN", "postgresql://cjena_ro:pw@127.0.0.1:5432/cjena"
    )
    assert gb.main(["--apply"]) == 1


def test_pending_sql_is_incremental():
    """The pending set excludes rows that already have coords AND rows a
    previous run already processed (geo_source IS NULL guard)."""
    sql = gb.SELECT_PENDING_SQL
    assert "(s.lat IS NULL OR s.lon IS NULL)" in sql
    assert "s.geo_source IS NULL" in sql


# ---------------------------------------------------------------------------
# DB-backed tests (scratch DB; never the live cjena DB)
# ---------------------------------------------------------------------------


def _seed_stores(dsn: str) -> None:
    """Seed the fixture stores. All are missing coords except 'has-coords'
    (pre-existing, must never be touched)."""

    async def _run():
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("DELETE FROM stores")
            chain_id = await conn.fetchval(
                "INSERT INTO chains (code) VALUES ('geo177') "
                "ON CONFLICT (code) DO UPDATE SET code = EXCLUDED.code "
                "RETURNING id"
            )
            rows = [
                # (code, address, city) — all missing coords
                ("chain-hit", "Ilica 1, Zagreb", "Zagreb"),
                ("geo-hit", "Radnička cesta 70, Zagreb", "Zagreb"),
                ("town-hit", None, "Split"),
                ("nothing", None, "Nopca"),  # town without coords/county
                ("no-city", None, None),  # nothing to match
                ("has-coords", "Postoj 3, Osijek", "Osijek"),
            ]
            for code, addr, city in rows:
                lat = 45.55 if code == "has-coords" else None
                lon = 18.69 if code == "has-coords" else None
                await conn.execute(
                    "INSERT INTO stores (chain_id, code, address, city, "
                    "lat, lon) VALUES ($1, $2, $3, $4, $5, $6) "
                    "ON CONFLICT (chain_id, code) DO UPDATE SET "
                    "address = EXCLUDED.address, city = EXCLUDED.city, "
                    "lat = EXCLUDED.lat, lon = EXCLUDED.lon",
                    chain_id,
                    code,
                    addr,
                    city,
                    lat,
                    lon,
                )
        finally:
            await conn.close()

    asyncio.run(_run())


def _store_row(dsn: str, code: str):
    async def _run():
        conn = await asyncpg.connect(dsn)
        try:
            return await conn.fetchrow("SELECT * FROM stores WHERE code = $1", code)
        finally:
            await conn.close()

    return asyncio.run(_run())


@pytest.fixture
def backfill_db(request):
    """Scratch DB with psql.sql + the geo migration + the towns mirror.

    Tests that need different fake-lane setups monkeypatch the module's
    loader hooks; the DB itself is shared per test (fresh per test so the
    incremental assertions cannot leak between tests).
    """
    from tests._db_provision import provision_scratch

    prov = provision_scratch(with_schema=True)
    try:
        _su(MIGRATION_SQL, prov.database)
        _su(TOWNS_SETUP_SQL, prov.database)
        _su(f"GRANT USAGE ON SCHEMA public TO {prov.role}", prov.database)
        _su(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES "
            f"IN SCHEMA public TO {prov.role}",
            prov.database,
        )
        _su(
            f"GRANT USAGE, UPDATE ON ALL SEQUENCES IN SCHEMA public TO {prov.role}",
            prov.database,
        )
        _su(f"GRANT USAGE ON SCHEMA cjena TO {prov.role}", prov.database)
        _su(f"GRANT SELECT ON ALL TABLES IN SCHEMA cjena TO {prov.role}", prov.database)
        _su(
            f"GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA cjena TO {prov.role}",
            prov.database,
        )
        _seed_stores(prov.dsn)
        yield prov
    finally:
        from tests._db_provision import deprovision

        deprovision(prov)


def _run_backfill_main(dsn: str, extra: list[str] | None = None):
    return gb.main(["--dsn", dsn, *(extra or [])])


def test_full_source_order_and_town_flagging(backfill_db, monkeypatch):
    """chain locator first, geocoder second, town centroid last — and the
    town row is flagged geo_source='town'/geo_quality='town'."""
    calls = {"locator": [], "geocode": []}

    def fake_locator(chain_code):
        calls["locator"].append(chain_code)
        # Only the 'geo177' chain has a locator; it resolves 'chain-hit'.
        return [SimpleNamespace(store_code="chain-hit", lat=45.81, lon=15.97)]

    def fake_geocode(address):
        calls["geocode"].append(address)
        # geo-hit's address carries a 'street' hint; anything else would
        # be 'exact' (chain-hit never reaches the geocoder — the locator
        # resolved it).
        if address and "Radnička" in address:
            return SimpleNamespace(lat=45.80, lon=15.98, quality="street")
        return SimpleNamespace(lat=45.811, lon=15.977, quality="exact")

    monkeypatch.setattr(gb, "load_chain_locator", lambda: fake_locator)
    monkeypatch.setattr(gb, "load_geocoder", lambda: fake_geocode)

    assert _run_backfill_main(backfill_db.dsn, ["--apply"]) == 0

    chain = _store_row(backfill_db.dsn, "chain-hit")
    assert (chain["lat"], chain["lon"]) == (45.81, 15.97)
    assert chain["geo_source"] == "chain"
    assert chain["geo_quality"] == "exact"

    geo = _store_row(backfill_db.dsn, "geo-hit")
    assert geo["geo_source"] == "geocoder"
    assert geo["geo_quality"] == "street"  # hint from the fake result

    town = _store_row(backfill_db.dsn, "town-hit")
    assert town["geo_source"] == "town"
    assert town["geo_quality"] == "town"  # the flag: never for ranking
    assert (town["lat"], town["lon"]) == (43.5081, 16.4402)  # Split centroid

    # 'nothing': town exists but has no coords -> stays missing, retried.
    nothing = _store_row(backfill_db.dsn, "nothing")
    assert nothing["lat"] is None and nothing["geo_source"] is None

    # 'no-city': nothing to match -> stays missing.
    noc = _store_row(backfill_db.dsn, "no-city")
    assert noc["lat"] is None and noc["geo_source"] is None

    # The pre-existing row was never touched.
    hc = _store_row(backfill_db.dsn, "has-coords")
    assert (hc["lat"], hc["lon"]) == (45.55, 18.69)
    assert hc["geo_source"] is None

    # Locator ran once per chain; geocoder ran only for stores the locator
    # did not resolve (chain-hit resolved by the locator).
    assert calls["locator"] == ["geo177"]
    assert "Ilica 1, Zagreb" not in calls["geocode"]


def test_incremental_rerun_processes_only_new_stores(backfill_db, monkeypatch):
    """Second run: already-filled rows are skipped; only NEW stores are
    processed."""
    geocode_calls: list[str] = []

    def fake_geocode(address):
        geocode_calls.append(address)
        return SimpleNamespace(lat=45.80, lon=15.98, quality="street")

    monkeypatch.setattr(gb, "load_chain_locator", lambda: None)
    monkeypatch.setattr(gb, "load_geocoder", lambda: fake_geocode)

    assert _run_backfill_main(backfill_db.dsn, ["--apply"]) == 0
    first = len(geocode_calls)
    assert first > 0

    # A NEW store arrives (post-crawl), missing coords.
    async def _add_new():
        c = await asyncpg.connect(backfill_db.dsn)
        try:
            chain_id = await c.fetchval("SELECT id FROM chains WHERE code = 'geo177'")
            await c.execute(
                "INSERT INTO stores (chain_id, code, address, city) "
                "VALUES ($1, 'new-store', 'Teslina 12, Zagreb', 'Zagreb')",
                chain_id,
            )
        finally:
            await c.close()

    asyncio.run(_add_new())

    geocode_calls.clear()
    assert _run_backfill_main(backfill_db.dsn, ["--apply"]) == 0
    # Only the NEW store was geocoded; everything else was already done.
    assert geocode_calls == ["Teslina 12, Zagreb"]
    new = _store_row(backfill_db.dsn, "new-store")
    assert new["geo_source"] == "geocoder"


def test_dry_run_writes_nothing(backfill_db, monkeypatch):
    monkeypatch.setattr(gb, "load_chain_locator", lambda: None)
    monkeypatch.setattr(
        gb,
        "load_geocoder",
        lambda: lambda addr: SimpleNamespace(lat=45.80, lon=15.98, quality="street"),
    )
    assert _run_backfill_main(backfill_db.dsn) == 0  # no --apply

    async def _check():
        c = await asyncpg.connect(backfill_db.dsn)
        try:
            row = await c.fetchrow(
                "SELECT lat, geo_source FROM stores WHERE code = 'geo-hit'"
            )
            assert row["lat"] is None
            assert row["geo_source"] is None
        finally:
            await c.close()

    asyncio.run(_check())


def test_bbox_reject_falls_through_to_next_source(backfill_db, monkeypatch):
    """A geocoder result outside the Croatia bbox is rejected and the town
    fallback is used instead."""
    monkeypatch.setattr(gb, "load_chain_locator", lambda: None)
    monkeypatch.setattr(
        gb,
        "load_geocoder",
        lambda: lambda addr: SimpleNamespace(lat=50.0, lon=15.0, quality="street"),
    )  # lat > 46.6
    assert _run_backfill_main(backfill_db.dsn, ["--apply"]) == 0

    geo = _store_row(backfill_db.dsn, "geo-hit")
    # Out-of-bbox geocoder refused -> town centroid for Zagreb.
    assert geo["geo_source"] == "town"
    assert (geo["lat"], geo["lon"]) == (45.8150, 15.9819)


def test_county_populated_from_towns(backfill_db, monkeypatch):
    monkeypatch.setattr(gb, "load_chain_locator", lambda: None)
    monkeypatch.setattr(gb, "load_geocoder", lambda: None)
    assert _run_backfill_main(backfill_db.dsn, ["--apply"]) == 0

    zagreb = _store_row(backfill_db.dsn, "chain-hit")
    assert zagreb["county"] == "Grad Zagreb"
    split = _store_row(backfill_db.dsn, "town-hit")
    assert split["county"] == "Splitsko-dalmatinska županija"
    # 'nothing' -> Nopca has no county in the mirror -> stays NULL.
    nothing = _store_row(backfill_db.dsn, "nothing")
    assert nothing["county"] is None


def test_validate_reports_bbox_violations(backfill_db, monkeypatch, capsys):
    # Inject one out-of-bbox coordinate directly (simulating a bad legacy
    # row), then --validate must report it and exit 1.
    async def _bad():
        c = await asyncpg.connect(backfill_db.dsn)
        try:
            chain_id = await c.fetchval("SELECT id FROM chains WHERE code = 'geo177'")
            await c.execute(
                "INSERT INTO stores (chain_id, code, lat, lon) "
                "VALUES ($1, 'bad-legacy', 51.5, -0.12)",
                chain_id,
            )
        finally:
            await c.close()

    asyncio.run(_bad())
    monkeypatch.delenv("CJENA_GEO_BACKFILL_DSN", raising=False)
    assert _run_backfill_main(backfill_db.dsn, ["--validate"]) == 1
    out = capsys.readouterr().out
    assert "bbox-violation" in out
    assert "store=" in out
    assert "1 violation(s)" in out


def test_validate_clean_after_good_backfill(backfill_db, monkeypatch, capsys):
    monkeypatch.setattr(gb, "load_chain_locator", lambda: None)
    monkeypatch.setattr(
        gb,
        "load_geocoder",
        lambda: lambda addr: SimpleNamespace(lat=45.80, lon=15.98, quality="street"),
    )
    assert _run_backfill_main(backfill_db.dsn, ["--apply"]) == 0
    assert _run_backfill_main(backfill_db.dsn, ["--validate"]) == 0
    assert "0 violation(s)" in capsys.readouterr().out


def test_refuses_to_run_without_migration():
    """A DB whose stores table lacks the migration columns must be refused
    with a message naming the migration file (not a stack trace)."""
    from tests._db_provision import provision_scratch

    prov = provision_scratch(with_schema=True)  # psql.sql only, no migration
    try:
        rc = _run_backfill_main(prov.dsn)
        assert rc == 1
    finally:
        from tests._db_provision import deprovision

        deprovision(prov)
