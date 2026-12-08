#!/usr/bin/env python3
"""Incremental coordinate/county backfill for ``public.stores`` (issue #177,
lane 3 — schema migration + backfill job).

WHAT IT DOES
    For every store that still has no coordinates, try the sources in the
    order the issue prescribes (adopt, don't build — P23b):

      (a) the chain's own store locator — lane 1's
          ``crawler.store.locator.fetch_chain_locator(chain_code)``, when
          that module exists and the chain has a locator;
      (b) the geocoder — lane 2's ``crawler.store.geocoder_client.geocode``
          on the store's ``address``;
      (c) the town centroid — ``cjena.towns`` matched on the store's city
          (normalized), written with ``geo_source='town'`` and
          ``geo_quality='town'``. Town coordinates are a FLAG, not a
          location: rows with ``geo_quality='town'`` must never be used for
          nearest-store ranking (contract, geo-177-contract.md lane 3).

    Lanes 1 and 2 live on separate branches (``lane/locator-177``,
    ``lane/geocoder-177``) and merge independently, so both imports are
    DEFENSIVE (try/except ImportError/AttributeError): a missing lane is
    skipped gracefully and the job still runs with the remaining sources.
    This keeps the job testable before those branches merge.

    Separately, every store whose ``county`` is NULL gets its county from
    ``cjena.towns.county`` (the towns table carries the county for all
    6,791 towns — measured 2026-12-08 via cjena_ro). This closes the
    ``stores.county`` half of acceptance #4 without inventing a
    city->county list.

INCREMENTAL (acceptance #5)
    The pending set is exactly::

        (lat IS NULL OR lon IS NULL) AND geo_source IS NULL

    * rows that already carry coordinates (from a crawl) are never touched;
    * rows a previous run already filled (any geo_source) are never redone;
    * a store whose every source failed stays NULL/NULL and is retried on
      the next run — failures are never marked as done.
    Re-running after every crawl processes NEW stores only.

QUALITY MAPPING (documented decision, geo-migration-177-report.md)
    * chain locator hit        -> geo_quality='exact'  (official chain
      coordinates for that store);
    * geocoder result          -> the result's quality hint when it is one
      of exact|street|town, else 'street' (conservative default);
    * town centroid            -> geo_quality='town'.

BBOX VALIDATION (acceptance #4, bbox half)
    Every candidate coordinate is validated against the Croatia bbox
    lat 42.4–46.6, lon 13.4–19.5 BEFORE it is written; an out-of-bbox
    coordinate rejects that source and the next source is tried.
    ``--validate`` re-checks every stored coordinate (read-only) and
    reports violations.

GUARDS
    * DSN is REQUIRED (--dsn or CJENA_GEO_BACKFILL_DSN). No fallback: a
      silent default could point at the live cjena DB.
    * Dry run is the DEFAULT: the whole run happens inside one transaction
      that is rolled back; exact counts are printed, nothing is written.
      ``--apply`` commits.
    * ``--apply`` refuses the read-only role (cjena_ro): a writer is needed.
    * HARD RULE (issue #177): test lanes must never point this script at
      the live cjena DB — verify against a scratch DB first
      (tests/test_geo_backfill_177.py provisions one per run). Applying the
      migration to prod is the OPERATOR's step; this script refuses to run
      when the migration columns are missing and names the migration file.
    * Read-only modes (``--validate``, ``--spot-check``) work with cjena_ro.

USAGE
    Dry run (default — writes nothing, prints the plan with exact counts)::

        CJENA_GEO_BACKFILL_DSN=... uv run python ops/geo_backfill.py

    Apply::

        CJENA_GEO_BACKFILL_DSN=... uv run python ops/geo_backfill.py --apply

    Bbox validation report (read-only; acceptance #4)::

        CJENA_GEO_BACKFILL_DSN=... uv run python ops/geo_backfill.py --validate

    Spot-check sample for the operator/lane to verify against a second
    source (acceptance #3; read-only, writes a CSV)::

        CJENA_GEO_BACKFILL_DSN=... uv run python ops/geo_backfill.py \
            --spot-check 30 --spot-out /tmp/geo177-spotcheck.csv

EXIT CODES
    0  run complete (dry run or apply); skipped sources are warnings.
    1  misconfiguration: missing DSN, read-only role with --apply,
       migration columns absent, or an unreadable spot-check output path.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import os
import sys
import unicodedata
from dataclasses import dataclass

import asyncpg

#: Croatia bbox to validate against (issue #177 acceptance #4; the contract
#: file names the same numbers). lat_min, lon_min, lat_max, lon_max.
CROATIA_BBOX: tuple[float, float, float, float] = (42.4, 13.4, 46.6, 19.5)

#: Allowed values, pinned by the CHECK constraints in
#: service/db/geo_migration_177.sql.
GEO_SOURCES: tuple[str, ...] = ("chain", "geocoder", "town")
GEO_QUALITIES: tuple[str, ...] = ("exact", "street", "town")

#: The migration this script depends on. Refuse to run without it rather
#: than writing to columns that do not exist.
MIGRATION_FILE = "service/db/geo_migration_177.sql"

_MIGRATION_COLUMNS: tuple[str, ...] = ("geo_source", "geo_quality", "county")

#: Stores still needing coordinates AND never processed by a backfill run.
SELECT_PENDING_SQL = """
SELECT s.id, s.chain_id, c.code AS chain_code, s.code, s.address, s.city
FROM public.stores s
JOIN public.chains c ON c.id = s.chain_id
WHERE (s.lat IS NULL OR s.lon IS NULL)
  AND s.geo_source IS NULL
