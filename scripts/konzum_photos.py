#!/usr/bin/env python3
"""Konzum product photos from the existing facts cache (cjena-crawler#307).

Downloads chain product photos for the products we already track, using ONLY
the product pages cached on disk by scripts/konzum_facts.py (issue #178):
cached HTML is never re-fetched and the sitemap is never touched. For each
cached page the script extracts a product image URL (staging
``product_info.image_url`` wins, then JSON-LD ``image``, then the HTML
``og:image`` meta), resolves the product EAN with the SAME matching rules as
the facts crawler (a check-digit-valid page EAN wins; otherwise the chain
article code via chain_products), and stores the photo through the shared
photo helper (``crawler.store.photo_store.PhotoStore``) — one sequential
store, ``force=False`` by default, robots.txt honoured per host, <= 1 req/s,
generic User-Agent. Stored originals and their metadata rows go to the
STAGING database only (cjena_facts_konzum); production is never written.

Coverage (binding decision, issue #307): the denominator counts distinct
valid Konzum EANs that have ``chain_prices`` rows across >= 2 distinct
chains (schemas per service/db/psql.sql products/chain_products/
chain_prices); the numerator requires a STORED Konzum photo for that EAN.
The measured fraction is printed; any shortfall below 70% is explained per
EAN (no image on page / fetch failed / not in cache).

Mandatory rules honored:
- never fetches a product page or the sitemap: reads only the facts cache;
- all HTTP goes through LocatorHttp (robots fail-closed, throttle, retries);
- photos live under PHOTO_ROOT (default /mnt/e/cjena/photos), never in the
  repo and never in /tmp (issue #388 item 1);
- chain imagery stays proprietary/display-only (CHAIN_IMAGE_LICENSE);
- resumable: PhotoStore skips a photo already on disk with the same sha256,
  so a rerun downloads nothing and re-upserts the staging rows.

The live cjena DB is read-only; its DSN is never hard-coded (see
``konzum_facts.resolve_live_dsn``). All writes go to the staging DB.

Usage:
  uv run python scripts/konzum_photos.py                # full run
  uv run python scripts/konzum_photos.py --force        # re-download
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import asyncpg  # noqa: E402

from crawler.store.locator import (  # noqa: E402
    LocatorBlocked,
    LocatorError,
    LocatorHttp,
)
from crawler.store.photo_store import (  # noqa: E402
    PhotoStore,
    PhotoStoreError,
    # Luna FIX (PR #483): the canonical "is this a readable image?" check —
    # full decode (Pillow ``img.load()``), not just a header parse. Imported
    # rather than reimplemented so the coverage count and PhotoStore share
    # ONE validation semantic (broad except incl. DecompressionBombError).
    _is_valid_image,
)
from scripts import konzum_facts as kf  # noqa: E402
from scripts.photo_store_dryrun import write_staging_rows  # noqa: E402

#: Source label for the ``product_photo`` rows written by this script.
SOURCE = "konzum"

#: Photo store root (same location as the #388 dry run; never the repo,
#: never /tmp — enforced by PhotoStore/validate_photo_root).
DEFAULT_PHOTO_ROOT = "/mnt/e/cjena/photos"

#: Image-URL priority per EAN (binding decision): the staging
#: product_info.image_url pointer wins, then the page's JSON-LD image,
#: then the HTML og:image meta.
IMAGE_SOURCE_PRIORITY = {"staging": 0, "jsonld": 1, "og_image": 2}

#: ``og:image`` meta tag, either attribute order, either quoting style.
_OG_IMAGE_RE = re.compile(
    r"<meta[^>]+(?:property|name)\s*=\s*[\"']og:image[\"'][^>]+"
    r"content\s*=\s*[\"']([^\"']+)[\"']"
    r"|<meta[^>]+content\s*=\s*[\"']([^\"']+)[\"'][^>]+"
    r"(?:property|name)\s*=\s*[\"']og:image[\"']",
    re.I,
)

#: Coverage denominator (binding decision): distinct valid EANs with
#: chain_prices rows across >= 2 distinct chains. Tables per
#: service/db/psql.sql (products, chain_products, chain_prices).
ELIGIBLE_EANS_SQL = """
    SELECT p.ean
    FROM products p
    JOIN chain_products cp ON cp.product_id = p.id
    JOIN chain_prices cpr ON cpr.chain_product_id = cp.id
    WHERE p.ean IS NOT NULL
    GROUP BY p.ean
    HAVING COUNT(DISTINCT cp.chain_id) >= 2