ORDER BY s.id
"""

#: Stores missing a county (independent of coordinates).
SELECT_PENDING_COUNTY_SQL = """
SELECT s.id, s.city
FROM public.stores s
WHERE s.county IS NULL
  AND s.city IS NOT NULL
  AND s.city <> ''
ORDER BY s.id
"""

#: Town lookup by normalized city name. Prefers towns that actually carry
#: coordinates (for the centroid fallback) and, for the county lookup, any
#: town with a county; deterministic ordering either way.
TOWN_COORD_SQL = """
SELECT t.lat, t.lon
FROM cjena.towns t
WHERE t.name_norm = cjena.f_unaccent(lower($1))
  AND t.lat IS NOT NULL AND t.lon IS NOT NULL
ORDER BY t.name, t.slug
LIMIT 1
"""

TOWN_COUNTY_SQL = """
SELECT t.county
FROM cjena.towns t
WHERE t.name_norm = cjena.f_unaccent(lower($1))
  AND t.county IS NOT NULL
ORDER BY (t.lat IS NOT NULL) DESC, t.name, t.slug
LIMIT 1
"""

UPDATE_COORDS_SQL = """
UPDATE public.stores
SET lat = $2, lon = $3, geo_source = $4, geo_quality = $5
WHERE id = $1
  AND (lat IS NULL OR lon IS NULL)
  AND geo_source IS NULL
"""

UPDATE_COUNTY_SQL = """
UPDATE public.stores
SET county = $2
WHERE id = $1
  AND county IS NULL
"""

#: bbox violation report (acceptance #4, bbox half).
BBOX_VIOLATIONS_SQL = """
SELECT id, chain_id, lat, lon, geo_source, geo_quality
FROM public.stores
WHERE lat IS NOT NULL AND lon IS NOT NULL
  AND (lat < $1 OR lat > $3 OR lon < $2 OR lon > $4)
ORDER BY id
"""


def in_bbox(lat: float, lon: float) -> bool:
    """True when (lat, lon) is inside the Croatia bbox."""
    lat_min, lon_min, lat_max, lon_max = CROATIA_BBOX
    return lat_min <= lat <= lat_max and lon_min <= lon <= lon_max


def normalize_name(text: str | None) -> str:
    """Fold a city/address for matching: diacritics stripped, lowercased,
    whitespace collapsed. Mirrors the normalization intent of
    crawler/store/cities.py without importing it (that module maps raw
    chain city spellings; this is a matching key)."""
    if not text:
        return ""
    text = text.replace("Đ", "D").replace("đ", "d")
    text = "".join(
        c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn"
    )
    return " ".join(text.lower().split())


# ---------------------------------------------------------------------------
# Lane 1 / lane 2 adapters — defensive imports so this job is testable and
# runnable before those branches merge (contract: lanes compose at merge).
# ---------------------------------------------------------------------------


def load_chain_locator():
    """Lane 1's ``fetch_chain_locator`` or None when the branch has not
    merged / the chain has no locator module yet."""
    try:
        from crawler.store import locator  # noqa: PLC0415

        fn = getattr(locator, "fetch_chain_locator", None)
        return fn if callable(fn) else None
    except ImportError:
        return None


def load_geocoder():
    """Lane 2's ``geocode`` or None when the branch has not merged."""
    try:
        from crawler.store import geocoder_client  # noqa: PLC0415

        fn = getattr(geocoder_client, "geocode", None)
        return fn if callable(fn) else None
    except ImportError:
        return None