"""

#: Staging image_url pointers (written by the #178 facts crawler).
STAGING_IMAGE_URLS_SQL = """
    SELECT ean, image_url FROM product_info WHERE image_url IS NOT NULL
"""


@dataclass(frozen=True)
class Candidate:
    """One photo candidate: a valid EAN plus the image URL to fetch."""

    ean: str
    image_url: str
    image_source: str  # "staging" | "jsonld" | "og_image"
    page_url: str
    match_method: str  # "page_ean" | "chain_sku"


@dataclass(frozen=True)
class CandidateResult:
    """Collection outcome: candidates plus the counts for the report."""

    candidates: tuple[Candidate, ...]
    pages: int
    with_image_url: int
    matched_eans: frozenset[str]


def iter_cached_pages(cache_dir: Path):
    """Yield ``(url, html)`` for every cached page with status 200.

    Reads ONLY the on-disk facts cache — never fetches anything. Pairs are
    located exactly as scripts/konzum_facts.py wrote them: the meta file
    holds ``{"url", "status", ...}`` and the HTML lives at
    ``cache_paths(cache_dir, url)``. Deterministic order (sorted by url).
    """
    if not cache_dir.is_dir():
        return
    pages: list[tuple[str, str]] = []
    for meta_path in sorted(cache_dir.glob("*.meta.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            continue
        if meta.get("status") != 200:
            continue
        url = meta.get("url")
        if not isinstance(url, str) or not url:
            continue
        html_path, _meta = kf.cache_paths(cache_dir, url)
        if not html_path.is_file():
            continue
        pages.append((url, html_path.read_text(encoding="utf-8", errors="replace")))
    for url, html in sorted(pages):
        yield url, html


def is_valid_image_url(url: str) -> bool:
    """True only for an http(s) URL WITH a hostname (Luna FIX, PR #483).

    The old check was ``value.startswith("http")``, which also accepts
    malformed strings like ``"httpx://nope"`` or a bare ``"http"``; those
    became failed candidates instead of falling through to the next usable
    image source. Parsed with :func:`urlsplit`: the scheme must be exactly
    ``http`` or ``https`` and the URL must carry a hostname.

    The port is probed too (review S2, PR #483): urlsplit parses the port
    LAZILY, so ``http://host:notaport/x.jpg`` passes scheme+hostname but
    raises ``ValueError`` on ``parts.port``. ``httpx.InvalidURL`` is NOT a
    subclass of ``httpx.HTTPError``, so such a URL escapes
    ``LocatorHttp._fetch``'s except clause and ``fetch_photos``'
    ``except (PhotoStoreError, LocatorError)`` and kills the entire run.
    """
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    try:
        parts.port
    except ValueError:
        return False
    return True


def extract_og_image(html: str) -> str | None:
    """First ``og:image`` meta content that is a valid http(s) URL."""
    for m in _OG_IMAGE_RE.finditer(html):
        value = (m.group(1) or m.group(2) or "").strip()
        if is_valid_image_url(value):
            return value
    return None


def load_sku_map_snapshot(cache_dir: Path) -> dict[str, str] | None:
    """The facts crawler's sku->ean snapshot, when present and fresh.

    Same freshness rule as :func:`konzum_facts.load_sku_map` (its snapshot
    half, reused via the same file and age window) but WITHOUT any DB
    connection, so a live run degrades gracefully when the read-only live
    DB is unreachable. Returns None when the snapshot is missing or stale.
    """
    snap_path = cache_dir / "sku_map_konzum.json"
    try:
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        age_days = (
            dt.datetime.now(dt.timezone.utc)
            - dt.datetime.fromisoformat(snap["built_at"])
        ).total_seconds() / 86400
    except (json.JSONDecodeError, OSError, KeyError, UnicodeDecodeError, ValueError):
        return None
    if age_days >= kf.SKU_MAP_MAX_AGE_DAYS:
        return None
    mapping = snap.get("map")
    if not isinstance(mapping, dict):
        return None
    return {str(k): str(v) for k, v in mapping.items()}


def collect_candidates(
    cache_dir: Path,
    sku_map: dict[str, str],
    staging_image_urls: dict[str, str],
) -> CandidateResult:
    """One photo candidate per distinct valid EAN found on cached pages.

    Image URL priority (binding): staging ``product_info.image_url``, then
    the JSON-LD ``image``, then the HTML ``og:image``. A malformed URL in
    any source (per :func:`is_valid_image_url`) falls through to the next
    usable source instead of becoming a failed candidate. EAN resolution
    is the facts crawler's :func:`konzum_facts.match_ean` reused unchanged:
    a check-digit-valid page EAN wins over a conflicting sku; invalid
    checksums are rejected (sku fallback only). Duplicate EAN candidates
    collapse to ONE candidate (the highest image priority wins; ties keep
    the first page in sorted order), so one original is stored per EAN.
    ``with_image_url`` counts pages with at least one USABLE (valid) page
    image URL.
    """
    best: dict[str, Candidate] = {}
    pages = 0
    with_image_url = 0
    matched_eans: set[str] = set()
    for url, html in iter_cached_pages(cache_dir):
        pages += 1
        parsed = kf.parse_page(html, url, None)
        ean, method = kf.match_ean(parsed, sku_map)
        if ean:
            matched_eans.add(ean)
        page_image = parsed.get("image_url")
        if page_image is not None and not is_valid_image_url(str(page_image)):
            page_image = None  # malformed JSON-LD image: try og:image
        if page_image:
            source = "jsonld"
        else:
            og = extract_og_image(html)  # already validated inside
            page_image, source = og, ("og_image" if og else None)
        if page_image:
            with_image_url += 1
        # Luna FIX (PR #483): the staging pointer is resolved BEFORE the
        # page-image skip, so a page with no usable page image but a valid
        # staging image_url still yields a candidate ("staging wins").
        if not ean:
            continue
        staged = staging_image_urls.get(ean)
        if staged and is_valid_image_url(str(staged)):
            image_url, image_source = staged, "staging"
        elif page_image and source is not None:
            image_url, image_source = page_image, source
        else:
            continue
        cand = Candidate(
            ean=ean,
            image_url=image_url,
            image_source=image_source,
            page_url=url,
            match_method=method,
        )
        prev = best.get(ean)
        if (
            prev is None
            or IMAGE_SOURCE_PRIORITY[image_source]
            < IMAGE_SOURCE_PRIORITY[prev.image_source]
        ):
            best[ean] = cand
    return CandidateResult(
        candidates=tuple(best[e] for e in sorted(best)),
        pages=pages,
        with_image_url=with_image_url,
        matched_eans=frozenset(matched_eans),
    )


def fetch_photos(
    store: PhotoStore,
    candidates,
    *,
    force: bool = False,
) -> tuple[list, int, list[tuple[str, str, str, str]]]:
    """Sequentially store ``candidates`` through ONE PhotoStore.

    ``force=False`` by default (binding decision): a photo already on disk
    with the same sha256 is a cache hit and never re-downloaded. Returns
    ``(records, downloaded, failed)``: ``downloaded`` counts records with
    ``cached=False``; ``failed`` lists ``(host, ean, url, reason)`` for
    candidates that yielded no photo. A robots refusal (LocatorBlocked)
    skips the whole host; corrupt images and other fetch failures are
    reported there and NEVER counted as photos.
    """
    records: list = []
    downloaded = 0
    failed: list[tuple[str, str, str, str]] = []
    blocked_hosts: set[str] = set()
    for cand in candidates:
        if not is_valid_image_url(cand.image_url):
            # Malformed URL (e.g. "httpx://nope"): reported, never fetched.
            try:
                bad_host = urlsplit(cand.image_url).netloc or ""
            except ValueError:
                bad_host = ""
            failed.append((bad_host, cand.ean, cand.image_url, "invalid_image_url"))
            continue
        host = urlsplit(cand.image_url).netloc
        if host in blocked_hosts:
            failed.append((host, cand.ean, cand.image_url, "host_blocked_by_robots"))
            continue
        try:
            rec = store.fetch(cand.ean, SOURCE, cand.image_url, force=force)
        except LocatorBlocked as exc:
            blocked_hosts.add(host)
            failed.append((host, cand.ean, cand.image_url, f"robots: {exc}"))
            continue
        except (PhotoStoreError, LocatorError) as exc:
            # Corrupt bytes, 404, network: reported, never counted.
            failed.append((host, cand.ean, cand.image_url, str(exc)))
            continue
        records.append(rec)
        if not rec.cached:
            downloaded += 1
    return records, downloaded, failed


def measure_coverage(
    eligible_eans: set[str] | None, stored_eans: set[str]
) -> tuple[int | None, int | None]:
    """(numerator, denominator) or (None, None) for an empty denominator.

    Binding decision (issue #307): denominator = distinct valid EANs with
    chain_prices rows across >= 2 distinct chains; numerator requires a
    STORED Konzum photo for that EAN. An empty denominator is N/A, never
    a fabricated 0/0.
    """
    if eligible_eans is None or len(eligible_eans) == 0:
        return None, None
    return len(eligible_eans & stored_eans), len(eligible_eans)


def format_coverage(num: int | None, den: int | None) -> str:
    if num is None or den is None or den == 0:
        return "N/A"
    return f"{num}/{den} ({100 * num / den:.2f}%)"


async def load_eligible_eans(live_dsn: str) -> set[str]:
    """Distinct valid EANs with chain_prices rows across >= 2 chains."""
    conn = await asyncpg.connect(live_dsn)
    try:
        rows = await conn.fetch(ELIGIBLE_EANS_SQL)
    finally:
        await conn.close()
    return {r["ean"] for r in rows if kf.ean_check_digit_ok(r["ean"])}


async def load_staging_image_urls(staging_dsn: str) -> dict[str, str]:
    """Staging product_info.image_url pointers (ean -> url)."""
    conn = await asyncpg.connect(staging_dsn)
    try:
        rows = await conn.fetch(STAGING_IMAGE_URLS_SQL)
    finally:
        await conn.close()
    return {r["ean"]: r["image_url"] for r in rows if r["image_url"]}


async def run(
    cache_dir: Path,
    photo_root: Path,
    staging_dsn: str,
    *,
    live_dsn: str | None = None,
    eligible_eans: set[str] | None = None,
    sku_map: dict[str, str] | None = None,
    staging_image_urls: dict[str, str] | None = None,
    http: LocatorHttp | None = None,
    force: bool = False,
    allow_tmp_root: bool = False,
) -> dict[str, object]:
    """Full pipeline; returns the stats dict the report quotes.

    ``eligible_eans`` / ``sku_map`` / ``staging_image_urls`` are the
    injection points (tests); when None they are loaded from the live DB /
    staging DB, degrading gracefully with a warning when unavailable.
    """
    warnings: list[str] = []
    if sku_map is None:
        if live_dsn is None:
            snap = load_sku_map_snapshot(cache_dir)
            if snap is not None:
                sku_map = snap
            else:
                warnings.append(
                    "live DB unavailable and no fresh sku map snapshot: "
                    "only page EANs can match"
                )
                sku_map = {}
        else:
            try:
                sku_map = await kf.load_sku_map(live_dsn, cache_dir)
            except Exception as exc:
                warnings.append(
                    f"sku->ean map unavailable ({exc}); only page EANs can match"
                )
                sku_map = {}
    if eligible_eans is None:
        if live_dsn is None:
            warnings.append(
                "live DB unavailable: coverage denominator unknown; coverage N/A"
            )
        else:
            try:
                eligible_eans = await load_eligible_eans(live_dsn)
            except Exception as exc:
                warnings.append(
                    f"coverage denominator unavailable ({exc}); coverage N/A"
                )
    if staging_image_urls is None:
        try:
            staging_image_urls = await load_staging_image_urls(staging_dsn)
        except Exception as exc:
            warnings.append(
                f"staging image_url pointers unavailable ({exc}); "
                "using cached HTML only"
            )
            staging_image_urls = {}

    coll = collect_candidates(cache_dir, sku_map, staging_image_urls)
    print(
        f"cached pages: {coll.pages}; with image_url: {coll.with_image_url}; "
        f"candidates: {len(coll.candidates)}"
    )

    store = PhotoStore(photo_root, http=http, allow_tmp_root=allow_tmp_root)
    try:
        records, downloaded, failed = fetch_photos(store, coll.candidates, force=force)
    finally:
        store.close()

    # Staging upserts (additive only; never prod). A failure here is a real
    # error: photos stay on disk and a rerun re-upserts idempotently.
    # write_staging_rows raises on ANY upsert failure (all-or-nothing), so
    # reaching the count below means every staging upsert succeeded.
    keyed = await write_staging_rows(staging_dsn, records)

    # Luna FIX (PR #483, issue #307): count only photos CONFIRMED stored.
    # A cache hit fires whenever the file exists, WITHOUT re-validating
    # that the on-disk original still decodes as an image, so a stale or
    # truncated cached original would over-report coverage. Re-check each
    # record's file with a full decode; fail closed — an unreadable file
    # is excluded from the count, warned about, and explained in the
    # shortfall (no re-download here: the fix is coverage-only).
    confirmed: list = []
    stale: list = []
    for rec in records:
        if _is_valid_image(rec.path):
            confirmed.append(rec)
        else:
            stale.append(rec)
    if stale:
        warnings.append(
            "stale cached original(s) not a valid image; excluded from "
            "coverage: " + ", ".join(sorted(rec.ean for rec in stale))
        )
    stored_eans = {rec.ean for rec in confirmed}
    stale_eans = {rec.ean for rec in stale}
    num, den = measure_coverage(eligible_eans, stored_eans)
    coverage = format_coverage(num, den)
    failed_eans = {ean for _host, ean, _url, _reason in failed}
    shortfall: dict[str, str] = {}
    if eligible_eans is not None:
        for ean in sorted(eligible_eans - stored_eans):
            if ean in failed_eans:
                shortfall[ean] = "fetch_failed"
            elif ean in stale_eans:
                shortfall[ean] = "stale_cached_original"
            elif ean in coll.matched_eans:
                shortfall[ean] = "no_image_on_page"
            else:
                shortfall[ean] = "not_in_cache_or_unmatched"

    stats: dict[str, object] = {
        "pages": coll.pages,
        "with_image_url": coll.with_image_url,
        "candidates": len(coll.candidates),
        "downloaded": downloaded,
        "cached": len(records) - downloaded,
        "keyed": keyed,
        "coverage_numerator": num,
        "coverage_denominator": den,
        "coverage": coverage,
        "failed": [list(f) for f in failed],
        "shortfall": shortfall,
        "warnings": warnings,
    }
    for w in warnings:
        print(f"WARNING: {w}")
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return stats


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--cache-dir",
        default=kf.DEFAULT_CACHE_DIR,
        help="facts cache (read-only; pages are never fetched)",
    )
    ap.add_argument(
        "--photo-root",
        default=DEFAULT_PHOTO_ROOT,
        help="photo store root (never the repo, never /tmp)",
    )
    ap.add_argument(
        "--staging-dsn",
        default=kf.STAGING_DSN,
        help="staging DB; all writes go here",
    )
    ap.add_argument(
        "--live-dsn",
        default=None,
        help="READ-ONLY live DB DSN (default: CJENA_RO_DSN env or the rig "
        "credential /etc/cjena/ro-db-password.cred)",
    )
    ap.add_argument(
        "--force",
        action="store_true",
        help="re-download photos even when the store already has them",
    )
    args = ap.parse_args()

    live_dsn = args.live_dsn
    if live_dsn is None:
        try:
            live_dsn = kf.resolve_live_dsn()
        except SystemExit as exc:
            print(f"WARNING: live DB unavailable ({exc}); run will degrade")
    try:
        asyncio.run(
            run(
                cache_dir=Path(args.cache_dir),
                photo_root=Path(args.photo_root),
                staging_dsn=args.staging_dsn,
                live_dsn=live_dsn,
                force=args.force,
            )
        )
    except Exception as exc:  # noqa: BLE001 - report, never traceback-spam
        print(f"ERROR: run failed: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