def _hit_coords(hit) -> tuple[float, float] | None:
    """Extract (lat, lon) from a lane-1 LocatorHit, tolerating the field
    names the eventual module settles on. None when unusable."""
    for lat_name in ("lat", "latitude"):
        for lon_name in ("lon", "lng", "longitude"):
            lat = getattr(hit, lat_name, None)
            lon = getattr(hit, lon_name, None)
            if lat is None or lon is None:
                continue
            try:
                return float(lat), float(lon)
            except (TypeError, ValueError):
                continue
    return None


def _hit_identifier(hit) -> str:
    """The store identifier a lane-1 hit carries (store code or address)."""
    for name in ("store_code", "code", "address", "identifier"):
        val = getattr(hit, name, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _geo_result_coords(result) -> tuple[float, float, str] | None:
    """Extract (lat, lon, quality) from a lane-2 GeoResult. The quality
    hint passes through when it is one of the allowed values; otherwise the
    conservative default 'street' is used (documented decision)."""
    lat = getattr(result, "lat", None)
    lon = getattr(result, "lon", None)
    if lat is None or lon is None:
        return None
    try:
        lat_f, lon_f = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    quality = getattr(result, "quality", None)
    if quality not in GEO_QUALITIES:
        quality = "street"
    return lat_f, lon_f, str(quality)


@dataclass
class BackfillCounts:
    """Exact counts for one run (printed by main, asserted by tests)."""

    pending: int = 0
    filled_chain: int = 0
    filled_geocoder: int = 0
    filled_town: int = 0
    still_missing: int = 0
    bbox_rejects: int = 0
    county_filled: int = 0
    county_unmatched: int = 0
    locator_chains: list[str] | None = None
    geocoder_available: bool = False


async def _pending(conn) -> list[asyncpg.Record]:
    return await conn.fetch(SELECT_PENDING_SQL)


async def _run_backfill(conn) -> BackfillCounts:
    counts = BackfillCounts()
    pending = await _pending(conn)
    counts.pending = len(pending)
    if not pending:
        return counts

    locator = load_chain_locator()
    geocoder = load_geocoder()
    counts.geocoder_available = geocoder is not None
    counts.locator_chains = []

    # One locator fetch per chain that has one (<=1 req/s per host is the
    # fetcher's own etiquette, per the contract).
    chain_hits: dict[str, list] = {}
    if locator is not None:
        for chain_code in sorted({r["chain_code"] for r in pending}):
            try:
                hits = locator(chain_code)
                if asyncio.iscoroutine(hits):  # tolerate an async fetcher
                    hits = await hits
                hits = hits or []
            except Exception as exc:  # a failing locator must not kill the run
                print(
                    f"warn: chain locator for {chain_code} failed: {exc}",
                    file=sys.stderr,
                )
                hits = []
            if hits:
                chain_hits[chain_code] = list(hits)
                counts.locator_chains.append(chain_code)

    for row in pending:
        store_id = row["id"]
        written = False

        # (a) chain locator: match on store code, then normalized address.
        if not written and row["chain_code"] in chain_hits:
            hits = chain_hits[row["chain_code"]]
            code = normalize_name(row["code"])
            addr = normalize_name(row["address"])
            for hit in hits:
                ident = normalize_name(_hit_identifier(hit))
                if not ident:
                    continue
                if (code and ident == code) or (addr and ident == addr):
                    coords = _hit_coords(hit)
                    if coords is None:
                        continue
                    lat, lon = coords
                    if not in_bbox(lat, lon):
                        counts.bbox_rejects += 1
                        continue
                    await conn.execute(
                        UPDATE_COORDS_SQL, store_id, lat, lon, "chain", "exact"
                    )
                    counts.filled_chain += 1
                    written = True
                    break

        # (b) geocoder on the store address.
        if not written and geocoder is not None and row["address"]:
            try:
                result = geocoder(row["address"])
                if asyncio.iscoroutine(result):  # tolerate an async client
                    result = await result
            except Exception as exc:
                print(
                    f"warn: geocode failed for store {store_id}: {exc}", file=sys.stderr
                )
                result = None
            parsed = _geo_result_coords(result) if result is not None else None
            if parsed is not None:
                lat, lon, quality = parsed
                if not in_bbox(lat, lon):
                    counts.bbox_rejects += 1
                else:
                    await conn.execute(
                        UPDATE_COORDS_SQL, store_id, lat, lon, "geocoder", quality
                    )
                    counts.filled_geocoder += 1
                    written = True

        # (c) town centroid — flagged, never for nearest-store ranking.
        if not written and row["city"]:
            town = await conn.fetchrow(TOWN_COORD_SQL, row["city"])
            if town is not None and in_bbox(town["lat"], town["lon"]):
                await conn.execute(
                    UPDATE_COORDS_SQL,
                    store_id,
                    town["lat"],
                    town["lon"],
                    "town",
                    "town",
                )
                counts.filled_town += 1
                written = True

        if not written:
            counts.still_missing += 1

    return counts


async def _run_county_fill(conn) -> BackfillCounts:
    counts = BackfillCounts()
    rows = await conn.fetch(SELECT_PENDING_COUNTY_SQL)
    for row in rows:
        county = await conn.fetchrow(TOWN_COUNTY_SQL, row["city"])
        if county is None:
            counts.county_unmatched += 1
            continue
        await conn.execute(UPDATE_COUNTY_SQL, row["id"], county["county"])
        counts.county_filled += 1
    return counts


async def _validate_bbox(conn) -> list[asyncpg.Record]:
    return await conn.fetch(
        BBOX_VIOLATIONS_SQL,
        CROATIA_BBOX[0],
        CROATIA_BBOX[1],
        CROATIA_BBOX[2],
        CROATIA_BBOX[3],
    )


async def _spot_check_sample(conn, n: int) -> list[asyncpg.Record]:
    return await conn.fetch(
        """
        SELECT s.id, c.code AS chain_code, s.code, s.city, s.address,
               s.lat, s.lon, s.geo_source, s.geo_quality, s.county
        FROM public.stores s
        JOIN public.chains c ON c.id = s.chain_id
        WHERE s.lat IS NOT NULL AND s.lon IS NOT NULL
        ORDER BY random()
        LIMIT $1
        """,
        n,
    )


async def _migration_applied(conn) -> bool:
    rows = await conn.fetch(
        """
        SELECT a.attname
        FROM pg_attribute a
        JOIN pg_class c ON c.oid = a.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = 'stores'
          AND a.attname = ANY($1::text[])
          AND a.attnum > 0 AND NOT a.attisdropped
        """,
        list(_MIGRATION_COLUMNS),
    )
    return len(rows) == len(_MIGRATION_COLUMNS)


def _dsn_role(dsn: str) -> str | None:
    """The username component of a DSN, for the cjena_ro --apply guard."""
    try:
        rest = dsn.split("://", 1)[1]
        userinfo = rest.split("@", 1)[0]
        if ":" in userinfo:
            return userinfo.split(":", 1)[0] or None
        return userinfo or None
    except IndexError:
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument(
        "--dsn",
        default=os.environ.get("CJENA_GEO_BACKFILL_DSN", ""),
        help="PostgreSQL DSN (or CJENA_GEO_BACKFILL_DSN). Required — there "
        "is deliberately no default DB: a silent fallback could point at "
        "the live cjena DB.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Commit the backfill (default: dry run, transaction rolled back).",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Read-only bbox validation report over all stored "
        "coordinates (acceptance #4); exits 1 when violations are found.",
    )
    parser.add_argument(
        "--spot-check",
        type=int,
        default=0,
        metavar="N",
        help="Read-only: write a CSV sample of N random stores with "
        "coordinates for verification against a second source "
        "(acceptance #3).",
    )
    parser.add_argument(
        "--spot-out",
        default="",
        help="Output path for --spot-check (default: stdout).",
    )
    args = parser.parse_args(argv)

    if not args.dsn:
        print(
            "error: --dsn / CJENA_GEO_BACKFILL_DSN is required "
            "(no default DB — a silent fallback could point at live cjena)",
            file=sys.stderr,
        )
        return 1

    if args.apply and _dsn_role(args.dsn) == "cjena_ro":
        print(
            "error: --apply with the read-only role cjena_ro cannot "
            "write; use a writer role (cjena_rw) or a scratch DB role",
            file=sys.stderr,
        )
        return 1

    spot_out = args.spot_out or None

    async def _run() -> int:
        conn = await asyncpg.connect(args.dsn)
        try:
            if args.validate:
                violations = await _validate_bbox(conn)
                for v in violations:
                    print(
                        f"bbox-violation store={v['id']} "
                        f"lat={v['lat']} lon={v['lon']} "
                        f"geo_source={v['geo_source']} "
                        f"geo_quality={v['geo_quality']}"
                    )
                print(
                    f"bbox validation: {len(violations)} violation(s) "
                    f"outside lat {CROATIA_BBOX[0]}–{CROATIA_BBOX[2]}, "
                    f"lon {CROATIA_BBOX[1]}–{CROATIA_BBOX[3]}"
                )
                return 1 if violations else 0

            if args.spot_check:
                rows = await _spot_check_sample(conn, args.spot_check)
                fields = [
                    "id",
                    "chain_code",
                    "code",
                    "city",
                    "address",
                    "lat",
                    "lon",
                    "geo_source",
                    "geo_quality",
                    "county",
                ]
                fh = open(spot_out, "w", newline="") if spot_out else sys.stdout
                try:
                    writer = csv.writer(fh)
                    writer.writerow(fields)
                    for r in rows:
                        writer.writerow([r[f] for f in fields])
                finally:
                    if spot_out:
                        fh.close()
                print(
                    f"spot-check sample: {len(rows)} row(s)"
                    + (f" -> {spot_out}" if spot_out else "")
                )
                return 0

            if not await _migration_applied(conn):
                print(
                    f"error: migration not applied — columns "
                    f"{', '.join(_MIGRATION_COLUMNS)} are missing from "
                    f"public.stores. Apply {MIGRATION_FILE} first "
                    f"(operator step for prod).",
                    file=sys.stderr,
                )
                return 1

            # One transaction for the whole run. Dry run (the default):
            # rolled back, so nothing is written — the network fetchers
            # (lanes 1/2) still run so the counts are real. --apply:
            # committed.
            trx = conn.transaction()
            await trx.start()
            try:
                counts = await _run_backfill(conn)
                county = await _run_county_fill(conn)
                if args.apply:
                    await trx.commit()
                else:
                    await trx.rollback()
            except Exception:
                await trx.rollback()
                raise

            print(f"pending stores (no coords, never processed): {counts.pending}")
            print(
                f"filled from chain locator: {counts.filled_chain} "
                f"(chains with a locator: "
                f"{', '.join(counts.locator_chains or []) or 'none'})"
            )
            print(
                f"filled from geocoder: {counts.filled_geocoder} "
                f"(geocoder available: {counts.geocoder_available})"
            )
            print(
                f"filled from town centroid (flagged, NOT for nearest-"
                f"store ranking): {counts.filled_town}"
            )
            print(f"still missing (retried next run): {counts.still_missing}")
            print(f"bbox rejects (out-of-bbox coords refused): {counts.bbox_rejects}")
            print(
                f"county filled: {county.county_filled}; unmatched city: "
                f"{county.county_unmatched}"
            )
            print(
                "dry run — nothing written"
                if not args.apply
                else "applied — changes committed"
            )
            return 0
        finally:
            await conn.close()

    return asyncio.run(_run())


if __name__ == "__main__":
    sys.exit(main())
