"""Public read-only v2 API for Cjena.hr (fork addition — additive, upstream-PR-able).

Nine frontend demands closed by this router (web-scaffold-report.md §f):

1. Public read access — every route here is unauthenticated (no RequireAuth).
   `/v1` keeps its API-key auth untouched; the public surface is `/v2` only.
2. Town-scoped prices — stores resolve through the real `cjena.store_town` →
   `cjena.towns` mapping (issue #15), never upstream's substring `city` match.
3. Price history — daily points + weekly rollup, town-scoped from
   `cjena.price_spans` (via `cjena.spans_to_days`, half-open convention) and
   national from `public.chain_prices` / `cjena.chain_weekly`. Weekly averages
   are weighted averages over per-store-day observations, computed from spans
   (chain_prices has no `n` to weight by).
4. `reference_price` — the bazna/sidrena cijena (`prices.anchor_price` +
   `anchor_price_date`), required for display by NN 132/2026 docs 1583/1584.
5. Chain display names — `service/chain_names.py`.
6. Freshness — newest folded price date per chain from `cjena.fold_runs`
   (the publication gate; `v_chain_freshness` was withdrawn by
   schema-reconcile-report §0b — fold_runs is the source of truth) plus the
   latest ingest attempt from `cjena.ingest_runs`.
7. Full product list — keyset-paginated `/v2/products/list/` for the sitemap.
8. `unit` + `base_quantity` — on product and per-chain responses, parsed from
   the crawler unit strings ("ml (1 L)" → base "L", quantity 1.5), so the UI
   can render €/kg and €/l.
9. Basket — `/v2/basket/`: stores × items with totals; an incomplete store
   gets `total: null` + `missing_count` and can NEVER appear in `ranking`.
10. Basket plan — `POST /v2/basket/plan/` (owner ask, issue
    bureksirovic-web/cjena-hr#89; threshold + three-store option, issue
    #147): where to buy the whole basket, via the vendored optimiser
    `service/basket_opt.py`. A two-store visit is recommended only when it
    saves >= max(€2.00, 5 % of the best single-store total); a three-store
    visit only when it beats the best two-store visit by the same threshold.

Security properties (plan-v2 §11, P14 threat sketch):
- Read-only by construction: queries run on `service.db.ro.ReadOnlyDatabase`,
  which exposes fetch/fetchrow/fetchval only and sets
  `default_transaction_read_only=on` per connection.
- The DSN must be the SELECT-only role (`cjena_ro`, scram-sha-256); it is a
  separate setting (`V2_DB_DSN`) from the writer DSN.
- Every query is parameterised (`$n`); no string interpolation of user input.
- Every endpoint is bounded: query limits, basket ≤ 50 items, history range
  ≤ 1095 days, keyset pagination, plus a server-side `statement_timeout`
  (default 2 s) and a per-IP sliding-window rate limit (default 120 req/min).
"""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import hmac
import logging
import math
import re
import time
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from ipaddress import IPv4Address, IPv6Address, ip_address
import unicodedata
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Annotated, Any, Literal

from asyncpg import (
    InsufficientPrivilegeError,
    QueryCanceledError,
    UndefinedTableError,
)
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, BeforeValidator, Field

from common.barcodes import global_ean_key, normalize_barcode
from common.pivac_pack import pivac_egg_tray_count
from crawler.store.photo_store import (
    find_stored_photo,
    find_stored_thumb,
    is_valid_ean,
    license_for,
)
from service import osm_municipality
from service.basket_lines import BasketLinesRequest, basket_lines_response
from service.basket_opt import StorePrices, optimize_basket
from service.category_search import CategoryIntent, category_intent
from service.chain_names import chain_display_name
from service.compare_trip import (
    DEFAULT_KM_COST,
    DEFAULT_RADIUS_KM,
    MAX_KM_COST,
    MAX_RADIUS_KM as MAX_TRIP_RADIUS_KM,
    haversine_km,
    items_missing,
    net_saving,
    quant_km,
    road_km,
    town_centroid,
    travel_cost,
    travel_km,
)
from service.config import settings
from service.db.psql import MATCH_EXPR_SQL
from service.listing_queries import (
    ListingRules,
    fold_name,
    is_milk_query,
    listing_rules,
)
from service.product_info import canonical_ean, fetch_product_info
from service.search_relevance import (
    MILK_SWEETS,
    PARACETAMOL_PATTERN,
    PEANUT_BUTTER,
    PEANUT_SWEETS,
    _WORD_STEMS,
    is_medicine_query,
    is_plain_butter_query,
    needs_medicine_fuzzy_filter,
    staple_head_intent,
    staple_name_patterns,
    word_patterns,
)
from service.search_groups import group_search_cards
from service import lemma_lookup as _lemma_lookup
from service.spelling_suggestions import suggestions as _spelling_suggestions

# cjena-crawler #45: the unit-price semantics ("EUR per base unit of the family"),
# the unit-token -> family table and the per-family plausible pack-size range
# live in service.pack_size; the router reuses them instead of duplicating
# the tables (private names are deliberate: pack_size exposes no public
# accessor for them).
from service.pack_size import (
    CanonicalPack,
    QuantityFamily,
    _PLAUSIBLE_QUANTITY_RANGE,
    _UNIT_ALIASES as _PACK_SIZE_UNITS,
    canonicalise_pack,
    is_notebook,
    is_piece_goods,
)
from service.price_flags import (
    HISTORY_WINDOW_DAYS,
    FlagResult,
    HistoryRow,
    PriceRow,
    classify_akcija,
)
from service.ratelimit import SlidingWindowRateLimiter

logger = logging.getLogger(__name__)


def _v2db():
    """Resolve the v2 pool lazily, on FIRST USE — never freeze it at import.

    A collection-time import (or a Settings pool cache built from default
    env — e.g. service/db/import.py calling settings.get_db() at import) can
    no longer pin the pool object the endpoints query through: every call
    goes through settings.get_v2_db(), which caches inside Settings, so the
    per-request cost is one attribute hit.
    """
    return settings.get_v2_db()


# Cap for the per-worker topology lookup cache (Luna FIX, PR #236): keys are
# one chains entry plus one per distinct town id, and the public /v2 surface
# lets unauthenticated callers enumerate arbitrary town ids, so the dict must
# not grow without limit. 1024 entries is a few hundred KB per worker and
# comfortably exceeds the number of towns with stores; operators can override
# via V2_LOOKUP_CACHE_MAX_ENTRIES.
DEFAULT_LOOKUP_CACHE_MAX_ENTRIES = 1_024


class _LookupCache:
    """Small, per-worker TTL cache for immutable-ish topology lookups.

    Imported store/town mappings can change, so this deliberately uses a
    short TTL rather than pretending a worker's memory is authoritative.

    Bounded (Luna FIX, PR #236): an unauthenticated caller can request
    arbitrary distinct town ids, and an expired entry is only removed when
    its own key is looked up again, so an unbounded dict would grow without
    limit in every worker. Entries live in an OrderedDict — the same eviction
    shape as the rate limiter's key map (service/ratelimit.py, PR #83
    review): a hit marks the key most-recently-used, and an insert past the
    cap sweeps expired entries first, then evicts the least recently used
    one. A full cache never rejects a fresh lookup; it drops the coldest
    entry.
    """

    def __init__(
        self, ttl_seconds: float, max_entries: int = DEFAULT_LOOKUP_CACHE_MAX_ENTRIES
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._values: OrderedDict[str, tuple[float, Any, Any]] = OrderedDict()

    def get(self, key: str, source: Any) -> Any | None:
        value = self._values.get(key)
        if value is None or time.monotonic() >= value[0] or value[1] is not source:
            self._values.pop(key, None)
            return None
        self._values.move_to_end(key)  # mark most-recently-used
        return value[2]

    def put(self, key: str, source: Any, value: Any) -> Any:
        self._values[key] = (time.monotonic() + self.ttl_seconds, source, value)
        self._values.move_to_end(key)
        if len(self._values) > self.max_entries:
            self._evict_to_cap()
        return value

    def _evict_to_cap(self) -> None:
        """Shrink back to the cap: expired entries first, then least-recently-used."""
        now = time.monotonic()
        expired = [key for key, value in self._values.items() if now >= value[0]]
        for key in expired:
            del self._values[key]
        while len(self._values) > self.max_entries:
            self._values.popitem(last=False)

    def clear(self) -> None:
        self._values.clear()


_lookup_cache = _LookupCache(
    settings.v2_lookup_cache_ttl_seconds,
    settings.v2_lookup_cache_max_entries,
)


# --------------------------------------------------------------------------
# Rate limiting (control: plan-v2 §11 "rate limits"; abuse path: enumeration)
# --------------------------------------------------------------------------

_limiter = SlidingWindowRateLimiter(settings.v2_rate_limit_per_min)
# Dedicated per-IP bucket for SIGNED SSR loopback calls (RC5-T1, issue #290).
# The Next.js SSR proxy multiplexes many shoppers through one loopback peer,
# so a verified signed-SSR call must NOT share the public per-IP budget with
# the shopper's direct calls. Built at import from settings (like ``_limiter``);
# tests monkeypatch it. ``enforce_rate_limit`` only routes here when the client
# key came from a verified signed-SSR proof, so unsigned loopback and public
# callers keep ``_limiter`` exactly as before.
_ssr_limiter = SlidingWindowRateLimiter(settings.v2_ssr_rate_limit_per_min)

_log = logging.getLogger(__name__)
_ssr_secret_warning_emitted = False


def _warn_ssr_secret_unset() -> None:
    """Emit at most ONE startup warning when the SSR client-IP secret is unset.

    Without ``CJENA_SSR_CLIENT_IP_SECRET`` the signed-SSR proof can never
    validate, so the dedicated SSR bucket stays inert and every loopback SSR
    call falls back to the shared public per-IP budget — byte-for-byte the
    pre-#290 behaviour. This only tells the operator that the dedicated bucket
    is unused; it changes no request behaviour. The module-level guard makes it
    fire exactly once per process (not per request, not per Settings build).
    """
    global _ssr_secret_warning_emitted
    if _ssr_secret_warning_emitted:
        return
    _ssr_secret_warning_emitted = True
    if not settings.ssr_client_ip_secret.strip():
        _log.warning(
            "CJENA_SSR_CLIENT_IP_SECRET is not set: signed SSR client-IP proofs "
            "are disabled, so loopback SSR calls share the public per-IP budget "
            "(V2_RATE_LIMIT_PER_MIN) instead of the dedicated SSR bucket "
            "(V2_SSR_RATE_LIMIT_PER_MIN). Set the secret to enable it."
        )


_warn_ssr_secret_unset()


def _ip_address(value: str) -> IPv4Address | IPv6Address | None:
    if "%" in value:  # A zone identifier is not part of a client IP.
        return None
    try:
        address = ip_address(value.strip())
    except ValueError:
        return None
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _header_ip(
    request: Request, name: str, *, last_hop: bool = False
) -> IPv4Address | IPv6Address | None:
    values = request.headers.getlist(name)
    if len(values) != 1:
        return None
    value = values[0].rsplit(",", 1)[-1] if last_hop else values[0]
    return _ip_address(value)


def _rate_limit_key(address: IPv4Address | IPv6Address) -> str:
    """The rate-limit key for a parsed client address.

    IPv6 is keyed by its /64 PREFIX (first four groups), not the exact
    /128 (PR #83 review, Hydrogen BLOCK): a single IPv6 client presents
    many /128 addresses from one prefix (SLAAC / privacy addresses), so
    exact-/128 keying lets one client spread its budget over unlimited
    buckets. IPv4 stays exact.
    """
    if isinstance(address, IPv6Address):
        # First four groups = the upper 64 bits; mask the host part off.
        return str(IPv6Address(int(address) >> 64 << 64))
    return str(address)


def _signed_ssr_ip(request: Request) -> IPv4Address | IPv6Address | None:
    secret = settings.ssr_client_ip_secret
    values = request.headers.getlist("x-cjena-ssr-client")
    if not secret.strip() or len(values) != 1:
        return None
    ip, _, signature = values[0].partition(" ")
    address = _ip_address(ip)
    if not address or len(signature) != 64:
        return None
    expected = hmac.digest(secret.encode(), ip.encode(), "sha256").hex()
    return (
        address if hmac.compare_digest(signature.encode(), expected.encode()) else None
    )


def _client_key(
    request: Request, *, trust_signed_ssr: bool = False
) -> tuple[str, bool]:
    """Resolve the rate-limit key for a request.

    Returns ``(key, is_signed_ssr)``. ``is_signed_ssr`` is True only when the
    key came from a VERIFIED signed-SSR client-IP proof (issue #290) — the
    signal ``enforce_rate_limit`` uses to route the call to the dedicated SSR
    bucket instead of the shared public per-IP budget. Every other key source
    (cf-connecting-ip, x-cjena-client-ip, x-forwarded-for, peer) returns
    ``False`` and keeps the public bucket.
    """
    host = request.client.host if request.client else "unknown"
    peer = _ip_address(host)
    loopback_peer = peer is not None and peer.is_loopback
    local_proxy = loopback_peer and settings.trust_client_ip_header
    if local_proxy or (loopback_peer and trust_signed_ssr):
        if address := _signed_ssr_ip(request):
            return _rate_limit_key(address), True
    if settings.trust_cf_ip:
        if address := _header_ip(request, "cf-connecting-ip"):
            return _rate_limit_key(address), False
    # X-Cjena-Client-IP is trusted from a loopback peer ONLY when the
    # operator opts in with TRUST_CLIENT_IP_HEADER=1 (PR #83 review,
    # Hydrogen BLOCK — default off): the header is browser-spoofable, so
    # trusting it unconditionally lets any local request pick its own rate
    # -limit key. Enable it only when the local web proxy sets the header
    # from its trusted edge input and discards any browser-supplied value.
    if local_proxy:
        if address := _header_ip(request, "x-cjena-client-ip"):
            return _rate_limit_key(address), False
    if settings.trust_x_forwarded_for:
        if address := _header_ip(request, "x-forwarded-for", last_hop=True):
            return _rate_limit_key(address), False
    return (_rate_limit_key(peer) if peer is not None else host), False


def _enforce_key(limiter: SlidingWindowRateLimiter, key: str) -> None:
    allowed, retry_after = limiter.allow(key)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded — try again later.",
            headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
        )


def check_rate_limit(
    request: Request,
    limiter: SlidingWindowRateLimiter,
    *,
    trust_signed_ssr: bool = False,
) -> None:
    key, _ = _client_key(request, trust_signed_ssr=trust_signed_ssr)
    _enforce_key(limiter, key)


async def enforce_rate_limit(request: Request) -> None:
    # RC5-T1 (issue #290): a VERIFIED signed-SSR proof gets the dedicated SSR
    # bucket; everything else (unsigned loopback, public, direct shoppers) keeps
    # the shared public per-IP budget. The two budgets are independent, so a
    # shopper's SSR traffic can never exhaust their direct-call budget or vice
    # versa. When the SSR secret is unset, is_signed_ssr is always False and
    # this collapses to the pre-#290 single-bucket behaviour.
    key, signed_ssr = _client_key(request, trust_signed_ssr=True)
    _enforce_key(_ssr_limiter if signed_ssr else _limiter, key)


router = APIRouter(
    tags=["Public v2"],
    dependencies=[Depends(enforce_rate_limit)],
)

# --------------------------------------------------------------------------
# Bounds (every unbounded-result-set endpoint is capped here)
# --------------------------------------------------------------------------

MAX_BASKET_ITEMS = 50
MAX_PLAN_RAW_ITEMS = 1000  # raw POST body cap for /v2/basket/plan/ (#89)
# Per-LINE quantity cap for /v2/basket/plan/ (issue #40 / audit F09-S2): the
# optimiser only sees MERGED values, so without a per-line bound a garbage qty
# (0, negative, absurdly large) either hides inside a valid-looking sum or
# passes unbounded. 999 units of one EAN in a single basket line is absurd for
# a household shop; anything above is a 400, never silently clamped (the seam
# contract: a malformed qty anywhere is a 400, never dropped).
MAX_BASKET_LINE_QTY = 999
# Store-count bound for /v2/basket/plan/ (cjena-hr#180): the optimizer's pair
# scan is O(S^2*I); 80 is the documented public-endpoint bound (same value as
# basket_opt.TRIPLE_SCAN_MAX_STORES). Beyond it the plan is computed on the
# MAX_PLAN_STORES stores NEAREST the town centre (deterministic tie-break by
# store_id) — the demo path must keep working (Zagreb has ~701 mapped
# stores), so an over-cap town is bounded, not rejected. 400 only when the
# town has no coordinates to rank by.
MAX_PLAN_STORES = 80
# Radius widening for POST /v2/basket/plan/ (cjena-hr#130, GOAL F2 "never an
# empty page"): a town with NO stores of its own widens to a geospatial
# radius search around its centre — PLAN_WIDEN_RADIUS_KM first, then
# PLAN_WIDEN_RADIUS_MAX_KM (with `radius_widened: true` in the response)
# when the first ring is empty. Only towns with coordinates can widen.
PLAN_WIDEN_RADIUS_KM = 15.0
PLAN_WIDEN_RADIUS_MAX_KM = 30.0
# Issue bureksirovic-web/cjena-hr#131 (part 1): the plain note for a
# one-item basket that a store carries. Client-facing text stays Croatian
# (P18); the English notes elsewhere are tracked in #261.
ONE_ITEM_NO_SPLIT_NOTE = "Jedan artikl — nema što dijeliti."
MAX_HISTORY_DAYS = 1095  # ~3 years; beyond that the UI uses weekly-only views
MAX_LIST_LIMIT = 1000
# Row cap for the public store-list endpoints (/v2/stores/ and
# /v2/towns/{slug}/stores/) — issue #188 (S2): unbounded list rows are a
# memory/latency risk on a public endpoint. 2000 is generously above the
# largest town in the live DB (Zagreb: 713 mapped stores, measured
# 2026-12-07 via cjena.store_town), so no current town truncates even at
# the maximum limit, while one request can never dump more than 2000 rows.
# The default page size stays 200 (existing responses unchanged); clients
# page beyond a page with `offset` and see `has_more`/`total` (issue #188).
MAX_STORES_PER_TOWN = 2000
MAX_TOWN_SUGGESTIONS = 20

# cjena-crawler#272 (RC1-T1, epic #264): the nearby-offer candidate scope is
# a distance-ordered scan, not "everything within 20 km". Candidates are
# fetched nearest-first in batches of NEARBY_STORE_BATCH_SIZE and price
# resolution stops as soon as every still-missing EAN has an offer (or the
# 20 km ring / NEARBY_STORE_CEILING is exhausted). The ceiling bounds one
# request's candidate set so a dense town cannot make a product lookup scan
# hundreds of branches; it is deliberately above the point where the nearest
# stocked branch is normally found (recall-preserving, per Astra B1).
NEARBY_OFFER_RADIUS_M = 20_000.0
NEARBY_STORE_BATCH_SIZE = 25
NEARBY_STORE_CEILING = 200

# The effective-price rule, byte-identical to upstream compute_chain_prices():
# the lesser of (regular falling back to special, special falling back to
# regular); unavailable items are not payable and are excluded by default.
_EFF = (
    "LEAST(COALESCE({a}.regular_price, {a}.special_price), "
    "COALESCE({a}.special_price, {a}.regular_price))"
)


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def _f(x: Any) -> float | None:
    """Decimal/numeric → float for JSON (None passes through)."""
    return None if x is None else float(x)


def _s(x: Any) -> str | None:
    return None if x is None else str(x)


def _parse_chain_param(chains: str | None) -> list[str] | None:
    if not chains:
        return None
    out = [c.strip().lower() for c in chains.split(",") if c.strip()]
    return out or None


def _parse_eans(eans: str) -> list[str]:
    """Parse, strip, dedupe (order-preserving) and normalise a comma list."""
    seen: dict[str, None] = {}
    for raw in eans.split(","):
        s = raw.strip()
        if not s:
            continue
        seen[normalize_barcode(s) or s] = None
    return list(seen)


async def _chain_id_to_code() -> dict[int, str]:
    db = _v2db()
    # Production keeps one pool for a worker; retaining and comparing the
    # actual source object prevents a controlled pool rebind from receiving
    # topology data from the previous database (even if Python reuses its id).
    cache_key = "chain-id-to-code"
    cached = _lookup_cache.get(cache_key, db)
    if cached is not None:
        return dict(cached)
    rows = await db.fetch("SELECT id, code FROM public.chains")
    return dict(_lookup_cache.put(cache_key, db, {r["id"]: r["code"] for r in rows}))


async def _resolve_town(slug: str) -> dict[str, Any] | None:
    row = await _v2db().fetchrow(
        """
        SELECT id, slug, name, municipality, county, lat, lon
        FROM cjena.towns WHERE slug = $1
        """,
        slug,
    )
    return dict(row) if row else None


def _town_settlements_sql(picked: str) -> str:
    """Settlement membership shared by store lists and price scopes."""
    return f"""
        WITH picked AS ({picked}),
        seat AS (
            SELECT *, regexp_replace(municipality, '^(Grad |Općina |Town of |Municipality of )', '', 'i')
                      AS municipality_name
            FROM picked
        )
        SELECT id, slug FROM seat
        UNION ALL
        SELECT member.id, member.slug
        FROM seat
        JOIN cjena.towns member ON member.county = seat.county
        WHERE seat.municipality_name = seat.name AND seat.county <> ''
          AND member.slug <> seat.slug
          AND regexp_replace(member.municipality, '^(Grad |Općina |Town of |Municipality of )', '', 'i')
              = seat.municipality_name
    """


_TOWN_SETTLEMENTS_BY_SLUG = _town_settlements_sql(
    "SELECT * FROM cjena.towns WHERE slug = $1"
)


async def _town_store_rows(town_id: int) -> list[dict[str, Any]]:
    db = _v2db()
    cache_key = f"town-store-rows:{town_id}"
    cached = _lookup_cache.get(cache_key, db)
    if cached is not None:
        return list(cached)
    settlements = _town_settlements_sql("SELECT * FROM cjena.towns WHERE id = $1")
    rows = await db.fetch(
        f"""
        WITH scope AS ({settlements})
        SELECT DISTINCT ON (mapping.store_id)
               mapping.store_id, (mapping.town_id <> $1) AS nearby,
               member.name AS town_name,
               -- cjena-crawler#274: store_code is the final tie-break of the
               -- chain-representative selection (nearest, then cheaper, then
               -- store_code). Additive key; consumers read it defensively.
               s.code AS store_code,
               CASE WHEN mapping.town_id <> $1 THEN earth_distance(
                   COALESCE(s.earth_point, ll_to_earth(member.lat, member.lon)),
                   ll_to_earth(picked.lat, picked.lon)
               ) END AS distance_m
        FROM cjena.v_store_town mapping
        JOIN scope ON scope.id = mapping.town_id
        JOIN cjena.towns member ON member.id = mapping.town_id
        JOIN cjena.towns picked ON picked.id = $1
        JOIN public.stores s ON s.id = mapping.store_id
        ORDER BY mapping.store_id, nearby, distance_m, member.slug
        """,
        town_id,
    )
    return list(_lookup_cache.put(cache_key, db, [dict(r) for r in rows]))


async def _town_store_ids(town_id: int) -> list[int]:
    return [row["store_id"] for row in await _town_store_rows(town_id)]


async def _resolve_town_with_mapping(slug: str) -> dict[str, Any] | None:
    """Detect town scope mappings independently of import and chain filters."""
    row = await _v2db().fetchrow(
        f"""
        SELECT id, slug, name, municipality, county, lat, lon,
               EXISTS (
                   SELECT 1
                   FROM cjena."store_town" st
                   WHERE st.town_slug IN (SELECT slug FROM ({_TOWN_SETTLEMENTS_BY_SLUG}) scope)
               ) AS town_has_mapping
        FROM cjena.towns WHERE slug = $1
        """,
        slug,
    )
    return dict(row) if row else None


async def _radius_widen_stores(
    t: dict[str, Any], chain_codes: list[str] | None = None
) -> tuple[list[dict[str, Any]], float | None, bool]:
    """cjena-hr#607 (GOAL F2): geospatial fallback for storeless towns.

    Mirrors the POST /v2/basket/plan/ widening loop (#130/#147) exactly:
    PLAN_WIDEN_RADIUS_KM (15 km) first, then PLAN_WIDEN_RADIUS_MAX_KM
    (30 km) with `radius_widened` set. Same earth_box/earth_distance form
    as the #181 stores fallback, so the GiST index on stores.earth_point
    is used (the bare `<->` predicate does not use it). Towns without
    coordinates cannot widen; the row set is bounded by
    MAX_STORES_PER_TOWN.

    Returns (rows, radius_km, radius_widened). `rows` is empty when the
    town has no coordinates or neither ring finds a store — the caller
    then keeps its documented empty/fallback behaviour.
    """
    if t.get("lat") is None or t.get("lon") is None:
        return [], None, False
    town_lat = _f(t["lat"])
    town_lon = _f(t["lon"])
    for radius_km, widened in (
        (PLAN_WIDEN_RADIUS_KM, False),
        (PLAN_WIDEN_RADIUS_MAX_KM, True),
    ):
        rows = await _v2db().fetch(
            """
            SELECT s.id AS store_id, c.code AS chain_code, s.code AS store_code,
                   s.address AS address, s.type AS store_type,
                   s.city AS town_name,
                   earth_distance(s.earth_point, ll_to_earth($2, $3)) AS distance_m
            FROM public.stores s
            JOIN public.chains c ON c.id = s.chain_id
            WHERE s.earth_point IS NOT NULL
              AND s.earth_point && earth_box(ll_to_earth($2, $3), $1)
              AND earth_distance(s.earth_point, ll_to_earth($2, $3)) <= $1
              AND ($4::text[] IS NULL OR c.code = ANY($4::text[]))
            ORDER BY earth_distance(s.earth_point, ll_to_earth($2, $3)),
                     c.code, s.code
            LIMIT $5
            """,
            radius_km * 1000.0,
            town_lat,
            town_lon,
            chain_codes,
            MAX_STORES_PER_TOWN,
        )
        rows = [dict(r) for r in rows]
        if rows:
            return rows, radius_km, widened
    return [], None, False


async def _product_chain_products(product_id: int) -> list[dict[str, Any]]:
    rows = await _v2db().fetch(
        """
        SELECT id, chain_id, product_id, code, name, brand, category, unit, quantity
        FROM public.chain_products
        WHERE product_id = $1
        """,
        product_id,
    )
    return [dict(r) for r in rows]


async def _chain_products_ids(
    product_ids: list[int], chain_ids: list[int] | None
) -> list[int]:
    if not product_ids:
        return []
    rows = await _v2db().fetch(
        """
        SELECT id FROM public.chain_products
        WHERE product_id = ANY($1) AND ($2::int[] IS NULL OR chain_id = ANY($2::int[]))
        """,
        product_ids,
        chain_ids,
    )
    return [r["id"] for r in rows]


# Unit normalisation (demand 8): crawler unit strings look like "ml (1 L)",
# "g (1kg)", "bez (1 kom.)", or bare tokens "kom", "KG", "ko", "l". The
# quantity column is already expressed in the BASE unit named in parentheses
# (verified: lidl unit_price = price / quantity for "g (1kg)" rows).
# cjena-hr #170: chains spell the same unit many ways (kg/KG/KILOGRAM,
# ko/KOM/KOMAD, l/L/lt, "1 kg"); the alias table folds every variant onto
# one base unit so unit prices are comparable across chains.
_UNIT_PAREN_RE = re.compile(r"\(\s*1\s*([A-Za-zÅµ.\s]+?)\s*\)\s*$")
# "1 kg" / "1 L": the chains prefix the unit with a literal 1 (measured:
# 5,188 + 571 rows). The prefix carries no conversion — the row IS one base
# unit — so it is stripped and the unit word normalised on its own.
_UNIT_ONE_PREFIX_RE = re.compile(r"^1\s+([A-Za-z]+)$")
_UNIT_ALIASES = {
    # mass
    "kg": "kg",
    "kilogram": "kg",
    "kilograms": "kg",
    "g": "g",
    "gr": "g",
    # volume — ml folds into the litre family; a conversion factor is only
    # known via the paren form ("ml (1 L)"), which the ETL already resolves
    # into base units (bare "ML" rows carry no quantity in 6,969/6,993
    # measured cases, so no wrong €/L can arise from the fold).
    "l": "L",
    "lt": "L",
    "litar": "L",
    "litra": "L",
    "litara": "L",
    "ml": "L",
    # count
    "kom": "kom",
    "kom.": "kom",
    "ko": "kom",
    "komad": "kom",
    "komada": "kom",
    "jed": "kom",
    "prs": "kom",
    "bez": "kom",
    "pcs": "kom",
    "par": "kom",
    # length
    "m": "m",
}

# cjena-hr #222: quantity sanity gate for COUNTABLE goods (the issue's
# scope: "eggs/dairy with quantity < 1 kom"). A kom quantity below 1 is a
# mis-parsed pack notation ("JAJA M 10/1" stored as 0,01 kom) — recover the
# pack size from the name when plausible, else quarantine to None. Published
# zeros carry no quantity information either (measured: 76,392 rows) and are
# quarantined for every unit. Weight/volume rows keep their published value:
# 0.005–0.045 kg spice sales are real (measured), so a blanket numeric floor
# would quarantine them wrongly.
# Leading number of a quantity string; chains append the unit to the number
# ("1.00 ko", "10 kom", "0,75 L") — the number is the quantity.
_QTY_NUM_RE = re.compile(r"^\s*([0-9]+(?:[.,][0-9]+)?)")
# cjena-hr #222: pack notation in product names. "JAJA M 10/1" is a 10-piece
# pack, yet the crawler stored NETO_KOLIČINA as 0,01 (the per-piece fraction),
# so the API published base_quantity 0,01 kom. When the unit is countable and
# the stored quantity is missing or below 1, the pack size written in the
# name ("10/1", "10 komada") is the plausible quantity — recover it, but only
# inside a plausible pack-size range (2..99) so "230/1"-style noise is not
# published as a quantity.
_PACK_SLASH_RE = re.compile(r"(?<![\d.,])(\d{1,3})\s*/\s*1(?!\d)")
_PACK_KOM_RE = re.compile(
    r"(?<![\d.,])(\d{1,3})\s*(?:KOM\.?|KOMAD[A-Za-z]*|BEZ\b|PCS\b)", re.IGNORECASE
)
_MIN_PACK_SIZE = 2
_MAX_PACK_SIZE = 99


def _pack_size_from_name(name: str | None) -> float | None:
    """Plausible pack size written in a product name, else None (#222)."""
    if not name:
        return None
    for rx in (_PACK_SLASH_RE, _PACK_KOM_RE):
        m = rx.search(name)
        if m is not None:
            n = int(m.group(1))
            if _MIN_PACK_SIZE <= n <= _MAX_PACK_SIZE:
                return float(n)
    return None


def parse_base_unit(
    raw: str | None, name: str | None = None
) -> tuple[str | None, float | None, str | None]:
    """Return (base_unit, base_quantity, raw_unit) for a crawler unit string.

    The optional ``name`` (cjena-hr #222 wiring) is only consulted when the
    unit column cannot be normalised on its own: the product name may still
    carry the unit in a parenthesised base form ("... (1 kg)") or as a "1 X"
    prefix. With ``name`` absent the behaviour is exactly the previous one.
    """
    if not raw:
        base = _UNIT_ALIASES.get(_unit_token_from_name(name)) if name else None
        return (base, None, None) if base else (None, None, None)
    s = raw.strip()
    m = _UNIT_PAREN_RE.search(s)
    token = (m.group(1) if m else s).strip().rstrip(".").lower()
    base = _UNIT_ALIASES.get(token)
    if base is None and m is None:
        m2 = _UNIT_ONE_PREFIX_RE.match(token)
        if m2:
            base = _UNIT_ALIASES.get(m2.group(1))
    if base is None and name:
        base = _UNIT_ALIASES.get(_unit_token_from_name(name))
    if base is None:
        # Not a unit we can normalise (chains also dump category text here,
        # e.g. tommy "PAKIRANA HRANA I PIĆE") — expose nothing rather than lie.
        return None, None, s
    return base, None, s


def _unit_token_from_name(name: str | None) -> str | None:
    """Unit token written in a product name ("... (1 kg)" or "1 kg"), else None."""
    if not name:
        return None
    m = _UNIT_PAREN_RE.search(name)
    if m is not None:
        return m.group(1).strip().rstrip(".").lower()
    m = _UNIT_ONE_PREFIX_RE.search(name)
    if m is not None:
        return m.group(1).strip().rstrip(".").lower()
    return None


def parse_base_quantity(
    raw: str | None, unit: str | None = None, name: str | None = None
) -> float | None:
    """Crawler quantities use a comma decimal separator ("1,5" → 1.5).

    A trailing unit token is ignored ("1.00 ko" → 1.0, "10 kom" → 10.0).

    Sanity gate (cjena-hr #222, scoped to countable goods as the issue asks):
    a kom quantity below 1 is a mis-parsed pack notation — the pack size from
    the name ("JAJA M 10/1" → 10, "JAJA M 10 komada" → 10) is recovered when
    plausible, else the row is quarantined to None. Published zeros (measured:
    76,392 rows) are quarantined for every unit. Weight/volume rows keep their
    published value: 0.005–0.045 kg spice sales are real, so no blanket floor.

    The optional ``unit``/``name`` kwargs are additive: without them the kom
    gate still quarantines sub-1/zero quantities (the previous behaviour
    published them), and unit recovery is impossible.
    """
    m = _QTY_NUM_RE.match(raw.strip()) if raw else None
    q: float | None = None
    if m is not None:
        try:
            q = float(m.group(1).replace(",", "."))
        except ValueError:
            q = None
    if q is None or q == 0.0:
        # Missing or published zero: for countable rows the name may still
        # carry a plausible pack size; for everything else quarantine.
        return _pack_size_from_name(name) if unit == "kom" else None
    if unit == "kom" and q < 1.0:
        # Per-piece fraction of a pack ("0,01" for a 10-pack) — recover the
        # pack size, else quarantine rather than publish the fraction.
        return _pack_size_from_name(name)
    return q


# ---------------------------------------------------------------------------
# cjena-crawler #45: the sales unit vs. the unit unit_price is per.
#
# The crawler's unit column is the SALES unit ("kom" — how the product is
# sold), but the DB prices.unit_price column is EUR per base unit of the
# product's true quantity family (per kg / per l / per piece — see the
# OfferEvaluation docstring in service/pack_size.py). Measured case: stridon
# sells "MLIJEKO ZBREGOV 2.8% 1/5 VINDIJA" with unit "kom", quantity "1 L",
# unit_price 2.25 — per LITRE (0.45 EUR per 0.2 L carton / 0.2 = 2.25) — so
# the ProductCard rendered "2.25 EUR/kom" next to a per-litre price, while
# another chain showed the same product as EUR/L.
#
# Measured facts this rule rests on (read-only on cjena, 2026-12-07):
#   * crawler/store/base.py:811 — when a chain publishes no unit price, the
#     crawler sets unit_price = price. So unit_price == price means the row
#     is priced PER PIECE (or the pack is exactly one base unit): there is
#     no separate per-base price to label.
#   * Croatian retail unit prices ("cijena za jedinicu mjere") are per the
#     family's base unit (per kg / per l), never per a sub-multiple; the
#     service.pack_size table encodes exactly this.
#   * The quantity column's numeric value is unreliable (the milk row says
#     "1 L" while the carton is 0.2 L), but its unit TOKEN reliably names
#     the family ("L" -> volume, "KG" -> mass).
#
# The relabel in _aggregate_chains therefore fires ONLY when the row data
# itself proves unit_price is per the base unit of the quantity's family:
#   * the chain carries at least one row with a unit_price (rows without one
#     keep the previous behaviour — there is nothing to label);
#   * the head quantity ends in a unit token that maps to a known family in
#     service.pack_size, and that family differs from the published unit's
#     family;
#   * EVERY row carrying a unit_price is consistent with it being per that
#     base unit: the unit_price differs from every price on the row
#     (regular / special / effective — so it is not the per-piece price),
#     and the implied pack size (effective price / unit_price, i.e. in the
#     family's base unit) falls inside service.pack_size's plausible range
#     for that family. No conversion factor is ever invented: unit_price is
#     re-labelled, never re-computed.
#   * One inconsistent row fails the relabel CLOSED: chains mix per-litre
#     and per-piece rows (measured: stridon has both patterns), so a
#     blanket rule would mislabel those.
# ---------------------------------------------------------------------------

# A quantity string of the form "<number> <unit token>" ("1 L", "0,400 KG").
_QTY_TOKEN_RE = re.compile(r"^\s*([0-9]+(?:[.,][0-9]+)?)\s*([A-Za-zµ.]+?)\s*$")

# Family -> the base-unit label this module publishes for it.
_FAMILY_BASE_UNIT = {
    QuantityFamily.MASS: "kg",
    QuantityFamily.VOLUME: "L",
    QuantityFamily.PIECE: "kom",
}

# Published (normalised) unit label -> family, for the "does the relabel
# change the family" check. Labels outside this map (raw chain text like
# "PAKIRANA HRANA I PIĆE", length "m") have no known family, which counts
# as "differs" — the row check still has to prove the relabel.
_PUBLISHED_FAMILY = {
    "kg": QuantityFamily.MASS,
    "g": QuantityFamily.MASS,
    "L": QuantityFamily.VOLUME,
    "kom": QuantityFamily.PIECE,
}

# Plausible pack-size range per family, in the family's BASE unit (float
# view of service.pack_size._PLAUSIBLE_QUANTITY_RANGE).
_FAMILY_PLAUSIBLE_RANGE = {
    family: (float(low), float(high))
    for family, (low, high) in _PLAUSIBLE_QUANTITY_RANGE.items()
}


def _quantity_unit_family(quantity: str | None) -> QuantityFamily | None:
    """Family named by a "<number> <unit token>" quantity string, else None.

    "1 L" -> VOLUME; "0,400 KG" -> MASS; "95 G" -> MASS (the token names
    the family; its prefix multiplier is NOT applied — no conversion factor
    is invented, the token only identifies which family the quantity is in).
    "10" -> None (no token); "1 pak" -> None (unknown token, never guessed).
    """
    if not quantity:
        return None
    m = _QTY_TOKEN_RE.match(quantity.strip())
    if m is None:
        return None
    entry = _PACK_SIZE_UNITS.get(m.group(2).strip().rstrip(".").lower())
    if entry is None:
        return None
    return entry[0]


def _unit_price_base_unit(
    rows: list[dict[str, Any]],
    cp_by_id: dict[int, dict[str, Any]],
    head_quantity: str | None,
    published_unit: str | None,
) -> str | None:
    """The base unit the chain's unit_price values are per, else None (#45).

    See the block comment above for the rules. Returns a base-unit label
    ("kg" / "L" / "kom") only when every rule holds; None means "keep the
    published unit". None carries two meanings the caller must tell apart
    (cjena-hr #610): "already published in the right family" — the crawled
    unit_price is valid, keep it — and a genuine gate failure — publish no
    unit_price. _aggregate_chains distinguishes them via the same-family
    check below.
    """
    head_family = _quantity_unit_family(head_quantity)
    if head_family is None:
        return None  # family not determinable from the quantity token
    if _PUBLISHED_FAMILY.get(published_unit) == head_family:
        return None  # already published in the right family
    base_unit = _FAMILY_BASE_UNIT[head_family]
    low, high = _FAMILY_PLAUSIBLE_RANGE[head_family]
    checked = 0
    for row in rows:
        unit_price = row.get("unit_price")
        if unit_price is None:
            continue  # contributes nothing to unit_price_min
        up = float(unit_price)
        if up <= 0:
            continue  # a published 0 is "no unit price", not a price
        cp = cp_by_id.get(row.get("chain_product_id"))
        if cp is None:
            return None  # cannot look the row's quantity up — fail closed
        if _quantity_unit_family(cp.get("quantity")) != head_family:
            return None  # this row's quantity names another family — fail closed
        prices = [
            float(row[key])
            for key in ("regular_price", "special_price", "eff_price")
            if row.get(key) is not None and float(row[key]) > 0
        ]
        if not prices:
            return None  # unit_price with no price at all — fail closed
        # unit_price equal to a price means the row is priced per piece (the
        # crawler's fallback, base.py:811) — not proof of a per-base price.
        if any(abs(up - p) <= max(0.01, 0.01 * up) for p in prices):
            return None
        # Otherwise the implied pack size (effective price / unit_price) must
        # be a plausible size in the family's base unit.
        eff = row.get("eff_price")
        base_price = float(eff) if eff is not None and float(eff) > 0 else prices[0]
        implied = base_price / up
        if not (low <= implied <= high):
            return None  # implausible pack size — fail closed
        checked += 1
    if checked == 0:
        return None  # no unit_price anywhere on the chain — nothing to label
    return base_unit


# ---------------------------------------------------------------------------
# cjena-hr #801 (S2): fail closed when the per-unit price scale is ambiguous.
#
# The #482 division unit_price_min = min_price / base_quantity ASSERTS the
# headline price is the WHOLE canonical pack's price. For pivac "10/1"-style
# egg rows that premise is wrong: pivac publishes no CIJENA_ZA_JEDINICU_MJERE
# (the crawler falls unit_price back to price — the #45 per-piece signature,
# base.py:811), and its NETO_KOLIČINA is a placeholder fraction ("0,01" on
# the 10-egg row, count/100 encoding). Measured 2026-12-09: 0,18 € is then
# the PER-EGG price (pack ≈ 1,80 €), and the division fabricates 0,018
# €/kom — 13.6x below the comparable 2,45 €/pack row — a wrong number that
# ripples into basket totals and comparison views.
#
# The safe behaviour is to NOT assert a scale the data does not prove: when
# the row's own data gives no independent proof of the price scale, publish
# the headline price with unit_price_min = null (the existing "no unit
# price" contract — consumers already render that fail-closed) instead of a
# fabricated normalisation. Never multiply the price up to a pack total:
# that invents a price the retailer never published.
#
# Proof of scale: the row that SUPPLIED min_price carries its OWN unit
# price — different from that row's prices, so not the crawler's per-piece
# fallback — and it agrees with the division. The proof is tied to the
# supplier row (Luna review FIX on PR #251): a DIFFERENT store's unit
# price matching min_price / base_quantity proves nothing about the
# cheapest row's scale — the cheapest row may be priced per piece while
# the other store's row is genuinely per pack, so the match must not
# release the fabricated unit_price_min. Absent the supplier row's proof,
# the gate fires when a NAME-derived pack is contradicted by a supplier
# row's independent unit price (it agrees with neither the row's own prices
# nor the division), or — on the pivac supplier feed only (cjena-hr #801's
# family) — when the quantity column is a placeholder fraction (cjena-hr
# #222: a kom quantity below 1, including a published zero), or — #801
# rounds 2-3 (PR #251) — on the pivac EGG family (the name carries egg tray
# notation), for ANY quantity value: the feed's price column is the per-egg
# price (#45 signature) and its NETO column is the placeholder encoding, so
# no quantity value (the #229 "1" marker, fractions, zeros, junk, a count
# above 1, or nothing at all) states whether the price is per egg or per
# tray — only the supplier row's own independent unit price proves the
# scale. Retail chains keep the #482/#173 name-first doctrine: a junk
# quantity column does not silence a name-proven pack. On NON-egg rows a
# MISSING quantity is not a placeholder: the
# #482 name-first doctrine still trusts the name when the retailer
# publishes no quantity at all, and an agreeing name+quantity pair is
# itself corroboration (no contradiction fires).
# ---------------------------------------------------------------------------


def _quantity_is_placeholder(raw: str | None, unit: str | None) -> bool:
    """True when the row's own quantity is a #222 placeholder, not a size.

    A countable (kom) quantity below 1 — including a published zero — is a
    mis-parsed pack notation ("0,01" on a 10-egg row), the same shape the
    #222 sanity gate quarantines. Weight/volume fractions are real (0.005 kg
    spice sales are measured) and never placeholders. A missing quantity is
    NOT a placeholder here: absence leaves the #482 name-first doctrine
    intact; only an actively bad value fails the row closed.
    """
    if _PUBLISHED_FAMILY.get(unit) is not QuantityFamily.PIECE:
        return False
    if not raw:
        return False
    m = _QTY_NUM_RE.match(raw.strip())
    if m is None:
        return False
    try:
        q = float(m.group(1).replace(",", "."))
    except ValueError:
        return False
    return q < 1.0


def _scale_unproven(
    rows: list[dict[str, Any]],
    head_quantity: str | None,
    head_name: str | None,
    published_unit: str | None,
    canonical: CanonicalPack,
    min_price: float,
    base_quantity: float,
    chain_code: str | None,
) -> bool:
    """True when min_price / base_quantity asserts an unproven scale (#801).

    ``rows`` are the chain's latest-price rows, ``canonical`` the #482
    canonical pack, ``head_name`` the head product's name,
    ``published_unit`` the normalised sales unit,
    ``chain_code`` the chain the rows belong to. Returns False when a row
    that supplied ``min_price`` proves the headline is the pack total (that
    row's OWN independent unit price agrees with the division), True when
    no such proof exists AND the pivac supplier feed's placeholder quantity
    shape (#222) stands unchallenged, a NAME-derived pack is contradicted
    by a supplier row's independent unit price, or — on the pivac supplier
    feed's EGG family (#801 rounds 2-3, PR #251) — the row simply lacks
    that proof: no quantity value on an egg row states the price scale.

    The proof is tied to the supplier row (Luna review FIX on PR #251):
    only rows whose own price IS ``min_price`` can prove the scale of
    ``min_price``. A different store's unit price matching the division
    is not proof — it says nothing about how the cheapest row is priced
    (per piece vs per pack), and accepting it would let the cheapest
    row's fabricated ``unit_price_min`` through.

    A base_quantity of 1 needs no proof on non-egg rows: the division is
    the identity and publishes the supplier row's own price, so there is
    no scale to fabricate (#245/#248 per-piece rows land here). The pivac
    EGG family is the exception (cjena-hr #801 rounds 2-3, PR #251): there
    the price column is the per-egg price and the quantity column is the
    placeholder encoding itself, so an identity division would only
    preserve the misleading per-unit figure and a count above 1 would only
    restate the tray size — egg rows fail closed unless a supplier row
    proves the scale, whatever the quantity says.

    The placeholder-quantity trigger is scoped to the pivac supplier feed
    (cjena-hr #801's family): a kom quantity below 1 there is a mis-parsed
    NETO encoding, and the name's count token is exactly what produced the
    #801 fabrication. Retail chains keep the #482/#173 name-first doctrine:
    a junk quantity column does not silence a name-proven pack (the #173
    "named piece count wins" rows and the #266 goldens publish price /
    count). The egg-family rule goes further (#801 rounds 2-3): on an egg
    row NO quantity value proves the price scale, so the row fails closed
    absent the supplier proof above — the #229 "1" marker, fractions,
    published zeros and junk (round 2), a count above 1 that restates the
    tray size without proving the price covers the tray (round 3), and a
    missing quantity alike. The family is scoped by the name's tray
    notation (pivac_egg_tray_count), never by a normalized value alone.

    The unit-price contradiction only fails a NAME-derived pack closed
    (``source`` name / name-slash): that is the #801 claim under test. A
    pack whose scale comes from the quantity column, a wholesale case
    marker, or an agreed name+quantity is not the name's assertion, so a
    mismatched (often wholesale-denominated) unit price does not silence
    it. A plain name-vs-quantity size disagreement is NOT a trigger on its
    own — the #482 name-first doctrine trusts the name, and the healthy
    multipack rows (#266 goldens) publish price / name size.
    """
    if base_quantity <= 0:
        return True
    # cjena-hr #801 rounds 2-3 (PR #251): scope the egg family by the name's
    # tray notation — the same evidence the #229 adapter normalization used
    # — so an egg row is detected even AFTER normalization, per the row's
    # source quantity/name, whatever the normalized value says.
    egg_feed = (
        chain_code == "pivac" and pivac_egg_tray_count(head_name or "") is not None
    )
    if base_quantity == 1 and not egg_feed:
        # Identity division: unit_price_min would be the row's own price.
        return False
    want = min_price / base_quantity
    # The rows that supplied min_price: the division's numerator is THEIR
    # own price, so only their own unit price can corroborate the scale.
    suppliers = [
        row
        for row in rows
        if row.get("eff_price") is not None
        and abs(float(row["eff_price"]) - min_price) <= 1e-9
    ]
    contradicted = False
    for row in suppliers:
        up = row.get("unit_price")
        if up is None or float(up) <= 0:
            continue
        up = float(up)
        # Compare against the supplier row's OWN prices: the #45 fallback
        # signature (unit_price equal to one of them) means the chain
        # published no unit price — not an independent statement.
        prices = [
            float(row[key])
            for key in ("regular_price", "special_price", "eff_price")
            if row.get(key) is not None and float(row[key]) > 0
        ]
        if not prices:
            continue
        if any(abs(up - p) <= max(0.01, 0.01 * up) for p in prices):
            continue
        # The supplier row's own unit price agrees with the division of
        # its own price by the pack quantity: the scale it states is the
        # scale the division computes — proven.
        if abs(up - want) <= max(0.01, 0.01 * abs(want)):
            return False
        # An independent unit price that agrees with NOTHING — neither the
        # row's own prices nor the division — contradicts the scale (#801):
        # fail closed rather than pick a side.
        contradicted = True
    # No independent proof. Does the row's own data actively contradict it?
    # cjena-hr #801 rounds 2-3 (PR #251): on the pivac EGG family the price
    # column is the per-egg price (#45 signature) and the NETO column is the
    # placeholder encoding itself (raw fractions, count/100, the #229-
    # normalized "1" marker), so absent the supplier proof above NO quantity
    # value states whether the price is per egg or per tray: fractions and
    # the "1" marker state no pack size at all (round 2), and a count above
    # 1 states a tray COUNT without proving the price covers the tray
    # (round 3 — price / 10 is the same fabricated division as price / 1).
    # The tray notation proves the pack SIZE, never the price SCALE. Every
    # egg row therefore fails closed unless the proof above released it;
    # the identity exemption is skipped for egg rows for the same reason.
    if egg_feed:
        return True
    # The #222 placeholder shape is the pivac supplier feed's signature
    # (cjena-hr #801's family): retail quantity columns stay under the
    # #482/#173 name-first doctrine, which trusts the name-proven pack.
    if chain_code == "pivac" and _quantity_is_placeholder(
        head_quantity, published_unit
    ):
        return True
    # A unit price that agrees with NOTHING contradicts a NAME-derived pack
    # (#801's claim); it does not silence a quantity/case-marker/agreed pack.
    if contradicted and canonical.source in ("name", "name-slash"):
        return True
    # A plain name-vs-quantity size disagreement is not a trigger: the #482
    # name-first doctrine trusts the name (the #266 multipack goldens publish
    # price / name size despite the retailer quantity column disagreeing).
    return False


def _flag_payload(result: FlagResult) -> dict[str, Any]:
    """FlagResult.numbers() with Decimals converted to floats for JSON."""
    n = result.numbers()
    return {
        "verdict": n["verdict"],
        "current_price": _f(n["current_price"]),
        "best_price_30": _f(n["best_price_30"]),
        "regular_price": _f(n["regular_price"]),
        "history_min": _f(n["history_min"]),
        "history_days": n["history_days"],
        "reference_min": _f(n["reference_min"]),
        "reference": n["reference"],
        "reason": n["reason"],
    }


def _chain_akcija(
    rows: list[dict[str, Any]],
    history_by_cp: dict[int, list[tuple[int | None, HistoryRow]]],
) -> dict[str, Any] | None:
    """Fake-discount verdict for one chain's displayed akcija price (#104).

    The claim is the chain's displayed price: the lowest effective price
    among the chain's store rows that carry a special (akcija) price. If no
    store row carries a special price there is no claim to check -> None.

    The claim is ONE branch's sale, so it is judged against THAT branch's
    own published reference and history window (cjena-crawler #38, F07):
    another branch's lower figure must not mark a genuine reduction at the
    claimed branch as not-genuine.

    References, in priority order:
      * the claimed branch's own published `best_price_30` — the minimum
        over the rows of the claim's store_id (a branch publishes its own
        30-day low; other branches' figures are not this branch's floor);
      * FALLBACK (#104 semantics, kept so a claim whose branch publishes
        no figure of its own is still checked against the only evidence
        available): the chain-wide lowest published `best_price_30`;
      * own history rows attributed to the claim's branch — history rows
        attributed to ANOTHER store are dropped (their cheapness proves
        nothing about the claimed branch); rows with no store attribution
        are kept (prices.store_id is NOT NULL, so this only happens for
        synthetic rows; dropping them unproven would over-filter).
    classify_akcija re-filters the history to the exact window before the
    claim row's date, so the date scope is preserved either way.
    """
    candidates = [
        r
        for r in rows
        if r.get("special_price") is not None
        and r["special_price"] > 0
        and r.get("eff_price") is not None
        and r.get("price_date") is not None
    ]
    if not candidates:
        return None
    # The displayed price is the chain's minimum: the claim row is the
    # cheapest special-price row (ties: newest observation, then store).
    claim = min(
        candidates,
        key=lambda r: (r["eff_price"], -r["price_date"].toordinal(), r["store_id"]),
    )
    # #38 (F07): the branch's OWN published 30-day low first — the claim is
    # this branch's sale, so this branch's figures are the reference.
    claim_store = claim.get("store_id")
    store_published = [
        r["best_price_30"]
        for r in rows
        if r.get("store_id") == claim_store
        and r.get("best_price_30") is not None
        and r["best_price_30"] > 0
    ]
    store_best = min(store_published) if store_published else None
    # Fallback (#104): when the claimed branch publishes no figure, the
    # chain-wide published minimum is the only available evidence.
    published = [
        r["best_price_30"]
        for r in rows
        if r.get("best_price_30") is not None and r["best_price_30"] > 0
    ]
    chain_best = min(published) if published else None
    reference_best = store_best if store_best is not None else chain_best
    # #38 (F07): keep only the claimed branch's own history (or rows with
    # no store attribution — see docstring).
    history: list[HistoryRow] = []
    for cp_id in {r["chain_product_id"] for r in rows}:
        for store_id, hrow in history_by_cp.get(cp_id, ()):
            if store_id is None or store_id == claim_store:
                history.append(hrow)
    result = classify_akcija(
        PriceRow(
            price_date=claim["price_date"],
            regular_price=claim.get("regular_price"),
            special_price=claim.get("special_price"),
            best_price_30=claim.get("best_price_30"),
        ),
        history,
        best_price_30=reference_best,
    )
    return _flag_payload(result)


# ---------------------------------------------------------------------------
# cjena-crawler #253 (S2): the per-piece canonicalisation guard.
#
# The #482 name-first canonicalisation lets the product NAME's pack token
# ("JAJA K PLUS M 10/1 GASTRO" -> 10 pieces) set base_quantity and divide
# min_price by it: unit_price_min = min_price / base_quantity. When the
# row's own arithmetic proves the price is PER PIECE, that division
# fabricates a per-piece price the pack token divides down by its size.
#
# Measured case (lane fix-1254-eggunit, 2026-12-10, read-only; evidence in
# cjena-hr branch fix-1254-eggunit d100ce84): EAN konzum:02000043 "JAJA K
# PLUS M 10/1 GASTRO" — crawler quantity "1.00 ko" (1 piece), unit_price ==
# regular_price = 0.14 (the #45 per-piece fallback signature, base.py:811:
# the chain published no unit price, so the crawler copied the selling
# price), yet search/product published unit_price_min = 0.014 with
# base_quantity = 10 while basket/branch published the raw 0.14 — a 10x
# disagreement on the same EAN. Market proof: 10/1 egg packs are EUR
# 1.69-3.55, so EUR 0.14/PACK is 12-24x below every comparable; EUR 0.14
# PER EGG (EUR 1.40/pack) is in market.
#
# The guard: when the row's arithmetic proves per-piece pricing, the name's
# pack token must NOT divide the price. The proof is the FEED's: the
# retailer quantity resolving to exactly one piece ("1.00 ko") — the row
# then publishes the feed's quantity (base_quantity 1) with
# unit_price_min = min_price. The #45 signature (unit_price == price)
# alone is deliberately NOT a trigger: the #245/#228 pack-total rows
# (pivac "JAJA M 20 komada*PIVAC", NETO "0,2" = 20/100) carry the same
# signature with a placeholder NETO fraction and are pinned to divide by
# the name token (test_pack_size_482.py::test_pivac_egg_card_245) — the
# feed's ONE-PIECE statement is the discriminator. A chain row carrying
# an independent (differing) unit price keeps the division: that unit
# price is a scale statement outranking the per-piece reading.
# ---------------------------------------------------------------------------


def _feed_piece_quantity(quantity: str | None) -> Decimal | None:
    """The feed quantity when it resolves to exactly ONE piece, else None.

    "1.00 ko" / "1 kom" -> Decimal(1); anything else (a different count, a
    mass/volume token, no quantity) -> None. The retailer's own quantity
    column stating one piece is a per-piece statement the name token must
    not override (cjena-crawler #253).
    """
    if not quantity:
        return None
    m = _QTY_TOKEN_RE.match(quantity.strip())
    if m is None:
        return None
    try:
        value = Decimal(m.group(1).replace(",", "."))
    except InvalidOperation:
        return None
    if value != 1:
        return None
    entry = _PACK_SIZE_UNITS.get(m.group(2).strip().rstrip(".").lower())
    if entry is None or entry[0] is not QuantityFamily.PIECE:
        return None
    return Decimal(1)


def _per_piece_evidence(rows: list[dict[str, Any]]) -> tuple[bool, bool]:
    """(independent_unit_price, fallback_signature) over the chain's rows.

    ``independent_unit_price``: at least one row carries a unit price that
    differs from all of its prices (regular / special / effective) — the
    chain DID publish a per-base-unit price; a scale statement that
    outranks any per-piece reading. ``fallback_signature``: at least one
    row's unit price equals its own price — the #45 fallback copy
    (base.py:811: the chain published no unit price, the crawler copied
    the selling price), the per-piece proof of cjena-crawler #253. Rows
    without a unit price carry no statement and are ignored. The
    comparison tolerance mirrors the #251 signature check.
    """
    independent = False
    seen_signature = False
    for row in rows:
        up = row.get("unit_price")
        if up is None or float(up) <= 0:
            continue
        up = float(up)
        prices = [
            float(row[key])
            for key in ("regular_price", "special_price", "eff_price")
            if row.get(key) is not None and float(row[key]) > 0
        ]
        if not prices:
            continue
        if any(abs(up - p) <= max(0.01, 0.01 * p) for p in prices):
            seen_signature = True
        else:
            # An independent unit price: the chain DID publish a unit price
            # and it is not the per-piece fallback — no per-piece proof.
            independent = True
    return independent, seen_signature


def _representative_distance(
    store_id: int, locations: dict[int, dict[str, Any]]
) -> float:
    """Sort distance for the chain representative (cjena-crawler#274).

    Unknown distance — a store without coordinates whose town has no centroid
    either — sorts LAST (math.inf), never 0: an unknown distance must not read
    as "nearest". Known distances pass through unchanged.
    """
    meters = locations.get(store_id, {}).get("distance_m")
    return float(meters) if meters is not None else math.inf


def _aggregate_chains(
    cps: list[dict[str, Any]],
    latest_rows: list[dict[str, Any]],
    chain_id_to_code: dict[int, str],
    history_by_cp: dict[int, list[tuple[int | None, HistoryRow]]] | None = None,
    *,
    product_name: str | None = None,
    locations: dict[int, dict[str, Any]] | None = None,
    search_offer_identity: bool = False,
    search_store_id: int | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Group per-chain-product latest-price rows into per-chain response rows.

    A chain may list the same global product under several codes; the response
    is one row per chain (upstream `/v1` shape), merged with min-of-mins,
    max-of-maxs and a mean-of-means over the store rows (each row is one
    store's latest observation).

    `history_by_cp` (cjena-hr #104): when given (even as an empty dict), each
    chain row carries an `akcija` key — the fake-discount verdict with its
    numbers, or None when the chain carries no special-price claim. When
    None (search/list paths), the key is absent: the response shape is
    unchanged for them. Each value is a list of (store_id | None, HistoryRow)
    pairs — the store attribution lets _chain_akcija keep only the claimed
    branch's own history (cjena-crawler #38, F07).

    `unit` (cjena-crawler #45): the sales unit, UNLESS the chain's unit_price
    values are proven to be per the base unit of the quantity's family and
    that family differs — then the base unit is published instead, so the
    price and the unit it is per travel together. See _unit_price_base_unit.

    `unit`/`base_quantity`/`unit_price_min` (cjena-hr #482): the canonical
    pack comes first — the product name's own size token ("330 G") is the
    trusted evidence; when it proves the pack, the row publishes that
    family's base unit, the canonical size as base_quantity, and
    unit_price_min = min price / canonical size (the issue's formula, so
    label and value are consistent by construction). When the name proves
    nothing, a compatible retailer quantity or the #45 evidence gate
    supplies the pack size. The division itself is gated by #801
    (_scale_unproven): when no independent unit price proves the scale and
    a supplier row's unit price contradicts a name-derived pack, or — on
    pivac — the retailer's own quantity column is a placeholder,
    unit_price_min stays null — the headline price publishes without a
    fabricated per-unit normalisation.

    The listing that supplies the minimum positive price also supplies the
    canonical pack. The response's legacy size and unit fields are projections
    of that record.
    """
    cp_by_id = {cp["id"]: cp for cp in cps}
    by_chain: dict[int, list[dict[str, Any]]] = {}
    for row in latest_rows:
        cp = cp_by_id.get(row["chain_product_id"])
        if cp is None:
            continue
        by_chain.setdefault(cp["chain_id"], []).append(dict(row))

    out: dict[str, list[dict[str, Any]]] = {}
    for chain_id, rows in by_chain.items():
        code = chain_id_to_code.get(chain_id, "unknown")
        if search_store_id is not None:
            branch_rows = [row for row in rows if row["store_id"] == search_store_id]
            if any(
                row["eff_price"] is not None and row["eff_price"] > 0
                for row in branch_rows
            ):
                rows = branch_rows
        priced = [
            row for row in rows if row["eff_price"] is not None and row["eff_price"] > 0
        ]
        cheapest = min(
            priced,
            key=lambda row: (
                row["eff_price"],
                row["chain_product_id"],
                row["store_id"],
            ),
            default=None,
        )
        effs = [row["eff_price"] for row in priced]
        min_price = cheapest["eff_price"] if cheapest is not None else None
        dates = [r["price_date"] for r in rows if r["price_date"] is not None]
        stores = {r["store_id"] for r in rows}
        # reference_price (demand 4): the sidrena/bazna cijena — the anchor of
        # the most recent anchor_price_date seen among the stores.
        anchored = [r for r in rows if r.get("anchor_price") is not None]
        ref_price = ref_date = None
        if anchored:
            best = max(
                anchored,
                key=lambda r: (r["anchor_price_date"] or dt.date.min),
            )
            ref_price = best["anchor_price"]
            ref_date = best["anchor_price_date"]
        head = cp_by_id[
            (cheapest if cheapest is not None else rows[0])["chain_product_id"]
        ]
        canonical = canonicalise_pack(
            name=head["name"],
            quantity=head["quantity"],
            unit=head["unit"],
            chain_code=code,
            price_row=cheapest,
            product_name=product_name,
        )
        base_quantity = canonical.size
        unit = canonical.unit_base
        if unit == "l":
            unit = "L"  # Legacy API spelling
        if unit is None:
            unit = (
                "kom"
                if is_piece_goods(head["name"])
                else parse_base_unit(head["unit"])[0] or head["unit"]
            )
        unit_price_value = None
        if base_quantity is not None and min_price is not None:
            # cjena-hr #801: the division asserts the headline price is the
            # WHOLE pack's price. When the row's own data does not prove that
            # scale (no independent unit price AND a contradicted
            # name-derived pack, or — on pivac — a placeholder quantity, or
            # — on pivac eggs — any quantity value, since the feed prices
            # eggs per piece and only an independent unit price proves the
            # scale), fail closed: publish the headline price with no
            # per-unit normalisation rather than a fabricated one.
            if _scale_unproven(
                rows,
                head["quantity"],
                head["name"],
                parse_base_unit(head["unit"], name=head["name"])[0] or head["unit"],
                canonical,
                float(min_price),
                float(base_quantity),
                code,
            ):
                logger.warning(
                    "cjena-hr #801 scale unproven (%s): name=%r quantity=%r "
                    "unit=%r min_price=%s base_quantity=%s — publishing "
                    "min_price with unit_price_min=null, no fabricated "
                    "per-unit normalisation",
                    code,
                    head["name"],
                    head["quantity"],
                    head["unit"],
                    min_price,
                    base_quantity,
                )
            else:
                unit_price_value = min_price / base_quantity
        has_outer_pack = canonical.pack_count > 1
        raw_name = head["name"]
        name = raw_name
        if (
            name
            and canonical.wholesale_case
            and has_outer_pack
            and canonical.source == "quantity"
            and canonical.inner_quantity is not None
        ):
            inner = _format_case_number(canonical.inner_quantity)
            name = f"{name} ({canonical.pack_count} × {inner} {unit})"
        row: dict[str, Any] = {
            "chain": code,
            "chain_name": chain_display_name(code),
            "code": head["code"],
            "name": name,
            "raw_name": raw_name,
            "brand": head["brand"],
            "category": head["category"],
            "unit": unit,
            "raw_unit": head["unit"].strip() if head["unit"] else None,
            "quantity": (
                None
                if (is_piece_goods(head["name"]) and base_quantity is None)
                or is_notebook(head["name"])
                else _s(head["quantity"])
            ),
            "base_quantity": _f(base_quantity),
            "canonical_pack": {
                "pack_count": canonical.pack_count,
                "inner_quantity": _f(canonical.inner_quantity),
                "unit_base": canonical.unit_base,
                "evidence": canonical.source,
            }
            if canonical.trusted
            else None,
            "pack_quantity_conflict": canonical.disagreement,
            "wholesale_case": canonical.wholesale_case,
            "inner_pack_quantity": _f(canonical.inner_quantity)
            if has_outer_pack
            else None,
            "outer_pack_count": canonical.pack_count if has_outer_pack else None,
            "min_price": _f(min_price),
            "max_price": _f(max(effs)) if effs else None,
            "avg_price": (_f(sum(effs) / len(effs)) if effs else None),
            "unit_price_min": _f(unit_price_value),
            "price_date": max(dates).isoformat() if dates else None,
            "n_stores": len(stores),
            "reference_price": _f(ref_price),
            "reference_price_date": ref_date.isoformat() if ref_date else None,
        }
        if search_offer_identity and cheapest is not None:
            row["_search_price_store_id"] = cheapest["store_id"]
            if locations is not None:
                row["_search_price_store_town"] = locations.get(
                    cheapest["store_id"], {}
                ).get("town_name")
        if locations is not None:
            # cjena-crawler#274 (RC1-T1c, Astra B4): the representative must
            # keep the 'nearest' label honest. When any priced branch is a
            # fellow-settlement (nearby) store, the representative is the
            # NEAREST priced branch — not the cheapest one, which is what the
            # pre-#274 rule picked and could mislabel the offer. Tie-breaks:
            # cheaper price first, then store_code (deterministic across
            # chains). A branch whose distance is unknown (no store
            # coordinates and no town centroid) sorts LAST — an unknown
            # distance must never read as 0 km ("nearest"). With no priced
            # nearby branch, the historical cheapest-representative rule
            # stands unchanged (towns win price ties).
            priced = [r for r in rows if r["eff_price"] is not None]
            nearby_priced = [
                r for r in priced if locations.get(r["store_id"], {}).get("nearby")
            ]
            if nearby_priced:
                representative = min(
                    nearby_priced,
                    key=lambda r: (
                        _representative_distance(r["store_id"], locations),
                        r["eff_price"],
                        str(locations.get(r["store_id"], {}).get("store_code") or ""),
                        r["store_id"],
                    ),
                )
            else:
                representative = min(
                    priced,
                    key=lambda r: (
                        r["eff_price"],
                        bool(locations.get(r["store_id"], {}).get("nearby")),
                        r["store_id"],
                    ),
                    default=rows[0],
                )
            row.update(_offer_location(locations.get(representative["store_id"], {})))
        if history_by_cp is not None:
            row["akcija"] = _chain_akcija(rows, history_by_cp)
        out.setdefault(code, []).append(row)
    return out


# A historical snapshot (or a future-dated upload) only needs a history
# probe for pairs whose current row postdates the requested cutoff.
_OFFER_FIELDS = (
    "price_date",
    "regular_price",
    "special_price",
    "unit_price",
    "anchor_price",
    "anchor_price_date",
    "special_sale_type",
    "best_price_30",
)
_OFFER_AS_OF_SQL = """
    CROSS JOIN LATERAL (
        SELECT {current_fields}, p.eff_price, p.available
        WHERE p.price_date <= {date}::date
        UNION ALL
        SELECT {history_fields}, {eff} AS eff_price, h.available
        FROM LATERAL (
            SELECT candidate.*
            FROM public.prices candidate
            WHERE p.price_date > {date}::date
              AND candidate.chain_product_id = p.chain_product_id
              AND candidate.store_id = p.store_id
              AND candidate.price_date <= {date}::date
            ORDER BY candidate.price_date DESC
            LIMIT 1
        ) h
    ) offer
"""


def _offer_as_of(date: str) -> str:
    return _OFFER_AS_OF_SQL.format(
        current_fields=", ".join(f"p.{field}" for field in _OFFER_FIELDS),
        history_fields=", ".join(f"h.{field}" for field in _OFFER_FIELDS),
        date=date,
        eff=_EFF.format(a="h"),
    )


_LATEST_PRICES_TEMPLATE = f"""
    SELECT p.chain_product_id, p.store_id,
           {", ".join(f"offer.{field}" for field in _OFFER_FIELDS)}, offer.eff_price
    FROM cjena.current_store_prices p
    {_offer_as_of("$2")}
    WHERE p.chain_product_id = ANY($1::int[])
      {{store_filter}}
      AND ($4::bool OR offer.available IS DISTINCT FROM FALSE)
    ORDER BY p.chain_product_id, p.store_id
"""

# Town comparisons already know the store IDs. Use the existing unique
# (chain_product_id, store_id, price_date) index to stop at the newest row
# for each pair instead of reading and sorting its price history.
# Latest row per (listing, store) ON OR BEFORE the requested date:
# `price_date <= {date}` filters out future-dated rows, `ORDER BY
# price_date DESC LIMIT 1` picks the newest remaining one. The UNIQUE
# (chain_product_id, store_id, price_date) constraint (service/db/psql.sql)
# makes the ordering deterministic — at most one row per (listing, store,
# day), so LIMIT 1 can never tie. Luna BLOCK on PR #249 asked for exactly
# this verification; the semantics are pinned by
# tests/test_search_work_247.py::test_latest_listing_store_lookup_picks_row_on_or_before_date.
_LATEST_LISTING_STORE_SQL = """
    SELECT candidate.*
    FROM public.prices candidate
    WHERE candidate.chain_product_id = {listing_id}
      AND candidate.store_id = {store_id}
      AND candidate.price_date <= {date}::date
    ORDER BY candidate.price_date DESC
    LIMIT 1
"""

# The /v2/staples batched offers (main #205/#235) keep the bounded
# price-history probe from public.prices: they ask for the newest row per
# (listing, store) as of the scope date and are NOT part of the #180 S2
# projection migration. The projection-based current-offers readers above
# (_LATEST_PRICES_TEMPLATE) are what PR #237 / #180 S2 switched over.
_SCOPED_LATEST_PRICES_HISTORY_SQL = """
    SELECT p.chain_product_id, p.store_id, p.price_date, {eff} AS eff_price,
           p.regular_price, p.special_price, p.unit_price,
           p.anchor_price, p.anchor_price_date, p.special_sale_type, p.best_price_30
    FROM unnest({listings}::int[]) AS listing(id)
    CROSS JOIN unnest({stores}::int[]) AS store(id)
    CROSS JOIN LATERAL ({latest_row}) p
    WHERE ({unavailable}::bool OR p.available IS DISTINCT FROM FALSE)
    ORDER BY p.chain_product_id, p.store_id
"""
_SCOPED_LATEST_PRICES_SQL = _LATEST_PRICES_TEMPLATE.format(
    store_filter="AND p.store_id = ANY($3::int[])"
)
_LATEST_PRICES_SQL = _LATEST_PRICES_TEMPLATE.format(
    store_filter="AND $3::int[] IS NULL"
)


def _scoped_latest_prices_sql(
    listings: str, stores: str, date: str, unavailable: str
) -> str:
    return _SCOPED_LATEST_PRICES_HISTORY_SQL.format(
        eff=_EFF.format(a="p"),
        listings=listings,
        stores=stores,
        unavailable=unavailable,
        latest_row=_LATEST_LISTING_STORE_SQL.format(
            listing_id="listing.id", store_id="store.id", date=date
        ),
    )


# Own-history rows for the fake-discount check (cjena-hr #104): every price
# row of the product's chain products dated in [from, to) — strictly BEFORE
# the checked day. Same store scope and availability rule as the displayed
# prices, so the history the verdict is built on is the history the user can
# see. The caller fetches a window twice HISTORY_WINDOW_DAYS wide: the claim
# row's own date can lag the requested date (latest row per store is
# `<= date`), and classify_akcija re-filters to the exact [claim_date - 30d,
# claim_date) window — the filter is idempotent, so a wider fetch is safe
# and a lag beyond 30 days simply yields no history reference (honest
# INSUFFICIENT_HISTORY).
#
# store_id is selected (cjena-crawler #38, F07): the akcija claim is ONE
# branch's sale, and the history the claim is judged against must be that
# branch's own — without branch attribution the classifier could not tell
# one store's cheap history from another's, and a genuine reduction at one
# branch could be marked not-genuine because another branch charged less.
# prices.store_id is NOT NULL (service/db/psql.sql), so every production
# row is attributable; _chain_akcija filters on it.
_HISTORY_PRICES_SQL = """
    SELECT p.chain_product_id, p.store_id, p.price_date,
           {eff} AS eff_price
    FROM public.prices p
    WHERE p.chain_product_id = ANY($1::int[])
      AND p.price_date >= $2::date
      AND p.price_date < $3::date
      AND ($4::int[] IS NULL OR p.store_id = ANY($4::int[]))
      AND ($5::bool OR p.available IS DISTINCT FROM FALSE)
"""


async def _latest_prices(
    chain_product_ids: list[int],
    date: dt.date,
    store_ids: list[int] | None,
    include_unavailable: bool = False,
    *,
    validate_store_chain: bool = False,
) -> list[dict[str, Any]]:
    if not chain_product_ids or store_ids == []:
        return []
    sql = _LATEST_PRICES_SQL.format(eff=_EFF.format(a="p"))
    if store_ids is not None:
        sql = _SCOPED_LATEST_PRICES_SQL
        # ANY accepted duplicate IDs without repeating the resulting offers.
        chain_product_ids = list(dict.fromkeys(chain_product_ids))
        store_ids = list(dict.fromkeys(store_ids))
    if validate_store_chain:
        store_filter = (
            "AND $3::int[] IS NULL"
            if store_ids is None
            else "AND p.store_id = ANY($3::int[])"
        )
        # A price references the listing and store independently. Verify
        # their chain agrees before picking a winner to attribute.
        sql = _LATEST_PRICES_TEMPLATE.format(
            store_filter=store_filter
            + """
            AND EXISTS (
                SELECT 1
                FROM public.chain_products listing
                JOIN public.stores s ON s.chain_id = listing.chain_id
                WHERE listing.id = p.chain_product_id AND s.id = p.store_id
            )
        """
        )
    rows = await _v2db().fetch(
        sql,
        chain_product_ids,
        date,
        store_ids,
        include_unavailable,
    )
    return [dict(r) for r in rows]


def _cheapest_price_rows(
    price_rows: list[dict[str, Any]], ean_by_cp: dict[int, str | None]
) -> dict[tuple[int, str], dict[str, Any]]:
    """(store_id, ean) → the CHEAPEST price row for that key. cjena-crawler#36.

    When several retailer codes (chain_products of different products) map to
    the same global product EAN, one store can have multiple price rows for
    the same (store_id, ean). The old code overwrote the dict key without
    comparing rows — last row won — so the basket price depended on the
    internal code ordering of the price rows, and search could advertise one
    price while the basket charged another.

    Rows with a NULL effective price are missing. Among priced rows, the
    lowest effective price wins, with ties broken by lowest chain_product_id.
    """

    def _rank(row: dict[str, Any]) -> tuple[Any, int]:
        return row["eff_price"], row["chain_product_id"]

    index: dict[tuple[int, str], dict[str, Any]] = {}
    for row in price_rows:
        ean = ean_by_cp.get(row["chain_product_id"])
        if not ean or row["eff_price"] is None:
            continue
        key = (row["store_id"], ean)
        current = index.get(key)
        if current is None or _rank(row) < _rank(current):
            index[key] = row
    return index


def _pack_parity_fields(
    cp: dict[str, Any] | None,
    *,
    chain_code: str,
    price_row: dict[str, Any],
    product_name: str | None,
) -> dict[str, Any]:
    """Canonical pack projection for one priced basket item (#285, RC3-T3a).

    Astra finding D: the basket queries lacked pack inputs, so a basket item
    published the row's raw ``unit_price`` while ``/v2/search`` published the
    canonical ``unit_price_min``/``base_quantity`` — the hr#1254 parity gap.

    Parity rule (issue #285): ``/v2/basket`` and ``/v2/search`` return
    IDENTICAL ``unit_price_min`` and ``base_quantity`` for the same listing
    and price date. ``/v2/search`` publishes the chain's minimum price per
    base unit — ``_aggregate_chains`` picks the cheapest priced row of the
    chain and canonicalises THAT row's listing. The basket therefore quotes
    the same chain-minimum price row (selected with the identical rule in
    ``basket()``): both paths feed the SAME ``canonicalise_pack`` inputs —
    the quoted row's listing ``name``/``quantity``/``unit``, the chain code,
    the quoted price row (for the #45 fallback signature) and the product
    title. ``unit_price_min`` divides the quoted row's effective price by
    ``base_quantity`` — the search row's ``min_price / base_quantity``
    computation. The legacy field names (``unit``, ``base_quantity``,
    ``unit_price_min``) are the search path's names; ``price``/``unit_price``
    keep their per-item meaning untouched.

    Scope caveat (measured, refuter on this PR): the basket quotes the
    CHAIN-WIDE minimum (the unscoped search value). A town-scoped search
    quotes the town-scope minimum, so when the chain's cheapest store lies
    outside the requested scope the two views can differ (measured: town
    with one store at 0.99, chain-min store outside at 0.14 — basket 0.14,
    town search 0.99). The scopes differ by construction (basket: town
    stores + gap-fill; search: the caller's scope), so identity holds
    against the search view that covers the same stores.
    """
    name = cp.get("name") if cp else None
    raw_unit = cp.get("unit") if cp else None
    canonical = canonicalise_pack(
        name=name,
        quantity=cp.get("quantity") if cp else None,
        unit=raw_unit,
        chain_code=chain_code,
        price_row=price_row,
        product_name=product_name,
    )
    base_quantity = canonical.size
    unit = canonical.unit_base
    if unit == "l":
        unit = "L"  # Legacy API spelling (same projection as _aggregate_chains)
    if unit is None:
        unit = (
            "kom" if is_piece_goods(name) else parse_base_unit(raw_unit)[0] or raw_unit
        )
    # ``price_row`` is the chain-minimum row the basket endpoint selected
    # with the SAME rule ``_aggregate_chains`` uses (cheapest eff_price > 0,
    # ties by chain_product_id then store_id), and ``canonical.size`` is the
    # SAME value the search path's ``_aggregate_chains`` uses as
    # ``base_quantity`` (both call the identical ``canonicalise_pack`` on
    # the same listing inputs) — so ``base_quantity`` and ``unit_price_min``
    # equal the search row's for EVERY store of the chain, including a
    # pricier one, whose ``price`` still keeps its own value. Measured for
    # the 10/1 egg 10-pack: base_quantity 10.0 / unit_price_min 0.14 on both
    # paths. Pinned by
    # ``test_parity_holds_for_a_pricier_store_in_the_same_chain`` (the
    # multi-store end-to-end case Luna FIX asked for).
    eff = price_row["eff_price"]
    unit_price_min = (
        eff / base_quantity if base_quantity is not None and eff is not None else None
    )
    return {
        "unit_price_min": _f(unit_price_min),
        "unit": unit,
        "base_quantity": _f(base_quantity),
        "canonical_pack": (
            {
                "pack_count": canonical.pack_count,
                "inner_quantity": _f(canonical.inner_quantity),
                "unit_base": canonical.unit_base,
                "evidence": canonical.source,
            }
            if canonical.trusted
            else None
        ),
    }


def _product_payload(
    product: dict[str, Any], chains_rows: list[dict[str, Any]]
) -> dict[str, Any]:
    notebook = is_notebook(product["name"]) or any(
        is_notebook(row.get("name")) for row in chains_rows
    )
    return {
        "ean": product["ean"],
        "name": product["name"],
        "brand": product["brand"],
        "unit": "kom" if notebook else product["unit"],
        "quantity": None if notebook else _f(product["quantity"]),
        "base_quantity": None,  # filled per chain below; product-level in base units:
        "chains": chains_rows,
    }


def _format_case_number(value: Decimal) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def _case_annotated_name(
    name: str | None, chains_rows: list[dict[str, Any]]
) -> str | None:
    """Annotate a raw inner-pack title when the offer is a larger case (#222)."""
    if not name:
        return name
    return next((row["name"] for row in chains_rows if row["raw_name"] == name), name)


# --------------------------------------------------------------------------
# Demand 5 — chains with display names
# --------------------------------------------------------------------------


@router.get("/chains/", summary="List retail chains with display names (public)")
async def list_chains() -> dict[str, Any]:
    """Chain codes present in the database, with Croatian display names."""
    rows = await _v2db().fetch("SELECT code FROM public.chains ORDER BY code")
    return {
        "chains": [
            {"code": r["code"], "name": chain_display_name(r["code"])} for r in rows
        ]
    }


# --------------------------------------------------------------------------
# Demand 2 — towns and town-scoped stores
# --------------------------------------------------------------------------


@router.get("/towns/", summary="Search the town register (public)")
async def search_towns(
    q: str = Query(
        ..., min_length=1, max_length=100, description="Name prefix/substring"
    ),
    limit: int = Query(10, ge=1, le=MAX_TOWN_SUGGESTIONS),
) -> dict[str, Any]:
    """Diacritic-insensitive town search over `cjena.towns` (6,789 settlements).

    Exact > prefix > substring ordering, mirroring the frontend's own matcher.

    cjena-hr#117 (S1): 328 town names have more than one register row and in
    283 of those the rows disagree on municipality, so a name-only lookup
    resolved to an arbitrary same-name settlement (e.g. q=sibenik returned the
    village Sibenik muni Veliki Grđevac above the city Šibenik, ~253 km away;
    q=senj returned the Buzet settlement above the real Senj, ~88 km away).
    After exact/prefix, rows whose municipality equals the town name (a town
    that is its own municipality) now rank above rows where it does not.
    NULLS LAST is explicit because municipality is nullable (manual residual
    rows) and DESC would otherwise float NULLs above false.

    cjena-hr#868 (S3): trim leading/trailing whitespace before folding. A
    padded query ("Čepin " / " ČEPIN") folded to a padded pattern that no
    name_norm contains, dead-ending the LIKE (0 results) — the same class as
    #820, and the same guard v1 product search already applies
    (service/routers/v1.py: `if not q.strip(): return ...[]`). An
    all-whitespace query now returns no towns instead of folding to a
    whitespace-only LIKE pattern. The diacritic fold itself
    (cjena.f_unaccent = unaccent extension rules) was measured complete for
    every register name in upper, lower and NFD form (#868 diagnosis): the
    issue's literal repro strings were client-side mis-encodings
    ("%C4%8CPIN" decodes to ČPIN, missing the E), not fold gaps.
    """
    q = q.strip()
    if not q:
        return {"towns": []}
    folded = await _v2db().fetchval("SELECT cjena.f_unaccent(lower($1))", q)
    # cjena-crawler#39: LIKE operands take the ESCAPED fold ($2); the exact
    # equality check keeps the RAW fold ($1). ESCAPE '\' is stated explicitly.
    rows = await _v2db().fetch(
        """
        SELECT slug, name, municipality, county
        FROM cjena.towns
        WHERE name_norm LIKE '%' || $2 || '%' ESCAPE '\\'
        ORDER BY (name_norm = $1) DESC,
                 (name_norm LIKE $2 || '%' ESCAPE '\\') DESC,
                 (cjena.f_unaccent(lower(municipality)) = name_norm)
                     DESC NULLS LAST,
                 name
        LIMIT $3
        """,
        folded,
        _escape_like(folded),
        limit,
    )
    return {"towns": [dict(r) for r in rows]}


@router.get("/towns/{slug}", summary="Town detail (public)")
async def town_detail(slug: str) -> dict[str, Any]:
    town = await _resolve_town(slug)
    if town is None:
        raise HTTPException(status_code=404, detail=f"Town '{slug}' not found")
    return {
        "slug": town["slug"],
        "name": town["name"],
        "municipality": town["municipality"],
        "county": town["county"],
        "lat": _f(town["lat"]),
        "lon": _f(town["lon"]),
    }


@router.get("/towns/{slug}/stores/", summary="Stores in a town (public, real mapping)")
async def town_stores(
    slug: str,
    chains: str | None = Query(None, description="Comma-separated chain codes"),
    limit: int = Query(
        200,
        ge=1,
        le=MAX_STORES_PER_TOWN,
        description=f"Page size, 1..{MAX_STORES_PER_TOWN} (default 200; "
        "hard row cap per issue #188)",
    ),
    offset: int = Query(
        0,
        ge=0,
        description="Rows to skip (pagination offset, issue #188)",
    ),
) -> dict[str, Any]:
    """Stores in a town via `cjena.store_town` (issue #15 mapping), NOT
    upstream's substring city match. Works from the mapping alone; `store_type`
    and `imported` reflect `public.stores` once the import has run.

    cjena-hr#808 (S2): `cjena.store_town` carries NULL `address`/`city`/
    `zipcode`/`lat`/`lon` for the coordinate-only kiosk rows (method
    `geocode`, e.g. Tisak/iNovine: the mapping input carried coordinates but
    no street data — 737 of 5,821 rows on the live DB), while `public.stores`
    holds the real values for the same stores (imported via the crawler). The
    towns endpoint used to project ONLY the mapping-table columns, so it
    returned `address: null, city: null` where `GET /v2/stores/?town=` already
    had the real data — the town store list rendered code-only fallback names
    (Delnice: 2 of 10 stores). The projection now falls back column-by-column
    to the `public.stores` row this query already LEFT JOINs: every
    `store_town` value is preserved exactly where present, so no existing row
    changes, and only the NULLs are filled from `public.stores` (measured on
    the live DB: 736 address, 736 city, 763 zipcode, 977 lat/lon fills).
    Where BOTH tables carry a value the mapping table stays authoritative, so
    the residual cross-table drift (68 address / 157 lat disagreements, incl.
    genuinely different street addresses) is unchanged here and remains a
    data-side concern, not a projection one.

    Issue #188 (S2) — bounded rows + pagination: at most `limit` rows are
    returned per request (default 200, hard cap 2000); `offset` skips rows
    so clients can page through a town. The response carries the additive
    keys `count` (rows on this page), `limit`, `offset`, `has_more` (true
    when more matching rows exist beyond this page) and `total` (all
    matching rows, independent of limit/offset). Existing keys and row
    values are unchanged for clients that ignore the new keys."""
    town = await _resolve_town(slug)
    if town is None:
        raise HTTPException(status_code=404, detail=f"Town '{slug}' not found")
    chain_filter = _parse_chain_param(chains)
    rows = await _v2db().fetch(
        f"""
        WITH scope AS ({_TOWN_SETTLEMENTS_BY_SLUG})
        SELECT st.chain_code, st.store_code,
               -- cjena-hr#808: fall back to public.stores (already joined
               -- below) column-by-column; mapping-table values win where
               -- present, so existing rows are unchanged and only NULLs fill.
               COALESCE(st.address, st.city, s.address) AS address,
               COALESCE(st.city, s.city) AS city,
               COALESCE(st.zipcode, s.zipcode) AS zipcode,
               COALESCE(st.lat, s.lat) AS lat,
               COALESCE(st.lon, s.lon) AS lon,
               s.type AS store_type,
               (s.id IS NOT NULL) AS imported,
               st.town_slug, settlement.name AS town_name,
               count(*) OVER () AS total_count
        FROM cjena.store_town st
        LEFT JOIN cjena.towns settlement ON settlement.slug = st.town_slug
        LEFT JOIN public.chains c ON c.code = st.chain_code
        LEFT JOIN public.stores s ON s.chain_id = c.id AND s.code = st.store_code
        WHERE st.town_slug IN (SELECT slug FROM scope)
          AND ($2::text[] IS NULL OR st.chain_code = ANY($2::text[]))
        ORDER BY (st.town_slug = $1) DESC, st.chain_code, st.store_code, st.store_key
        LIMIT $3 OFFSET $4
        """,
        slug,
        chain_filter,
        limit,
        offset,
    )
    # Issue #188: `total_count` is the window count over the page query's
    # full row space (computed before LIMIT/OFFSET), so it needs no second
    # query on a non-empty page. Stripped from the row dicts below. In-memory
    # test doubles that predate #188 fall back to the page length.
    total = (
        int(rows[0]["total_count"]) if rows and "total_count" in rows[0] else len(rows)
    )
    stores = []
    for r in rows:
        d = dict(r)
        d.pop("total_count", None)
        d["chain_name"] = chain_display_name(d["chain_code"])
        d["lat"] = _f(d["lat"])
        d["lon"] = _f(d["lon"])
        stores.append(d)
    return {
        "town": slug,
        "town_name": town["name"],
        "stores": stores,
        # Additive (issue #188): pagination indicators.
        "count": len(stores),
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(stores) < total,
        "total": total,
    }


# --------------------------------------------------------------------------
# Demands 2/4/5/7/8 — search and product detail (town-scoped)
# --------------------------------------------------------------------------

# Use the best whole-word extent of the listing for typos in long names.
# The strict word operator can use the existing GIN trigram index.
_SEARCH_FUZZY_CONFIG = (("pg_trgm.strict_word_similarity_threshold", "0.45"),)
_TOMATO_FORMS = frozenset(("rajcica", "rajcice"))
_TOMATO_OTHER_WORDS = (
    "sjeck|pasir|umak|um[.]|sos|pelat|pire|p[ou]lpa|konc|kecap|ketchup|"
    "susen|oguljen|drobljen|sjemen|sjeme|sadnic|pizza|juha|sok|namaz|"
    "tjesteni|tun[aei]|filet|pas(tet|sat)|mesne|brus(ch|h)|burger|dvopek|"
    "focaccia|gotov|mozzarella|cips"
)
_MILK_COSMETIC_WORDS = "gel|sapun|losion|spf|sampon|kupk|tus|balzam|body|maska|krema"
_MILK_COSMETIC_RE = re.compile(r"\b(?:" + _MILK_COSMETIC_WORDS + ")")
# cjena-hr #1150 (S1): seasonal egg decorations ranked as edible eggs. The
# Popis compare line "jaja 10 kom" was filled with "JAJA U KUTIJI PLAVA
# 12/1" (product_id 90705760, EAN 3850334036728, Kenty decorative egg
# carton, 0,01 €/pack) and the store ranking declared that store cheapest.
# The #803 _ACCESSORY_MARKER_WORDS match WHOLE words, so the inflected /
# abbreviated decoration vocabulary slips through: "kutiji" != "kutija",
# "DEKORACIJA" is not the word "dekor", "u jaju" is not "jaje". These
# query-scoped PREFIX stems (word-start, like _MILK_COSMETIC_RE) close that
# gap. Measured against the 2026-12-06 dedupe corpus (demo-data/dedupe,
# 342 table-egg names + the decoration class): every stem hit is a
# decoration / dye / holder / coloured-egg / seasonal product, and ZERO
# table-egg names (JAJA 10/1 NADALINA, JAJA A 10/1 VRANA, JAJA A BIO MOJE
# JUTRO 6/1, JAJA A KL.RAZRED L 10/1 GALA, JAJA BIO 6/1 VITA-E, JAJA KONZ.
# 10/1 ..., DERIFAJ JAJA A KLASA ...) carry any of them. The stem list is
# deliberately query-scoped (only fires when the query itself is an egg
# query) so it cannot touch other staples; the _EGG_DECOR_QUERY exemption
# keeps a user who deliberately searches for decorations / dyes / Easter
# eggs (q="boja za jaja", q="uskrsnja jaja") undemoted.
_EGG_DECORATION_WORDS = (
    "uskrs|dek|ukras|boj|kutij|tubi|stapic|staklen|svjetl|"
    "drzac|tanjur|stalak|zeco|igrac|poklon|naljepnic|jaju|prug|karo|"
    "mint|zl|plav|zut|zelen|crn|roz|siv|bij|saren|kristal|sjajn|gips"
)
_EGG_DECORATION_RE = re.compile(r"\b(?:" + _EGG_DECORATION_WORDS + r")")
# A query that already names the egg word activates the guard ...
_EGG_QUERY_RE = re.compile(r"\b(?:jaja|jaje)\b")
# ... unless the query itself asks for the decoration / dye / seasonal class,
# in which case demoting that class would hide exactly what was searched for.
# The exemption is NARROW (PR #254 round-2 finding): the decoration / dye
# word must HEAD the phrase — optionally followed by "za" — with the egg
# word after it, so q="boja za jaja" / q="uskrsnja jaja" / q="dekoracija
# jaja" stay undemoted, while a stray decoration word appended to an egg
# query (q="jaja boja") does NOT disable the demotion: the offender carton
# must still sink below real table eggs for that query.
_EGG_DECOR_QUERY_RE = re.compile(
    r"\b(?:uskrs|dekor|ukras|boj|naljepnic|kalup|rezac|staklen|kutij|tubi|"
    r"stapic|igrac|drzac|tanjur|stalak|zeco|svjetl|kristal|gips|saren|"
    r"oslikavan)\w*(?:\s+za)?\s+(?:jaja|jaje)\b"
)
# Resolve the town's store IDs once and probe only stores in the listing's
# chain. The latest-row index lookup avoids walking older offers when the
# newest one is unavailable.
_SEARCH_STORES_SQL = """
    SELECT chain_id, array_agg(id) AS store_ids
    FROM public.stores
    WHERE id = ANY({stores}::int[])
    GROUP BY chain_id
"""
# Apply the same snapshot and tombstone rule before the town candidate cap.
# Merge resolution (PR #237 x gh/main): the eligibility probe reads the
# transactionally maintained current-offers projection (#180 S2) instead of
# main's public.prices latest-row lateral. main's town-chain narrowing is
# preserved above via the search_stores CTE and the _search_match_sql
# predicate; the projection holds exactly one (latest) row per (listing,
# store), so p.store_id = ANY(stores) is main's per-store latest-row probe
# expressed as a single PK/index probe — same EXISTS result, and the {offer}
# lateral keeps #237's snapshot + tombstone rule.
_SEARCH_PRICE_SCOPE_SQL = """
        FROM cjena.current_store_prices p
        {offer}
        WHERE p.chain_product_id = cp.id
          AND p.store_id = ANY({stores}::int[])
          AND ({unavailable}::bool OR offer.available IS DISTINCT FROM FALSE)
          AND offer.eff_price IS NOT NULL
"""


def _escape_like(s: str) -> str:
    """Escape PostgreSQL LIKE metacharacters in user input (cjena-crawler#39).

    LIKE treats ``%``, ``_`` and the escape character itself as
    metacharacters, so raw input makes a search for "50%" match every row
    containing "50" followed by ANY character, and "a_b" match "axb".
    The escape character (backslash) must be escaped FIRST so its own
    backslashes are not re-escaped by the later rules. Always pair the
    result with an ``ESCAPE '\\'`` clause in SQL (backslash is the
    PostgreSQL default, but stating it keeps the intent explicit and
    independent of database-side settings).
    """
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# Issue #280 (RC2-T3b): "prah" (powder) is a fuzzy-only alternative for the
# ground qualifier — "paprika u prahu" is ground paprika. It is not a lexical
# stem (#279 keeps those whole-word/dotted), so it lives here.
_FUZZY_QUALIFIER_EXTRA = {"mljevena": r"\mprah\w*"}


def fuzzy_required_pattern(query: str) -> str | None:
    """Full-intent regex a fuzzy candidate must match, else None (#280).

    The trigram fallback matches on similarity alone, so "paprika
    mljevena" returned ground coffees in Bizovac (sweep 20261210): the
    coffees share "mljevena" but lack the paprika head. For a guarded
    staple intent a fuzzy candidate must carry the FULL intent — every
    word — so a similarity-only name is rejected.

    Gate: the query is multi-word AND at least one word carries a
    ``_WORD_STEMS`` entry (currently only "mljevena"). Single-word staples
    (the home grid) and queries without a stem qualifier are untouched, so
    their fuzzy suggestions stay byte-identical. The paracetamol guard is
    separate and unchanged.
    """
    words = fold_name(query).split()
    if len(words) < 2:
        return None
    if not any(word in _WORD_STEMS for word in words):
        return None
    patterns = word_patterns(query)
    if len(patterns) != len(words):
        return None
    parts = []
    for word, pattern in zip(words, patterns):
        extra = _FUZZY_QUALIFIER_EXTRA.get(word)
        if extra and pattern.startswith("(?:") and pattern.endswith(")"):
            # Widen the qualifier with the fuzzy-only "prah" alternative.
            pattern = f"{pattern[:-1]}|{extra})"
        parts.append(f"(?=.*{pattern})")
    return "".join(parts)


def _search_match_sql(
    q: str,
    limit: int,
    chain_ids: list[int] | None,
    fuzzy: bool,
    *,
    price_scope: str | None = None,
    scoped: bool,
    basket_patterns: tuple[str, str] | None,
    ranked: bool,
    exclude_products: bool = False,
    lemma_lookup: Mapping[str, Sequence[str]] | None = None,
    listing_lemmas: bool = False,
    intent: CategoryIntent | None = None,
) -> tuple[str, list[Any]]:
    """Build the candidate query shared by single and batched search."""
    expr = MATCH_EXPR_SQL
    rules = (
        intent.rules if intent else listing_rules(q, basket=basket_patterns is not None)
    )
    args: list[Any] = [q, chain_ids, limit]
    # Issue #278 (RC2-T2b): placeholder index of the query's derived/composite
    # pattern, set for staple queries. None when the query has no composite.
    derived_param: int | None = None
    folded_q = "lower(immutable_unaccent($1))"
    name_expr = "lower(immutable_unaccent(cp.name))"
    category_expr = "lower(immutable_unaccent(COALESCE(cp.category, '')))"
    tier = "0" if fuzzy else "1"
    score = f"1 - ({expr} <-> {folded_q})"
    query_folded = _fold_diacritics(q)
    group_order = "score DESC, cp.product_id"
    if intent is not None and rules.required_name is not None:
        args.append(rules.required_name.replace(r"\b", r"\y"))
        # Use the trigram index, then check the listing's own name. An
        # inferred leaf from the brand alone cannot admit a listing.
        predicate = f"{expr} ~ $4 AND {name_expr} ~ $4"
        tier = "3"
        if intent.preferred_name:
            args.append(intent.preferred_name.replace(r"\b", r"\y"))
            tier = f"CASE WHEN {name_expr} ~ ${len(args)} THEN 4 ELSE 3 END"
        group_order = f"tier DESC, {group_order}"
    elif basket_patterns is not None:
        args.extend(basket_patterns)
        predicate = f"{expr} ~ $4 AND {name_expr} ~ $5"
    elif fuzzy:
        predicate = f"{expr} %>> {folded_q}"
        score = f"strict_word_similarity({folded_q}, {expr})"
        if needs_medicine_fuzzy_filter(q):
            args.append(PARACETAMOL_PATTERN)
            predicate += f" AND {name_expr} ~ ${len(args)}"
        # Issue #280 (RC2-T3b): separate staple-intent guard — a fuzzy
        # candidate must carry the FULL intent, so the fallback can never
        # return ground coffee for paprika. The paracetamol branch above
        # stays byte-identical (Astra blocker); the two are independent.
        if (required := fuzzy_required_pattern(q)) is not None:
            args.append(required)
            predicate += f" AND {name_expr} ~ ${len(args)}"
    else:
        args.append(rules.anchor or _escape_like(q))
        predicate = (
            f"{expr} LIKE '%' || lower(immutable_unaccent($4)) || '%' ESCAPE '\\'"
        )
        if rules.anchor:
            # Use the indexed anchor, then check the full retailer name.
            if rules.anchor == "napitak":
                args[0] = f"{rules.anchor} {fold_name(q.split()[0])}"
            tier = "3"
        elif ranked and (patterns := word_patterns(q, lemma_lookup=lemma_lookup)):
            name_matches = []
            category_matches = []
            indexed_matches = []
            # Issue #354: a multi-word staple-head query ("skyr borovnica")
            # must keep the head noun's own listings as candidates; an AND
            # across all words drops every plain skyr listing and lets the
            # secondary word's cheaper products (borovnica) win outright.
            staple_head = len(patterns) > 1 and staple_head_intent(q)
            for pattern in patterns:
                args.append(pattern)
                param = f"${len(args)}"
                name_matches.append(f"{name_expr} ~ {param}")
                category_matches.append(f"{category_expr} ~ {param}")
                indexed_matches.append(f"{expr} ~ {param}")
            head_param = f"${len(args) - len(patterns) + 1}"
            name_match = "(" + " AND ".join(name_matches) + ")"
            category_match = "(" + " AND ".join(category_matches) + ")"
            indexed_match = (
                "(" + (" OR " if staple_head else " AND ").join(indexed_matches) + ")"
            )
            predicate = f"({predicate} OR {indexed_match} OR {category_match})"
            # #314: listing-side lemma match via the stored name_lemmas (GIN).
            # The offline CLASSLA run lemmatised every listing name; a query
            # then also finds listings whose name lemmatises to the same lemma
            # (query "jogurt" finds "JOGURTA"). Additive OR branch, skipped
            # entirely when the listing table is absent or no query token
            # resolves to a lemma, so those queries keep the byte-identical
            # pre-#314 predicate.
            if lemma_lookup and listing_lemmas:
                # A surface may carry MULTIPLE lemmas (Luna review FIX
                # round 8, PR #396): collect every lemma of every query
                # token, not just one.
                query_lemmas = sorted(
                    {
                        lemma
                        for w in fold_name(q).split()
                        if w.isalpha() and w in lemma_lookup
                        for lemma in lemma_lookup[w]
                    }
                )
                if query_lemmas:
                    args.append(query_lemmas)
                    predicate = (
                        f"({predicate} OR EXISTS ("
                        f"SELECT 1 FROM public.product_name_lemmas l"
                        f" WHERE l.chain_product_id = cp.id"
                        f" AND l.name_lemmas @> ${len(args)}::text[]))"
                    )
            preferred = name_match
            if query_folded in _TOMATO_FORMS:
                preferred += f" AND {name_expr} !~ '\\m({_TOMATO_OTHER_WORDS})'"
            elif " ".join(query_folded.split()) in {
                "kikiriki maslac",
                "maslac kikiriki",
                "maslac od kikirikija",
            }:
                args.append(PEANUT_BUTTER)
                predicate = f"({predicate} OR {expr} ~ ${len(args)})"
                phrase = f"{name_expr} ~ ${len(args)}"
                args.append(PEANUT_SWEETS)
                preferred = f"{phrase} AND {name_expr} !~ ${len(args)}"
            elif len(patterns) > 1:
                args.append(r"[[:space:]]+".join(patterns))
                preferred = f"{name_expr} ~ ${len(args)}"
            if is_medicine_query(q):
                predicate += f" AND {name_match}"
            markers = _query_marker_regex(q)
            if markers is not None:
                args.append(markers.pattern.replace(r"\b", r"\y"))
                preferred += f" AND {name_expr} !~ ${len(args)}"
            preferred_tier = "3"
            staple_patterns = staple_name_patterns(q)
            if staple_patterns is not None:
                composite, qualifier = staple_patterns
                args.append(composite)
                derived_param = len(args)
                preferred += f" AND {name_expr} !~ ${len(args)}"
                term = patterns[0]
                # A leading noun or a noun ending the label before pack details
                # is a stronger signal than a mention elsewhere in the name.
                args.append(
                    rf"(?:^(?:[0-9][^[:space:]]*[[:space:]]+)?{term}|"
                    rf"{term}(?:[[:space:]]*[0-9]|[[:space:]]*$))"
                )
                head = f"{name_expr} ~ ${len(args)}"
                if qualifier:
                    args.append(qualifier)
                    head = f"({head} AND {name_expr} ~ ${len(args)})"
                preferred_tier = (
                    f"CASE WHEN {head} OR {category_match} THEN 4 ELSE 3 END"
                )
            tier = f"CASE WHEN {preferred} THEN {preferred_tier}"
            if staple_head:
                # Issue #354: a name matching ONLY the head noun (plain
                # "SKYR PRIRODNI") outranks secondary-word-only matches
                # ("BOROVNICA ...") but not the full-phrase preferred tier.
                tier += f" WHEN {name_expr} ~ {head_param} THEN 3"
            tier += f" WHEN {name_match} OR {category_match} THEN 2 ELSE 1 END"
            if is_plain_butter_query(q):
                args.append(PEANUT_BUTTER)
                tier = f"CASE WHEN {name_expr} ~ ${len(args)} THEN 1 ELSE {tier} END"
            group_order = f"tier DESC, {group_order}"
        elif query_folded in _TOMATO_FORMS:
            # Singular and plural labels share a lexical match tier. Keep
            # processed forms and gardening supplies below fresh produce.
            args.append(r"\mrajcic(a|e|i|u|om|ama)\M")
            predicate = f"({predicate} OR {expr} ~ $5)"
            group_order = (
                f"bool_or({name_expr} ~ '\\m({_TOMATO_OTHER_WORDS})'), {group_order}"
            )
        elif query_folded == "mlijeko":
            args.append(r"\mmlije\M")
            predicate = f"({predicate} OR {expr} ~ $5)"
        else:
            words = q.split()
            if len(words) > 1 and all(word.isalnum() for word in words):
                # Match prefixes in reordered descriptions such as
                # "maslac od kikirikija" as well as a contiguous phrase.
                anchor = max(words, key=len)
                args.extend(
                    (
                        r"\m" + anchor,
                        "^" + "".join(r"(?=.*\m" + word + ")" for word in words),
                    )
                )
                predicate = (
                    f"({predicate} OR ({expr} ~ lower(immutable_unaccent($5)) "
                    f"AND {expr} ~ lower(immutable_unaccent($6))))"
                )
    if (
        intent is None
        and basket_patterns is None
        and (query_folded == "mljeko" or (ranked and is_milk_query(q)))
    ):
        # Ingredient and cosmetic labels must not lead or suppress milk
        # suggestions. Any inflected milk form counts (cjena-hr#218).
        excluded = rf"\m({_MILK_COSMETIC_WORDS})|{MILK_SWEETS}"
        if fuzzy and (milk_patterns := staple_name_patterns("mlijeko")):
            # Fuzzy suggestions lack the lexical tiers that demote composites.
            excluded += f"|{milk_patterns[0]}"
        args.append(excluded)
        predicate += f" AND {name_expr} !~ ${len(args)}"
    for expression, operator, pattern in (
        (
            name_expr,
            "~",
            rules.required_name if intent is None and basket_patterns is None else None,
        ),
        (name_expr, "!~", rules.excluded_name),
        (category_expr, "!~", rules.excluded_category),
    ):
        if pattern:
            # PostgreSQL uses \y for the word boundary in these internal rules.
            args.append(pattern.replace(r"\b", r"\y"))
            predicate += f" AND {expression} {operator} ${len(args)}"
    scope_cte = ""
    if scoped and price_scope is None:
        stores = f"${len(args) + 1}"
        date = f"${len(args) + 2}"
        scope_cte = (
            "search_stores AS MATERIALIZED ("
            + _SEARCH_STORES_SQL.format(stores=stores)
            + ")"
        )
        predicate = (
            "cp.chain_id = ANY(ARRAY(SELECT chain_id FROM search_stores))"
            f" AND {predicate}"
        )
        # PR #237 x gh/main merge: the projection scope consumes {offer}
        # (#237's _offer_as_of snapshot/tombstone lateral) and {stores}; main's
        # town-chain narrowing rides in the predicate + search_stores CTE above.
        eligible_stores = stores
        if basket_patterns is not None:
            # Keep the projection index probes inside the listing's chain.
            eligible_stores = (
                "(SELECT scoped.store_ids FROM search_stores AS scoped "
                "WHERE scoped.chain_id = cp.chain_id)"
            )
        price_scope = _SEARCH_PRICE_SCOPE_SQL.format(
            offer=_offer_as_of(date),
            stores=eligible_stores,
            date=date,
            eff=_EFF.format(a="p"),
            unavailable=f"${len(args) + 3}",
        )
    scope_clause = (
        f"AND EXISTS (SELECT 1 {price_scope} OFFSET 0)" if price_scope else ""
    )
    if exclude_products:
        predicate += f" AND cp.product_id <> ALL(${len(args) + 4}::int[])"
    eligible = f"""
        FROM public.chain_products cp
        WHERE cp.product_id IS NOT NULL
          AND {predicate}
          AND ($2::int[] IS NULL OR cp.chain_id = ANY($2::int[]))
          {scope_clause}
    """
    if basket_patterns is None:
        with_scope = f"WITH {scope_cte}" if scope_cte else ""
        product_tier = f"MAX({tier})"
        if derived_param is not None:
            # Issue #278 (RC2-T2b): the tier above is per LISTING, and the
            # aggregate took MAX across a product's retailer listings, so one
            # plain name ("KAVA 150g") lifted a product another chain names
            # as derived ("KAVA JOGURT 150 g") — the web demotes on ANY
            # alternative name for the same product (web/lib/search-relevance.ts
            # relevanceTier, altNames #1128). Compute the product's tier over
            # ALL its listing names instead: when ANY listing name matches the
            # query's derived/composite pattern, the product demotes to the
            # derived tier (2) — demote only, never filter. The EXISTS runs
            # over every chain_products row of the product (product_id index),
            # so the demotion is decided before ORDER BY/LIMIT truncate.
            product_tier = (
                "CASE WHEN EXISTS ("
                "SELECT 1 FROM public.chain_products d"
                " WHERE d.product_id = cp.product_id"
                f" AND lower(immutable_unaccent(d.name)) ~ ${derived_param}"
                f") THEN LEAST({product_tier}, 2) ELSE {product_tier} END"
            )
        sql = f"""
            {with_scope}
            SELECT cp.product_id, MAX({score}) AS score, {product_tier} AS tier
            {eligible}
            GROUP BY cp.product_id
            ORDER BY {group_order}
            LIMIT $3
        """
    else:
        # Apply the same availability gate before each retailer's cap.
        with_scope = f"{scope_cte}," if scope_cte else ""
        sql = f"""
            WITH {with_scope} matches AS (
                SELECT cp.chain_id, cp.product_id, MAX({score}) AS score
                {eligible}
                GROUP BY cp.chain_id, cp.product_id
            ), ranked AS (
                SELECT *, row_number() OVER (
                    PARTITION BY chain_id ORDER BY score DESC, product_id
                ) AS position
                FROM matches
            )
            SELECT product_id, MAX(score) AS score
            FROM ranked
            WHERE position <= $3
            GROUP BY product_id
            ORDER BY score DESC, product_id
        """
    return sql, args


async def _search_matched_product_ids(
    q: str,
    limit: int,
    chain_ids: list[int] | None,
    fuzzy: bool,
    *,
    store_ids: list[int] | None = None,
    price_date: dt.date | None = None,
    include_unavailable: bool = False,
    basket_patterns: tuple[str, str] | None = None,
    exclude_product_ids: list[int] | None = None,
    relevance: dict[int, int] | None = None,
    lemma_lookup: Mapping[str, Sequence[str]] | None = None,
    listing_lemmas: bool = False,
    intent: CategoryIntent | None = None,
) -> list[tuple[int, float]]:
    """Rank one match mode, using only eligible chain listings in a store scope."""
    if store_ids == []:
        return []
    sql, args = _search_match_sql(
        q,
        limit,
        chain_ids,
        fuzzy,
        scoped=store_ids is not None,
        basket_patterns=basket_patterns,
        ranked=relevance is not None,
        exclude_products=bool(exclude_product_ids),
        lemma_lookup=lemma_lookup,
        listing_lemmas=listing_lemmas,
        intent=intent,
    )
    if store_ids is not None:
        args.extend((store_ids, price_date, include_unavailable))
    if exclude_product_ids:
        args.append(exclude_product_ids)
    set_config = _SEARCH_FUZZY_CONFIG if fuzzy else ()
    if store_ids is not None:
        # JIT compilation can dominate these short index-driven lookups.
        set_config += (("jit", "off"),)
    if set_config:
        rows = await _v2db().fetch(sql, *args, set_config=set_config)
    else:
        rows = await _v2db().fetch(sql, *args)
    if relevance is not None:
        relevance.update(
            (r["product_id"], r.get("tier", 0 if fuzzy else 3)) for r in rows
        )
    return [(r["product_id"], float(r["score"])) for r in rows]


class OfferLocation(BaseModel):
    offer_scope: Literal["town", "nearby"] = Field(
        description="Whether the quoted store is in the selected settlement or elsewhere."
    )
    distance_km: float | None = Field(
        default=None,
        description="Straight-line distance from the selected settlement centre, if known.",
    )
    town_name: str | None = Field(
        default=None, description="Settlement of the quoted store."
    )


def _offer_response_schema(**properties: Any) -> dict[str, Any]:
    return {
        "responses": {
            "200": {
                "content": {
                    "application/json": {
                        "schema": {"type": "object", "properties": properties}
                    }
                }
            }
        }
    }


# Renamed from _OFFER_FIELDS on merge: PR #237 defines a same-named tuple of
# offer price fields (consumed by _offer_as_of / _LATEST_PRICES_TEMPLATE).
# This dict is the OpenAPI schema for the offer-location object.
_OFFER_LOCATION_SCHEMA = {
    "type": "object",
    "properties": OfferLocation.model_json_schema()["properties"],
}
_PRODUCT_OFFERS = {"type": "array", "items": _OFFER_LOCATION_SCHEMA}

# cjena-crawler#399 (RC3): the canonical pack / unit-price fields the
# responses ALREADY carry (#270 RC3-T2 chain rows, #285 RC3-T3a basket
# parity) were runtime-only — app.openapi() declared zero of them, so the
# contract regeneration (docs/openapi.json -> web/lib/api-schema.ts) could
# not see them and the web could not feature-detect canonical_pack.
# Declared here, additive only. Types follow the runtime expressions in
# _aggregate_chains / _pack_parity_fields and docs/contracts/pack-unit-price.md
# rule 1: canonical_pack is null exactly when CanonicalPack.trusted is
# false (no measurable size); pack_quantity_conflict = CanonicalPack.
# disagreement; wholesale_case = CanonicalPack.wholesale_case; raw_name =
# the listing's raw name (chain_products.name, NOT NULL).
_CANONICAL_PACK_PROPERTIES = {
    "canonical_pack": {
        "anyOf": [
            {
                "type": "object",
                "description": (
                    "The canonical sellable pack (CanonicalPack) — null when "
                    "the pack is untrusted (no measurable size)."
                ),
                "properties": {
                    "pack_count": {
                        "type": "integer",
                        "description": (
                            "Number of inner packs in the sellable pack "
                            "(1 = single retail pack)."
                        ),
                    },
                    "inner_quantity": {
                        "anyOf": [{"type": "number"}, {"type": "null"}],
                        "description": (
                            "Size of one inner pack in unit_base; present "
                            "when the pack is trusted."
                        ),
                    },
                    "unit_base": {
                        "anyOf": [{"type": "string"}, {"type": "null"}],
                        "description": "Base unit family: kg, l or kom.",
                    },
                    "evidence": {
                        "anyOf": [{"type": "string"}, {"type": "null"}],
                        "description": (
                            "Which input established the pack: name, "
                            "quantity, name-slash, case-marker, "
                            "product-name, published-unit-price or "
                            "sales-unit."
                        ),
                    },
                },
            },
            {"type": "null"},
        ],
        "description": (
            "Canonical pack record (docs/contracts/pack-unit-price.md rule 1)."
        ),
    },
    "pack_quantity_conflict": {
        "type": "boolean",
        "description": (
            "True when the feed quantity contradicts the name, or is "
            "unreadable or implausible (CanonicalPack.disagreement)."
        ),
    },
    "wholesale_case": {
        "type": "boolean",
        "description": "True when the listing is a wholesale case.",
    },
    "raw_name": {
        "type": "string",
        "description": (
            "The listing's raw product name, before any case-annotation suffix."
        ),
    },
    "unit_price_min": {
        "anyOf": [{"type": "number"}, {"type": "null"}],
        "description": (
            "Minimum price per base unit (min_price / base_quantity); "
            "null when no measurable size exists."
        ),
    },
    "unit": {
        "anyOf": [{"type": "string"}, {"type": "null"}],
        "description": (
            'Base unit of the offer (kg, l, kom; legacy "L" spelling for litres).'
        ),
    },
    "base_quantity": {
        "anyOf": [{"type": "number"}, {"type": "null"}],
        "description": (
            "Pack size in base units (pack_count x inner_quantity); "
            "null when untrusted."
        ),
    },
}

# Chain rows (/v2/search/, /v2/products/{ean}/) and basket items
# (/v2/basket/) are ONE object type across the three routes — pinned by
# tests/test_town_offers_264.py::test_openapi_documents_offer_locations —
# so the shared item object carries the offer-location fields plus the
# canonical pack fields. The canonical fields are optional properties: a
# basket item simply omits the chain-only ones (pack_quantity_conflict,
# wholesale_case, raw_name). The basket `ranking` array keeps the plain
# offer-location rows (store-level rows, no pack fields).
_PRODUCT_OFFER_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        **_OFFER_LOCATION_SCHEMA["properties"],
        **_CANONICAL_PACK_PROPERTIES,
        "store_id": {
            "type": "integer",
            "description": "On priced search offers, ID of the branch supplying min_price.",
        },
        "store_key": {
            "type": "string",
            "description": "On priced search offers, canonical chain:store_code key.",
        },
        "store_name": {
            "type": "string",
            "description": "On priced search offers, address or code of the source branch.",
        },
        "store_town_name": {
            "type": ["string", "null"],
            "description": "On priced search offers, settlement of the source branch if known.",
        },
        "price_scope": {
            "type": "string",
            "enum": ["store", "chain"],
            "description": "On priced search offers, requested branch quote or chain aggregate.",
        },
    },
}
_CHAIN_ROW_OFFERS = {"type": "array", "items": _PRODUCT_OFFER_ITEM_SCHEMA}

_PRODUCT_OFFER_PROPERTIES = {
    "chains": _CHAIN_ROW_OFFERS,
    "has_town_offer": {
        "type": "boolean",
        "description": "At least one priced store in the selected settlement itself.",
    },
}

_BASKET_STORES = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            **_OFFER_LOCATION_SCHEMA["properties"],
            "items": _CHAIN_ROW_OFFERS,
        },
    },
}


def _offer_location(store: dict[str, Any]) -> dict[str, Any]:
    meters = store.get("distance_m")
    return {
        "offer_scope": "nearby" if store.get("nearby") else "town",
        "distance_km": round(float(meters) / 1000, 2) if meters is not None else None,
        "town_name": store.get("town_name"),
    }


@dataclasses.dataclass
class _TownOfferScope:
    town: dict[str, Any]
    stores: dict[int, dict[str, Any]]
    chain_codes: list[str] | None
    nearby: dict[int, dict[str, Any]] | None = None

    async def nearby_stores(self) -> dict[int, dict[str, Any]]:
        if self.nearby is None:
            rows = (
                await _nearby_offer_stores(self.town, self.chain_codes)
                if self.town.get("town_has_mapping")
                else []
            )
            self.nearby = {row["store_id"]: row for row in rows}
        return self.nearby


def _municipality_key(name: Any) -> str | None:
    """Normalized municipality name for the artifact lookup (#313 part 2).

    Delegates to the reader's canonical normalizer
    (``osm_municipality.normalize_municipality_name``), which strips the
    administrative prefixes ("Grad ", "Općina ", "Town of ", "Municipality
    of", case-insensitive — the same set _town_settlements_sql strips in SQL),
    trims whitespace and casefolds, so a registry name matches the OSM polygon
    name the artifact stores. None for an empty/absent name — the caller then
    skips the widening (fail-open).
    """
    return osm_municipality.normalize_municipality_name(name)


async def _municipality_widened_candidates(
    scope: _TownOfferScope,
) -> list[dict[str, Any]]:
    """cjena-crawler#313 part 2: candidate stores in polygon-adjacent
    municipalities, for the nearby lookup's give-up path.

    The nearby radius scan (NEARBY_OFFER_RADIUS_M) is purely distance-based:
    when it resolves nothing, the product page goes empty even though stores
    in an ADJACENT municipality sell the EAN (the sweep's
    ``empty_sold_nearby`` class, 38.79 % of pairs on the 20261210 run). This
    widens the candidate set to the stores the OSM municipality artifact
    assigns to municipalities polygon-adjacent to the town's own — the
    root-cause fix for "empty product page despite sales nearby".

    ADDITIVE and FAIL-OPEN: returns [] — today's behaviour exactly — when
    the artifact is absent, unreadable or malformed (logged as a warning,
    never raised), when the town's municipality is unknown to the artifact
    (the reader's adjacency resolves to the empty set), or when the town has
    no centroid coordinates (a widened distance is unknowable). No response
    shape changes: widened rows carry the same keys as the radius rows
    (``nearby``/``outside_town_scope`` TRUE, distance_m, town_name, …).

    Store-key contract: the artifact's assignment keys are
    ``chain_code:store_code`` — the generator's production input is a
    ``public.stores`` export keyed that way (the same shape as the nightly
    sweep's stores.csv). The mapping query below matches ``c.code || ':' ||
    s.code``; a key with no matching store is silently skipped.

    Widened stores are geocoded-only (``s.earth_point IS NOT NULL``), the
    same rule the #1280 product-detail nearby fallback states explicitly:
    coordinate-less stores stay covered by the town/store_town mappings on
    the town-scoped routes. Candidates exclude the town's own scope stores
    and honour the request's chain filter — applied IN SQL before ordering
    and the cap (Luna FIX PR #371), so adjacent stores of other chains
    cannot fill NEARBY_STORE_CEILING and push the requested chain's stores
    out; the Python chain check is kept as a belt-and-braces guard. The
    list is distance-ordered and capped at NEARBY_STORE_CEILING, exactly
    like the radius candidates.
    """
    muni = _municipality_key(scope.town.get("municipality"))
    if muni is None:
        return []
    try:
        store_keys = osm_municipality.adjacent_store_keys(muni)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        # FileNotFoundError (absent artifact) is an OSError; JSONDecodeError
        # (malformed) a ValueError. Fail-open: log and keep today's behaviour.
        _log.warning(
            "OSM municipality artifact unusable (%s); #313 nearby widening "
            "skipped for municipality %r",
            exc,
            muni,
        )
        return []
    if not store_keys:
        return []
    lat = scope.town.get("lat")
    lon = scope.town.get("lon")
    if lat is None or lon is None:
        return []
    rows = await _v2db().fetch(
        """
        SELECT s.id AS store_id,
               earth_distance(s.earth_point, ll_to_earth($2, $3)) AS distance_m,
               COALESCE(NULLIF(s.city, ''), mapped.name) AS town_name,
               c.code AS chain_code,
               s.code AS store_code,
               s.address,
               s.type AS store_type,
               TRUE AS nearby,
               TRUE AS outside_town_scope
        FROM public.stores s
        JOIN public.chains c ON c.id = s.chain_id
        LEFT JOIN LATERAL (
            SELECT t.name
            FROM cjena."store_town" st
            JOIN cjena.towns t ON t.slug = st.town_slug
            WHERE st.chain_code = c.code
              AND st.store_code = s.code
              AND NULLIF(s.city, '') IS NULL
            ORDER BY st.store_key
            LIMIT 1
        ) mapped ON TRUE
        WHERE c.code || ':' || s.code = ANY($1::text[])
          AND s.earth_point IS NOT NULL
          -- Luna FIX (PR #371): the chain filter is applied IN SQL, before
          -- ORDER BY and the NEARBY_STORE_CEILING cap, so adjacent stores
          -- of OTHER chains cannot fill the ceiling and push the requested
          -- chain's stores out before any filtering (same optional-filter
          -- form as _radius_widen_stores, #607).
          AND ($4::text[] IS NULL OR c.code = ANY($4::text[]))
        ORDER BY distance_m, s.id
        """,
        sorted(store_keys),
        _f(lat),
        _f(lon),
        scope.chain_codes,
    )
    # Belt-and-braces guard: the SQL above filters by chain too (Luna FIX
    # PR #371); this stays so the contract holds even if that filter is
    # ever dropped, and it also excludes the town's own scope stores.
    out = [
        dict(row)
        for row in rows
        if row["store_id"] not in scope.stores
        and (scope.chain_codes is None or row["chain_code"] in scope.chain_codes)
    ]
    out.sort(key=lambda row: (row["distance_m"], row["store_id"]))
    return out[:NEARBY_STORE_CEILING]


async def _nearby_offer_stores(
    town: dict[str, Any], chain_codes: list[str] | None
) -> list[dict[str, Any]]:
    if town.get("lat") is None or town.get("lon") is None:
        return []
    db = _v2db()
    cache_key = f"nearby-offer-stores:{town['id']}"
    candidates = _lookup_cache.get(cache_key, db)
    if candidates is None:
        candidates = await _fetch_nearby_offer_stores(db, town)
        _lookup_cache.put(cache_key, db, candidates)
    return [
        row
        for row in candidates
        if chain_codes is None or row["chain_code"] in chain_codes
    ]


async def _fetch_nearby_offer_stores(
    db: Any, town: dict[str, Any]
) -> list[dict[str, Any]]:
    rows = await db.fetch(
        """
        WITH nearby AS (
            SELECT s.id AS store_id,
                   earth_distance(s.earth_point, ll_to_earth($2, $3)) AS distance_m,
                   COALESCE(NULLIF(s.city, ''), mapped.name) AS town_name
            FROM public.stores s
            LEFT JOIN LATERAL (
                SELECT t.name
                FROM cjena."store_town" st
                JOIN cjena.towns t ON t.slug = st.town_slug
                JOIN public.chains c ON c.code = st.chain_code
                WHERE c.id = s.chain_id AND st.store_code = s.code
                  AND NULLIF(s.city, '') IS NULL
                ORDER BY st.store_key
                LIMIT 1
            ) mapped ON TRUE
            WHERE s.earth_point && earth_box(ll_to_earth($2, $3), $1)
              AND earth_distance(s.earth_point, ll_to_earth($2, $3)) <= $1
            UNION ALL
            SELECT s.id, centroid.distance_m, centroid.name
            FROM (
                SELECT slug, name,
                       earth_distance(ll_to_earth(lat, lon), ll_to_earth($2, $3)) AS distance_m
                FROM cjena.towns
                WHERE ll_to_earth(lat, lon) && earth_box(ll_to_earth($2, $3), $1)
                  AND earth_distance(ll_to_earth(lat, lon), ll_to_earth($2, $3)) <= $1
            ) centroid
            JOIN cjena."store_town" st ON st.town_slug = centroid.slug
            JOIN public.chains c ON c.code = st.chain_code
            JOIN public.stores s ON s.chain_id = c.id AND s.code = st.store_code
            WHERE s.earth_point IS NULL
        )
        SELECT * FROM (
            SELECT DISTINCT ON (n.store_id) n.store_id, n.distance_m, n.town_name,
                   c.code AS chain_code, s.code AS store_code, s.address,
                   s.type AS store_type, TRUE AS nearby, TRUE AS outside_town_scope
            FROM nearby n
            JOIN public.stores s ON s.id = n.store_id
            JOIN public.chains c ON c.id = s.chain_id
            ORDER BY n.store_id, n.distance_m, n.town_name
        ) ranked
        -- cjena-crawler#272: return the candidate pool nearest-first so the
        -- price-resolution batching in _nearby_prices_for_missing walks branches
        -- in distance order. The 200-store ceiling is deliberately NOT applied
        -- here: chain filtering and same-town scope exclusion happen downstream,
        -- so capping this raw set would both dilute the out-of-scope candidate
        -- pool and change the cached `nearby-offer-stores:` payload (which the
        -- issue requires stay unchanged). The ceiling is enforced on the
        -- out-of-scope, chain-filtered candidate set instead.
        ORDER BY distance_m, store_id
        """,
        NEARBY_OFFER_RADIUS_M,
        _f(town["lat"]),
        _f(town["lon"]),
    )
    return [dict(row) for row in rows]


async def _product_store_scope(
    town_slug: str,
    chain_codes: list[str] | None,
    store_meta: dict[str, Any],
) -> _TownOfferScope:
    store_meta.update(store_source="store_town", radius_km=None, radius_widened=False)
    town = await _resolve_town_with_mapping(town_slug)
    if town is None:
        raise HTTPException(status_code=404, detail=f"Town '{town_slug}' not found")
    rows = await _town_store_rows(town["id"])
    if not rows and not town.get("town_has_mapping"):
        # Preserve the storeless-town 15/30 km rings from cjena-hr#607.
        rows, radius_km, radius_widened = await _radius_widen_stores(town, chain_codes)
        if rows:
            rows = [dict(row, nearby=True) for row in rows]
            store_meta.update(
                store_source="town_radius",
                radius_km=radius_km,
                radius_widened=radius_widened,
            )
    return _TownOfferScope(town, {row["store_id"]: row for row in rows}, chain_codes)


def _nearby_row_rank(
    stores: dict[int, dict[str, Any]], row: dict[str, Any]
) -> tuple[Any, ...]:
    """The #272 price-selection rule: distance first, then price, then ids.

    Shared by the batched scan (:func:`_scan_missing_price_batches`) and the
    radius/widened merge (Luna FIX, PR #371 round 5), so the merged candidate
    sets are ranked under the SAME existing rule — no ranking semantics
    change.
    """
    return (
        stores[row["store_id"]]["distance_m"],
        row["eff_price"],
        row["store_id"],
        row["chain_product_id"],
    )


def _nearby_merge_rank(
    stores: dict[int, dict[str, Any]], row: dict[str, Any]
) -> tuple[Any, ...]:
    """The endpoint's price-selection rule for the radius/widened MERGE.

    Luna FIX (PR #371, round 6, finding 1): the merge of the radius and the
    municipality-widened hits must select the CHEAPER price — the endpoint's
    price-selection rule (cjena-crawler#36 ``_cheapest_price_rows`` ranks by
    ``eff_price``) — NOT the #272 distance-first scan order that
    :func:`_nearby_row_rank` uses. A farther adjacent store with a lower
    price must win over a nearer radius store with a higher price. Ties on
    price fall back to the existing #272 order (distance, then ids) so the
    result stays deterministic. ``_nearby_row_rank`` is left as-is (it still
    drives the per-batch scan); this rule is only used for the merge.
    """
    return (
        row["eff_price"],
        stores[row["store_id"]]["distance_m"],
        row["store_id"],
        row["chain_product_id"],
    )


async def _scan_missing_price_batches(
    candidates: list[dict[str, Any]],
    pending: list[Any],
    key_by_listing: dict[int, Any],
    date: dt.date,
    include_unavailable: bool,
    stores: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    """The nearest-first batching price scan (cjena-crawler#272).

    Extracted verbatim from ``_nearby_prices_for_missing`` so the #313
    municipality widening can run the SAME scan on a second candidate set.
    Batches are walked in order and a listing stops being queried once its
    EAN has an offer somewhere (stop-when-resolved). ``stores`` maps every
    candidate store_id to its row — ``rank`` reads ``distance_m`` from it,
    so callers must register any candidate they pass in here.
    """
    latest_row = _LATEST_LISTING_STORE_SQL.format(
        listing_id="listing.id", store_id="store.id", date="$2"
    )
    eff = _EFF.format(a="p")

    def rank(row: dict[str, Any]) -> tuple[Any, ...]:
        return _nearby_row_rank(stores, row)

    # Pick a concrete branch per item. Within that branch the cheapest listing
    # wins, with stable IDs breaking ties. Batches are walked nearest-first and
    # a listing stops being queried once its EAN has an offer somewhere, so a
    # dense town is never scanned past the branch that first fills the gap
    # (cjena-crawler#272: stop-when-resolved, hard ceiling NEARBY_STORE_CEILING).
    nearest: dict[Any, dict[str, Any]] = {}
    resolved: set[Any] = set()
    for start in range(0, len(candidates), NEARBY_STORE_BATCH_SIZE):
        if not pending:
            break
        batch = candidates[start : start + NEARBY_STORE_BATCH_SIZE]
        batch_store_ids = [row["store_id"] for row in batch]
        rows = await _v2db().fetch(
            f"""
            SELECT p.chain_product_id, p.store_id, p.price_date, {eff} AS eff_price,
                   p.regular_price, p.special_price, p.unit_price,
                   p.anchor_price, p.anchor_price_date, p.special_sale_type, p.best_price_30
            FROM public.chain_products listing
            JOIN public.stores store ON store.chain_id = listing.chain_id
            CROSS JOIN LATERAL ({latest_row}) p
            WHERE listing.id = ANY($1::int[]) AND store.id = ANY($3::int[])
              AND ($4::bool OR p.available IS DISTINCT FROM FALSE)
              AND {eff} IS NOT NULL
            """,
            pending,
            date,
            batch_store_ids,
            include_unavailable,
        )
        for row in rows:
            key = key_by_listing[row["chain_product_id"]]
            current = nearest.get(key)
            if current is None or rank(row) < rank(current):
                nearest[key] = dict(row)
            resolved.add(key)
        pending = [cid for cid in pending if key_by_listing[cid] not in resolved]
    return list(nearest.values())


async def _nearby_prices_for_missing(
    scope: _TownOfferScope,
    key_by_listing: dict[int, Any],
    latest: list[dict[str, Any]],
    date: dt.date,
    include_unavailable: bool,
) -> list[dict[str, Any]]:
    priced = {
        key_by_listing.get(row["chain_product_id"])
        for row in latest
        if row["eff_price"] is not None
    }
    missing = [cid for cid, key in key_by_listing.items() if key not in priced]
    if not missing:
        return []
    stores = await scope.nearby_stores()
    # Distance-ordered candidate branches outside the town's own scope, hard-
    # capped at NEARBY_STORE_CEILING (cjena-crawler#272). The cap is applied
    # HERE — after the chain filter and same-town scope exclusion — so it counts
    # the candidate stores actually scanned for prices, not the raw nearby set.
    # The sort is a defensive guarantee that batching is distance-ordered
    # regardless of the row order _nearby_offer_stores returned.
    candidates = sorted(
        (row for row in stores.values() if row["store_id"] not in scope.stores),
        key=lambda row: (row["distance_m"], row["store_id"]),
    )[:NEARBY_STORE_CEILING]
    nearest = await _scan_missing_price_batches(
        candidates, list(missing), key_by_listing, date, include_unavailable, stores
    )
    # cjena-crawler#313 part 2 (Luna FIX, PR #371): ALSO consider stores in
    # polygon-adjacent municipalities. Additive and fail-open. The widened
    # candidates are scanned for the SAME requested listings as the radius
    # scan (Luna FIX round 5: a product that already carries a radius offer
    # must still be compared against adjacent-municipality prices, so a
    # better nearby price is not missed). The two result sets are merged
    # under the endpoint's price-selection rule (:func:`_nearby_merge_rank`,
    # cheapest price wins — Luna FIX round 6, finding 1), so a farther
    # adjacent store with a lower price is not kept behind a nearer, more
    # expensive radius offer. Widened stores already in the radius cache are
    # dropped before registration/scanning (Luna FIX round 6, finding 2) so
    # no store is scanned twice. When the artifact is absent/unreadable/
    # malformed the widened list is empty and this is today's behaviour
    # exactly (no regression — pinned by tests/test_osm_wiring_313.py).
    widened = await _municipality_widened_candidates(scope)
    # Luna FIX (PR #371, second verdict): filter the widened rows by the
    # town's own scope stores and the request's chain codes BEFORE they
    # are registered in the nearby cache or handed to the price scan.
    # The nearby-cache registration must not admit rows the price scan
    # would use: if the DB returns other-chain rows (the in-SQL chain
    # filter ignored, or the candidate guard regressed), an other-chain
    # (or town-scope) row could otherwise supply a wrong chain's price.
    # Same filter the radius path applies to its candidates. Luna FIX round
    # 6, finding 2: ALSO drop rows whose store_id is already in the radius
    # cache (`stores`) — otherwise such a store is registered twice and
    # scanned twice, duplicating/distorting the candidate set.
    widened = [
        row
        for row in widened
        if row["store_id"] not in scope.stores
        and row["store_id"] not in stores
        and (scope.chain_codes is None or row["chain_code"] in scope.chain_codes)
    ]
    if widened:
        # Register the widened stores in the scope's nearby cache (the
        # same dict object `stores` references) so callers reading
        # scope.nearby — _build_products_response's locations, GET
        # /basket/'s store_rows.extend, basket_lines._nearby_line_prices
        # — resolve them exactly like radius-nearby stores.
        for row in widened:
            stores[row["store_id"]] = row
        widened_hits = await _scan_missing_price_batches(
            widened,
            list(missing),
            key_by_listing,
            date,
            include_unavailable,
            stores,
        )
        if widened_hits:
            # Merge under the endpoint's price-selection rule
            # (:func:`_nearby_merge_rank`): per EAN key the CHEAPER row wins
            # (Luna FIX round 6, finding 1 — distance is only a tie-break),
            # so a farther adjacent store with a lower price replaces a
            # nearer, more expensive radius offer.
            best: dict[Any, dict[str, Any]] = {}
            for row in nearest + widened_hits:
                key = key_by_listing[row["chain_product_id"]]
                current = best.get(key)
                if current is None or (
                    _nearby_merge_rank(stores, row)
                    < _nearby_merge_rank(stores, current)
                ):
                    best[key] = row
            nearest = list(best.values())
    return nearest


async def _build_products_response(
    product_ids: list[int],
    date: dt.date,
    town_slug: str | None,
    chain_codes: list[str] | None,
    include_unavailable: bool = False,
    with_akcija: bool = False,
    store_meta: dict[str, Any] | None = None,
    *,
    store_ids: list[int] | None = None,
    listing_filter: ListingRules | None = None,
    relevance: dict[int, int] | None = None,
    scope: _TownOfferScope | None = None,
    search_offer_identity: bool = False,
    search_store_id: int | None = None,
    search_chain_id: int | None = None,
) -> list[dict[str, Any]]:
    """Assemble product payloads with per-chain town-scoped prices.

    `with_akcija` (cjena-hr #104): additionally fetch the product's own
    history in the 30-day window before `date` and attach the per-chain
    fake-discount verdict (row key `akcija`). Off for search/list.

    `store_meta` (cjena-hr#607): optional out-dict filled with the
    provenance of the town's price scope — `store_source`
    ("store_town"|"town_radius"), `radius_km`, `radius_widened`. Search
    passes the store IDs it already resolved for candidate eligibility.
    """
    if not product_ids:
        return []
    scoped_search = store_ids is not None
    if town_slug is not None and store_ids is None:
        scope = await _product_store_scope(
            town_slug, chain_codes, store_meta if store_meta is not None else {}
        )
        store_ids = list(scope.stores)

    chain_ids = [search_chain_id] if search_chain_id is not None else None
    if chain_codes is not None and chain_ids is None:
        rows = await _v2db().fetch(
            "SELECT id FROM public.chains WHERE code = ANY($1::text[])", chain_codes
        )
        chain_ids = [r["id"] for r in rows]

    products = await _v2db().fetch(
        """
        SELECT id, ean, brand, name, quantity, unit,
               to_jsonb(products)->>'display_name' AS display_name
        FROM public.products WHERE id = ANY($1::int[])
        """,
        product_ids,
    )
    products = [dict(p) for p in products]
    cp_rows = await _v2db().fetch(
        """
        SELECT id, chain_id, product_id, code, name, brand, category, unit, quantity
        FROM public.chain_products
        WHERE product_id = ANY($1::int[])
          AND ($2::int[] IS NULL OR chain_id = ANY($2::int[]))
        """,
        product_ids,
        chain_ids,
    )
    cp_rows = [
        dict(row)
        for row in cp_rows
        if listing_filter is None
        or listing_filter.accepts(row["name"], row.get("category"))
    ]
    price_args = {"validate_store_chain": True} if search_offer_identity else {}
    latest = await _latest_prices(
        [cp["id"] for cp in cp_rows], date, store_ids, include_unavailable, **price_args
    )
    locations = scope.stores if scope is not None else None
    if scope is not None and search_store_id is None:
        ean_by_id = {p["id"]: global_ean_key(p["ean"]) or p["id"] for p in products}
        nearby_prices = await _nearby_prices_for_missing(
            scope,
            {row["id"]: ean_by_id[row["product_id"]] for row in cp_rows},
            latest,
            date,
            include_unavailable,
        )
        if nearby_prices:
            # Drop unpriced local rows for products now carrying a nearby offer.
            nearby_listing_ids = {row["chain_product_id"] for row in nearby_prices}
            nearby_items = {
                ean_by_id[cp["product_id"]]
                for cp in cp_rows
                if cp["id"] in nearby_listing_ids
            }
            unpriced_listings = {
                cp["id"]
                for cp in cp_rows
                if ean_by_id[cp["product_id"]] in nearby_items
            }
            latest = [
                row
                for row in latest
                if row["chain_product_id"] not in unpriced_listings
            ]
            latest.extend(nearby_prices)
            locations = (scope.nearby or {}) | scope.stores
            if store_ids is not None:
                store_ids = store_ids + [row["store_id"] for row in nearby_prices]
    history_by_cp: dict[int, list[tuple[int | None, HistoryRow]]] | None = None
    if with_akcija:
        history_by_cp = {}
        hist_rows = await _v2db().fetch(
            _HISTORY_PRICES_SQL.format(eff=_EFF.format(a="p")),
            [cp["id"] for cp in cp_rows],
            date - dt.timedelta(days=2 * HISTORY_WINDOW_DAYS),
            date,
            store_ids,
            include_unavailable,
        )
        for r in hist_rows:
            # #38 (F07): keep the store attribution — the verdict must be
            # built on the claimed branch's OWN history. Synthetic rows
            # without store_id (tests) attribute as None and are kept.
            history_by_cp.setdefault(r["chain_product_id"], []).append(
                (
                    r.get("store_id"),
                    HistoryRow(price_date=r["price_date"], price=r["eff_price"]),
                )
            )
    chain_id_to_code = await _chain_id_to_code()

    return _assemble_products(
        product_ids,
        products,
        cp_rows,
        latest,
        chain_id_to_code,
        scoped_search=scoped_search,
        listing_filter=listing_filter,
        relevance=relevance,
        history_by_cp=history_by_cp,
        locations=locations,
        search_offer_identity=search_offer_identity,
        search_store_id=search_store_id,
    )


def _assemble_products(
    product_ids: list[int],
    products: list[dict[str, Any]],
    cp_rows: list[dict[str, Any]],
    latest: list[dict[str, Any]],
    chain_id_to_code: dict[int, str],
    *,
    scoped_search: bool,
    listing_filter: ListingRules | None,
    relevance: dict[int, int] | None,
    history_by_cp: dict[int, list[tuple[int | None, HistoryRow]]] | None = None,
    locations: dict[int, dict[str, Any]] | None = None,
    search_offer_identity: bool = False,
    search_store_id: int | None = None,
) -> list[dict[str, Any]]:
    listings_by_product: dict[int, list[dict[str, Any]]] = {}
    for cp in cp_rows:
        listings_by_product.setdefault(cp["product_id"], []).append(cp)
    product_id_by_listing = {cp["id"]: cp["product_id"] for cp in cp_rows}
    latest_by_product: dict[int, list[dict[str, Any]]] = {}
    for row in latest:
        pid = product_id_by_listing.get(row["chain_product_id"])
        if pid is not None:
            latest_by_product.setdefault(pid, []).append(row)

    product_by_id = {p["id"]: p for p in products}
    groups: dict[tuple[str | int, str], list[int]] = {}
    for pid in dict.fromkeys(product_ids):  # preserve candidate order
        product = product_by_id.get(pid)
        cps = listings_by_product.get(pid)
        if product is None or not cps:
            continue
        ean = global_ean_key(product["ean"])
        key = ("ean", ean) if ean else min((cp["chain_id"], cp["code"]) for cp in cps)
        groups.setdefault(key, []).append(pid)

    out: list[dict[str, Any]] = []
    for pids in groups.values():
        product = product_by_id[pids[0]]
        cps = [cp for pid in pids for cp in listings_by_product[pid]]
        prices = [row for pid in pids for row in latest_by_product.get(pid, ())]
        grouped = _aggregate_chains(
            cps,
            prices,
            chain_id_to_code,
            history_by_cp,
            product_name=product["name"],
            locations=locations,
            search_offer_identity=search_offer_identity,
            search_store_id=search_store_id,
        )
        chains_rows = [row for code in sorted(grouped) for row in grouped[code]]
        payload = _product_payload(product, chains_rows)
        if locations is not None:
            payload["has_town_offer"] = any(
                row["eff_price"] is not None
                and not locations.get(row["store_id"], {}).get("nearby")
                for row in prices
            )

        if relevance is not None:
            payload["_search_tier"] = max(relevance.get(pid, 0) for pid in pids)
            if locations is not None and prices:
                payload["_outside_town_scope"] = all(
                    locations.get(row["store_id"], {}).get("outside_town_scope")
                    for row in prices
                )
        raw_name = payload["name"]
        if not raw_name or (
            listing_filter is not None and not listing_filter.accepts(raw_name, None)
        ):
            # Prefer town offer names in scoped searches. Use the minimum
            # so the fallback and accessory ranking stay deterministic (#218).
            names = (
                [ch["name"] for ch in chains_rows if ch["name"]]
                if scoped_search
                else []
            )
            raw_name = min(
                names or [cp["name"] for cp in cps if cp.get("name")], default=None
            )
        stored_display_name = next(
            (name for pid in pids if (name := product_by_id[pid].get("display_name"))),
            None,
        )
        display_name = stored_display_name or _case_annotated_name(
            raw_name, chains_rows
        )
        payload.update(name=display_name, display_name=display_name, raw_name=raw_name)
        # Keep the legacy product-level quantity and unit on the same
        # retail offer. Consumers can use each chain's record directly.
        canonical_rows = [row for row in chains_rows if row["canonical_pack"]]
        if canonical_rows:
            row = min(
                canonical_rows,
                key=lambda row: (
                    row["wholesale_case"],
                    row["min_price"] is None,
                    row["min_price"] or 0,
                    row["chain"],
                ),
            )
            payload["base_quantity"] = row["base_quantity"]
            payload["unit"] = row["unit"]
        out.append(payload)
    return out


# Minimum non-whitespace characters for /v2/search/ (issue #56, search-perf,
# 2026-12-06). Measured on cjena_api_test (155,588 chain_products rows):
# pg_trgm produces no trigram for patterns < 3 chars, so the GIN trigram
# index degenerates to returning 100% of the table — a 1-char substring query
# took 1,596 ms as cjena_ro (index scan rows=155588) vs 15 ms for 3+ chars.
# Measured while cjena_ro's statement_timeout was 2 s (one request consumed
# 80% of that budget). The role still carries statement_timeout=30 s at
# role level, but the pool's server_settings (service/db/ro.py) override it
# per connection to V2_STATEMENT_TIMEOUT_MS (default 2000 ms), so the
# EFFECTIVE timeout is 2 s — a degenerate pattern can hold a pool connection
# for the full budget. The
# floor converts the degenerate case into an instant 422 before any DB work.
# Query(min_length=1) is unchanged: the whitespace-only case keeps the legacy
# empty-200 behaviour below.
_MIN_SEARCH_CHARS = 3

# Compare canonical prices before applying the caller's limit. The wide
# candidate window keeps price assembly bounded by the largest search page.
_CATEGORY_CANDIDATE_LIMIT = 100


# --------------------------------------------------------------------------
# Town-scoped results are sorted after price assembly so accessory, recency
# and price ordering can use the offers actually returned to the caller.
# Candidate eligibility and the match limit are applied separately in SQL.
# --------------------------------------------------------------------------

# Accessory-marker demotion — the BEST-EFFORT part of #128, applied inside
# the tier key above (only when town is given). Names that are clearly not
# the queried product class (e.g. "VRČ ZA MLIJEKO", a milk jug, matching
# q=mlijeko) sink to the bottom of their tier. The mechanism is a small
# list of generic accessory/container markers matched as WHOLE WORDS on the
# diacritic-folded, lowercased display name — no product names are
# hardcoded, the list is data-driven and extensible. Markers are stored
# unaccented to match the fold ("vrč" -> "vrc").
#
# Query-aware guard (cjena-hr #218 finding 1): a marker word that appears in
# the QUERY itself is part of the searched phrase, not an accessory signal.
# q="ulje za kosu" ("oil for hair") must not demote the exact match
# "ULJE ZA KOSU ..." on its own "za" — measured live 2026-12-07 against
# :8123 town=rijeka: the clip "KOPČA SREDNJA" (no marker word in its name)
# outsold the exact-match oils at rank 1 because every oil name carries the
# query's own "za". So markers present in the folded query are EXCLUDED from
# the demotion check; the remaining markers ("vrc", "pokrov", "filter" for
# that query) still apply. Tradeoff (documented, kept from #128): a
# legitimate product named "<query> za <x>" (e.g. "MLIJEKO ZA DJECU" for
# q=mlijeko, whose query carries no marker) is still demoted — it ranks
# below every non-demoted result, above nothing it does not sink past.
#
# Decoration/accessory markers (cjena-hr #803, S2): measured live 2026-12-08
# on the :3210 demo, q=jaja&town=pazin ranked the only PRICED "jaja" items
# — egg-decoration stickers ("DEKOR. NALJEPNICE ..."), a coloured-egg set
# ("JAJA SET U BOJI") and egg dye ("BOJA ZA JAJA") — above the real table
# eggs, which exist in the catalogue but are unpriced in Pazin; q=kruh in
# Umag (#802, same class) ranked "NOŽ ZA KRUH" above unpriced bread. The
# #128 marker list ("za", "vrc", "pokrov", "filter") did not cover these
# decoration/accessory words, so the priced tier promoted them. The added
# markers are the accessory/decoration words observed in those cases; the
# same words already exclude basket staple matches (service/basket_lines.py
# _STAPLE_EXCLUSIONS["jaja"] lists dekor/naljepnice/boja/set), so search
# now agrees with the basket path. Whole-word matching + the query-aware
# guard above keep q="boja"/q="set"/q="noz" searches undemoted.
_ACCESSORY_MARKER_WORDS: tuple[str, ...] = (
    "za",
    "vrc",
    "pokrov",
    "filter",
    # decoration / dye / coloured-egg accessories (#803)
    "dekor",
    "boja",
    # kitchen accessories observed in #802/#803 (bread knife, basket, box)
    "noz",
    "kosara",
    "korpa",
    "kutija",
    # multipack/decoration sets ("JAJA SET U BOJI", "DEKOR. SET JAJA");
    # measured against the 10 GOAL F3 staples in cjena_api_test: every
    # "<staple> + set" hit is an accessory/decor set or a table set, never
    # a plain multipack of the staple itself.
    "set",
)
# The matching regexes are built by _marker_regex() below (one per distinct
# query-marker exclusion set); no user input is interpolated.
# Small memo for the query-guarded regexes: key = tuple of marker words
# excluded because the query itself contains them. Bounded (one entry per
# distinct query-marker subset seen; queries are short, the subset space is
# tiny); no user input reaches the pattern (markers are a constant list).
_MARKER_REGEX_CACHE: dict[tuple[str, ...], re.Pattern[str] | None] = {}


def _marker_regex(excluded: tuple[str, ...]) -> re.Pattern[str] | None:
    """Whole-word marker regex with `excluded` markers removed, or None when
    no markers remain (every marker is part of the query)."""
    if excluded not in _MARKER_REGEX_CACHE:
        markers = [m for m in _ACCESSORY_MARKER_WORDS if m not in excluded]
        _MARKER_REGEX_CACHE[excluded] = (
            re.compile(r"\b(" + "|".join(markers) + r")\b") if markers else None
        )
    return _MARKER_REGEX_CACHE[excluded]


def _staple_variant_marker(query: str, patterns: list[str]) -> str | None:
    """Find a marker that can describe a legitimate single-word staple variant."""
    if len(patterns) != 1:
        return None

    term = patterns[0].replace(r"\m", r"\b").replace(r"\M", r"\b")
    if re.fullmatch(term, "kava"):
        return "filter"
    if is_milk_query(query) or re.fullmatch(term, "ulje"):
        return "za"
    return None


def _query_marker_regex(query: str) -> re.Pattern[str] | None:
    words = _fold_diacritics(query).split()
    excluded = tuple(marker for marker in _ACCESSORY_MARKER_WORDS if marker in words)
    patterns = word_patterns(query)
    marker = _staple_variant_marker(query, patterns)
    if marker == "filter":
        # Filter coffee is a staple. "Za" still catches coffee filters.
        return _marker_regex((*excluded, "filter"))
    if marker != "za":
        return _marker_regex(excluded)

    # "Za" before the staple signals an accessory, as in "filter za ulje".
    term = patterns[0].replace(r"\m", r"\b").replace(r"\M", r"\b")
    other_markers = _marker_regex((*excluded, "za"))
    pattern = rf"\bza\s+{term}"
    if other_markers is not None:
        pattern += f"|{other_markers.pattern}"
    return re.compile(pattern)


def _fold_diacritics(s: str) -> str:
    """NFD-strip combining marks + lowercase — mirrors the DB's
    lower(immutable_unaccent(name)) fold so marker matching agrees with the
    trigram match's normalisation."""
    decomposed = unicodedata.normalize("NFD", s)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def _payload_priced_in_town(payload: dict[str, Any]) -> bool:
    """True when at least one chain row carries a price. The chain rows of
    a town-scoped response ARE the town's prices (store-scoped inside
    _build_products_response), so this is exactly "priced in that town"."""
    return any(ch.get("min_price") is not None for ch in payload.get("chains", []))


def _payload_accessory_demoted(
    payload: dict[str, Any], query: str | None = None
) -> bool:
    """True when the display name contains an accessory marker word.

    Query-aware guard (cjena-hr #218 finding 1): marker words present in the
    query itself are excluded from the check — they are part of the searched
    phrase, not an accessory signal. `query=None` keeps the full marker list
    (the pre-#218 behaviour, used by the unit tests)."""
    name = payload.get("raw_name", payload.get("name"))
    if not name:
        return False
    if query:
        folded_query = _fold_diacritics(query)
        if (folded_query == "mljeko" or is_milk_query(query)) and (
            _MILK_COSMETIC_RE.search(_fold_diacritics(str(name)))
        ):
            return True
        # cjena-hr #1150: seasonal egg decorations are not edible-grocery
        # candidates. Query-scoped (egg query, not a decoration-seeking
        # query) prefix-stem check; mirrors the milk-cosmetic branch above
        # and is reached by BOTH the search tiering and the basket-lines
        # F3 guard (service/basket_lines.py::_passes_accessory_guard).
        if (
            _EGG_QUERY_RE.search(folded_query)
            and not _EGG_DECOR_QUERY_RE.search(folded_query)
            and _EGG_DECORATION_RE.search(_fold_diacritics(str(name)))
        ):
            return True
    pattern = _query_marker_regex(query) if query else _marker_regex(())
    if pattern is None:
        return False
    return pattern.search(_fold_diacritics(str(name))) is not None


def _payload_min_price(payload: dict[str, Any]) -> float | None:
    """Cheapest chain-level price the payload carries (town-scoped prices
    when town was given); None when it carries no price at all."""
    prices = [
        ch["min_price"]
        for ch in payload.get("chains", [])
        if ch.get("min_price") is not None
    ]
    return min(prices) if prices else None


# --------------------------------------------------------------------------
# Recency factor (cjena-hr #833, S3): town-scoped search ranked stale prices
# above fresh ones of the same product. Measured live 2026-12-08 on the demo
# (Pag, q=mlijeko&town=pag): #1 SNIŽENO MLIJEKO 0,13 € (price_date
# 2026-10-31, 5+ weeks old) and #2 MLIJEKO 0,2 ZB 0,66 € (2026-10-31)
# outranked #3 MEGA 0,71 € (2026-12-06) — within a name-match tier the
# ordering is price ascending, recency-blind — while the page banner claimed
# "Podaci od 06.12.2026.".
#
# Fix (additive, post-sort only — the #128 shape): within the priced-in-town
# tier, a row whose freshest priced price_date is more than
# _RECENCY_FRESH_WINDOW_DAYS days older than the newest priced price_date
# observed in the result set demotes below the fresher same-tier rows; the
# price order is preserved inside each freshness group. The reference date
# comes from the response itself, so the change adds NO DB round-trips (the
# #128 criterion-4 property holds), and a town whose prices are uniformly
# old keeps its pre-#833 ordering (every row is fresh relative to the newest
# observed date). A priced row without a price_date (impossible in the
# production schema — prices.price_date is NOT NULL — but possible in
# synthetic payloads) is NOT demoted: the issue demotes rows with a provable
# age over the window, and an unprovable age is not stale.
#
# Key order keeps the existing signals on top: the tier (#128) and the
# accessory demotion (#128/#218) still win over recency; recency only groups
# within them.
# --------------------------------------------------------------------------
_RECENCY_FRESH_WINDOW_DAYS = 14


def _payload_freshest_price_date(payload: dict[str, Any]) -> dt.date | None:
    """The newest price_date the payload carries among its PRICED chain
    rows — the product's freshest in-town price date. None when the payload
    carries no priced chain row with a date."""
    best: dt.date | None = None
    for ch in payload.get("chains", []):
        if ch.get("min_price") is None:
            continue
        raw = ch.get("price_date")
        if not raw:
            continue
        try:
            d = dt.date.fromisoformat(str(raw))
        except ValueError:
            continue
        if best is None or d > best:
            best = d
    return best


def _payload_recency_stale(
    payload: dict[str, Any], latest_date: dt.date | None
) -> bool:
    """True when the payload's freshest priced price_date is more than
    _RECENCY_FRESH_WINDOW_DAYS days older than `latest_date` (the newest
    priced price_date observed in the result set). False when the payload is
    unpriced, carries no dated priced row, or no reference date exists —
    only a provable age over the window demotes (#833)."""
    if latest_date is None:
        return False
    freshest = _payload_freshest_price_date(payload)
    if freshest is None:
        return False
    return (latest_date - freshest).days > _RECENCY_FRESH_WINDOW_DAYS


def _price_sort_key(
    payload: dict[str, Any], latest_date: dt.date | None
) -> tuple[bool, bool, float]:
    price = _payload_min_price(payload) if _payload_priced_in_town(payload) else None
    return (
        price is None,
        _payload_recency_stale(payload, latest_date),
        price if price is not None else 0.0,
    )


def _apply_town_relevance_tiering(
    products: list[dict[str, Any]], query: str | None = None
) -> list[dict[str, Any]]:
    """Keep relevance ahead of offer availability, freshness and price."""
    # #833 recency reference: the newest priced price_date observed in the
    # result set itself — computed here, no DB round-trip. None when no row
    # carries a dated price -> nothing demotes (pre-#833 ordering).
    latest_date: dt.date | None = None
    for p in products:
        if p.get("_search_tier", 3) < 2 or not _payload_priced_in_town(p):
            continue
        d = _payload_freshest_price_date(p)
        if d is not None and (latest_date is None or d > latest_date):
            latest_date = d
    return sorted(
        products,
        key=lambda p: (
            -p.get("_search_tier", 3),
            _payload_accessory_demoted(p, query),
            *(_price_sort_key(p, latest_date) if p.get("_search_tier", 3) >= 2 else ()),
            p.get("ean") or "",
        ),
    )


async def _search_store_details(store_ids: list[int]) -> dict[int, dict[str, Any]]:
    if not store_ids:
        return {}
    rows = await _v2db().fetch(
        """
        SELECT DISTINCT ON (s.id)
               s.id AS store_id, s.chain_id, c.code AS chain_code,
               s.code AS store_code,
               COALESCE(NULLIF(s.address, ''), s.code) AS store_name,
               COALESCE(t.name, NULLIF(s.city, '')) AS town_name
        FROM public.stores s
        JOIN public.chains c ON c.id = s.chain_id
        LEFT JOIN cjena.store_town st
          ON st.chain_code = c.code AND st.store_code = s.code
        LEFT JOIN cjena.towns t ON t.slug = st.town_slug
        WHERE s.id = ANY($1::int[])
        ORDER BY s.id, st.confidence DESC NULLS LAST, st.store_key
        """,
        store_ids,
    )
    return {row["store_id"]: dict(row) for row in rows}


async def _add_search_store_identity(
    products: list[dict[str, Any]], selected: dict[str, Any] | None
) -> list[dict[str, Any]]:
    store_ids = {
        store_id
        for product in products
        for offer in product.get("chains", ())
        if (store_id := offer.get("_search_price_store_id")) is not None
    }
    details = {selected["store_id"]: selected} if selected is not None else {}
    details.update(await _search_store_details(sorted(store_ids - details.keys())))
    attributed = []
    for product in products:
        for offer in product.get("chains", ()):
            if offer.get("min_price") is None:
                continue
            store_id = offer.pop("_search_price_store_id", None)
            scoped_town = offer.pop("_search_price_store_town", None)
            store = details.get(store_id)
            if (
                store is None
                or store["chain_code"] != offer["chain"]
                or not store.get("store_code")
                or not store.get("store_name")
            ):
                # The product may carry aggregates derived from this offer.
                break
            offer.update(
                store_id=store_id,
                store_key=f"{store['chain_code']}:{store['store_code']}",
                store_name=store["store_name"],
                store_town_name=scoped_town or store["town_name"],
                price_scope="store"
                if selected is not None and store_id == selected["store_id"]
                else "chain",
            )
        else:
            attributed.append(product)
    return attributed


@router.get(
    "/search/",
    summary="Search products by name (public)",
    openapi_extra=_offer_response_schema(
        products={
            "type": "array",
            "items": {"type": "object", "properties": _PRODUCT_OFFER_PROPERTIES},
        }
    ),
)
async def search_products(
    q: str = Query(
        ...,
        min_length=1,
        max_length=200,
        description=f"Search query; at least {_MIN_SEARCH_CHARS} non-whitespace characters (shorter -> 422)",
    ),
    town: str | None = Query(None, description="Town slug; prices scoped to that town"),
    chains: str | None = Query(None, description="Comma-separated chain codes"),
    date: dt.date | None = Query(None, description="Price date, defaults to today"),
    limit: int = Query(20, ge=1, le=100),
    fuzzy: bool = Query(
        True,
        description="Allow trigram suggestions when text matching finds no results or times out",
    ),
    include_unavailable: bool = Query(False),
    store_id: Annotated[
        int | None,
        Query(
            ge=1,
            le=2_147_483_647,
            description="Prefer this branch's own price within the selected scope",
        ),
    ] = None,
    include_store_identity: Annotated[
        bool,
        Query(
            description="Include the branch supplying each search offer's minimum price"
        ),
    ] = False,
) -> dict[str, Any]:
    """Search folded product names, with trigram suggestions as a fallback.

    Town-scoped candidates use the settlement and municipality-seat stores
    first. Nearby offers within 20 km can fill the remaining result slots.
    Town results retain the accessory, recency and price tiers. Standalone tomato searches place fresh produce first.
    """
    if not q.strip():
        return {
            "query": q,
            "town": town,
            "date": (date or dt.date.today()).isoformat(),
            "products": [],
        }
    if len(q.strip()) < _MIN_SEARCH_CHARS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Search query must contain at least {_MIN_SEARCH_CHARS} non-whitespace "
                "characters: the trigram index needs >=3 characters to produce trigrams; "
                "shorter patterns make the index scan the whole table (measured: a 1-char "
                "substring query cost ~1.6 s vs ~15 ms at 3+ chars)."
            ),
        )
    with_store_identity = include_store_identity or store_id is not None
    effective_date = date or dt.date.today()
    chain_codes = _parse_chain_param(chains)
    chain_ids: list[int] | None = None
    if chain_codes is not None:
        rows = await _v2db().fetch(
            "SELECT id FROM public.chains WHERE code = ANY($1::text[])", chain_codes
        )
        chain_ids = [r["id"] for r in rows]
    query = q.strip()
    # #314: resolve query tokens to lemmas through the offline CLASSLA run's
    # lookup table. Cached per process; degrades to the repo's reviewed
    # inflection pairs when the table is absent, so a search never fails on
    # a missing table and keeps the pre-#314 behaviour.
    lemma_lookup = await _lemma_lookup.ensure_loaded(_v2db())
    listing_lemmas = _lemma_lookup.listings_ready()
    intent = category_intent(query) if settings.search_category_intent else None
    rules = intent.rules if intent else listing_rules(query)
    intent_options = {"intent": intent} if intent else {}
    store_meta: dict[str, Any] = {}
    degraded = False
    scope: _TownOfferScope | None = None
    store_ids: list[int] | None = None
    if town is not None:
        try:
            scope = await _product_store_scope(town, chain_codes, store_meta)
            store_ids = list(scope.stores)
        except QueryCanceledError:
            # cjena-hr#1210 (S2): under pool/timeout saturation even the
            # trivial town-slug PK lookup in _product_store_scope can be
            # cancelled by the pool's 2000 ms statement_timeout (prod
            # 2026-12-10 13:57:36: q=kikiriki+maslac&town=djakovo -> 500).
            # Mirror the trigram-step handling below: degrade to an honest
            # empty-but-200 carrying the degraded marker the UI renders as
            # the partial-results notice, instead of letting the
            # cancellation escape as HTTP 500. No retry and no wider
            # (unscoped) search: request volume is unchanged.
            return {
                "query": q,
                "town": town,
                "date": effective_date.isoformat(),
                "products": [],
                "degraded": True,
                **store_meta,
            }
    selected_store = None
    if store_id is not None:
        if store_ids is not None and store_id not in store_ids:
            raise HTTPException(
                status_code=404, detail="Store not found in search scope"
            )
        try:
            selected_store = (await _search_store_details([store_id])).get(store_id)
        except QueryCanceledError:
            return {
                "query": q,
                "town": town,
                "date": effective_date.isoformat(),
                "products": [],
                "degraded": True,
                **store_meta,
            }
        if selected_store is None or (
            chain_codes is not None and selected_store["chain_code"] not in chain_codes
        ):
            raise HTTPException(
                status_code=404, detail="Store not found in search scope"
            )
        chain_codes = [selected_store["chain_code"]]
        chain_ids = [selected_store["chain_id"]]
    fuzzy_match = False
    matched: list[tuple[int, float]] = []
    # Anchored intents require a lexical match.
    relevance: dict[int, int] = {}
    match_modes = (False,)
    if intent is None and fuzzy and not rules.anchor:
        if needs_medicine_fuzzy_filter(query) and not is_medicine_query(query):
            match_modes = (True,)
        else:
            match_modes = (False, True)
    # Price assembled from current town offers breaks relevance ties. Give
    # small staple searches room to compare several equally relevant offers.
    ranked_staple = town is not None and staple_name_patterns(query) is not None
    local_ids: set[int] = set()
    for use_fuzzy in match_modes:
        match_limit = max(limit, 12) if ranked_staple and not use_fuzzy else limit
        if intent is not None:
            match_limit = _CATEGORY_CANDIDATE_LIMIT
        try:
            matched = await _search_matched_product_ids(
                query,
                match_limit,
                chain_ids,
                use_fuzzy,
                store_ids=store_ids,
                price_date=effective_date,
                include_unavailable=include_unavailable,
                relevance=relevance,
                lemma_lookup=lemma_lookup,
                listing_lemmas=listing_lemmas,
                **intent_options,
            )
        except QueryCanceledError:
            degraded = True
            continue
        # A completed fuzzy lookup can recover from a lexical timeout.
        degraded = False
        local_ids = {pid for pid, _ in matched}
        if scope is not None and store_id is None and len(matched) < limit:
            try:
                nearby = await scope.nearby_stores()
                nearby_ids = [sid for sid in nearby if sid not in scope.stores]
                if nearby_ids:
                    matched += await _search_matched_product_ids(
                        query,
                        (match_limit if intent else limit) - len(matched),
                        chain_ids,
                        use_fuzzy,
                        store_ids=nearby_ids,
                        price_date=effective_date,
                        include_unavailable=include_unavailable,
                        exclude_product_ids=list(local_ids),
                        relevance=relevance,
                        lemma_lookup=lemma_lookup,
                        listing_lemmas=listing_lemmas,
                        **intent_options,
                    )
            except QueryCanceledError:
                degraded = True
        if matched:
            fuzzy_match = use_fuzzy
            break

    try:
        products = await _build_products_response(
            [pid for pid, _ in matched],
            effective_date,
            town,
            chain_codes,
            include_unavailable,
            store_ids=store_ids,
            scope=scope,
            listing_filter=rules
            if rules.required_name or rules.excluded_category
            else None,
            relevance=relevance,
            search_offer_identity=with_store_identity,
            search_store_id=store_id,
            search_chain_id=selected_store["chain_id"]
            if selected_store is not None
            else None,
        )
    except QueryCanceledError:
        # cjena-hr#1210 (S2): statement_timeout can cancel the
        # price-assembly pass (_build_products_response -> _latest_prices)
        # under pool saturation (prod 2026-12-10 14:15:31:
        # q=mlijeko&town=zagreb&limit=100 -> 500). Same degradation
        # convention as the trigram step above: an honest degraded 200 with
        # no products (the UI shows the partial-results notice), never an
        # unhandled cancellation escaping as HTTP 500.
        degraded = True
        products = []
    if intent is not None:
        products.sort(
            key=lambda product: (
                product.get("_outside_town_scope", False),
                -product["_search_tier"],
                *intent.price_key(product),
                product["ean"] or "",
            )
        )
        products = products[:limit]
        if intent.variant_requested and products and products[0]["_search_tier"] < 4:
            fuzzy_match = True
    elif town is not None:
        products = _apply_town_relevance_tiering(products, query)
        products.sort(key=lambda product: product.get("_outside_town_scope", False))
        products = products[:limit]
    if with_store_identity:
        try:
            attributed_products = await _add_search_store_identity(
                products, selected_store
            )
        except QueryCanceledError:
            attributed_products = []
        if len(attributed_products) != len(products):
            degraded = True
        products = attributed_products
    for product in products:
        product.pop("_search_tier", None)
        product.pop("_outside_town_scope", None)
    body: dict[str, Any] = {
        "query": q,
        "town": town,
        "date": effective_date.isoformat(),
        "products": products,
    }
    if fuzzy_match and products:
        body["match"] = "fuzzy"
    if degraded:
        # Additive key, present ONLY on a degraded search (cjena-hr#822):
        # normal responses stay byte-identical to the pre-#822 shape.
        body["degraded"] = True
    if not products:
        # #314: spelling suggestions ONLY on the zero-result path — never a
        # silent rewrite, and never consulted when results exist (so real
        # searches pay no dictionary latency). Additive key: a client that
        # does not know it is unaffected; the UI renders "Jeste li mislili"
        # from these candidate strings (labels stay in the web repo).
        spelling = _spelling_suggestions(query)
        if spelling:
            body["suggestions"] = spelling
    if town is not None:
        body.update(store_meta)
    # Additive key (issue #410, CAT-8): grouped cards by (leaf, brand, variant)
    # with pack sizes as chips. Present ONLY when at least one group has 2+
    # members, so single-result responses stay byte-identical; ``products`` is
    # untouched and remains the authoritative pick list (the basket route is not
    # involved).
    groups = group_search_cards(products)
    if groups:
        body["groups"] = groups
    return body


# The web's home grid (cjena-hr #989). A fixed profile bounds the cost of
# this public request and keeps the response aligned with the tile order.
_HOME_STAPLES = ("mlijeko", "kruh", "jaja", "ulje", "šećer", "brašno", "kava", "sol")
_STAPLE_SEARCH_LIMIT = 24


class StapleProduct(BaseModel):
    ean: str
    name: str


class StapleOffer(BaseModel):
    price: float
    date: dt.date
    chainCode: str


class StapleHit(BaseModel):
    product: StapleProduct
    cheapest: StapleOffer


class PricedStapleTile(BaseModel):
    status: Literal["hit"] = "hit"
    hit: StapleHit


class UnpricedStapleTile(BaseModel):
    status: Literal["no-price"] = "no-price"


class StaplesResponse(BaseModel):
    town: str
    tiles: list[PricedStapleTile | UnpricedStapleTile]
    outage: Literal[False] = False


# Select the closest stores within the larger radius once. If the smaller
# ring has stores it takes precedence, just as in _radius_widen_stores.
_STAPLE_SCOPE_SQL = f"""
    WITH settlements AS ({_TOWN_SETTLEMENTS_BY_SLUG})
    SELECT $2::date AS price_date,
           CASE WHEN cardinality(mapped.ids) > 0 OR EXISTS (
               SELECT 1 FROM cjena.store_town st
               WHERE st.town_slug IN (SELECT slug FROM settlements)
           ) THEN mapped.ids ELSE ARRAY(
               SELECT store_id
               FROM (
                   SELECT store_id, meters, min(meters) OVER () AS nearest
                   FROM (
                       SELECT s.id AS store_id,
                              earth_distance(s.earth_point, center.point) AS meters
                       FROM public.stores s
                       JOIN public.chains c ON c.id = s.chain_id
                       WHERE s.earth_point && earth_box(center.point, $4)
                         AND earth_distance(s.earth_point, center.point) <= $4
                       ORDER BY meters, c.code, s.code
                       LIMIT $5
                   ) closest
               ) nearby
               WHERE meters <= $3 OR nearest > $3
           ) END AS store_ids
    FROM cjena.towns t
    CROSS JOIN LATERAL (SELECT ll_to_earth(t.lat, t.lon) AS point) center
    CROSS JOIN LATERAL (
        SELECT ARRAY(
            SELECT DISTINCT store_id FROM cjena.v_store_town
            WHERE town_id IN (SELECT id FROM settlements) AND store_id IS NOT NULL
        ) AS ids
    ) mapped
    WHERE t.slug = $1
"""

_STAPLE_PRODUCT_FIELDS = (
    "id",
    "ean",
    "brand",
    "name",
    "quantity",
    "unit",
    "display_name",
)
_STAPLE_LISTING_FIELDS = (
    "id",
    "chain_id",
    "product_id",
    "code",
    "name",
    "brand",
    "category",
    "unit",
    "quantity",
)
_STAPLE_PRICE_FIELDS = (
    "chain_product_id",
    "store_id",
    "price_date",
    "eff_price",
    "regular_price",
    "special_price",
    "unit_price",
    "anchor_price",
    "anchor_price_date",
    "special_sale_type",
    "best_price_30",
)


# The batch plans with a store array produced by SQL, so PostgreSQL cannot
# estimate its size from a bound parameter. Use the same latest-row probes as
# hydration; a broad scan by date can otherwise read every historical row for
# each candidate before checking availability or moving to the next listing.
# The leading probe skips store lookups for listings that have no price history.
_STAPLE_LATEST_ROW_SQL = _LATEST_LISTING_STORE_SQL.format(
    listing_id="priced_listing.chain_product_id",
    store_id="store.id",
    date="scope.price_date",
)
_STAPLE_PRICE_SCOPE_SQL = f"""
    FROM (
        SELECT chain_product_id FROM public.prices
        WHERE chain_product_id = cp.id
        LIMIT 1
    ) priced_listing
    CROSS JOIN unnest(scope.store_ids) AS store(id)
    CROSS JOIN LATERAL ({_STAPLE_LATEST_ROW_SQL}) p
    WHERE p.available IS DISTINCT FROM FALSE AND {_EFF.format(a="p")} IS NOT NULL
"""


def _staple_candidate_sql(index: int, query: str, args: list[Any]) -> str:
    """One indexed search per term, with a fuzzy lookup only on a lexical miss."""
    modes = []
    for fuzzy in (False, True):
        sql, params = _search_match_sql(
            query,
            _STAPLE_SEARCH_LIMIT,
            None,
            fuzzy,
            price_scope=_STAPLE_PRICE_SCOPE_SQL,
            scoped=True,
            basket_patterns=None,
            ranked=True,
        )
        offset = len(args)
        # Rebind placeholders from the generated SQL, never from bound text.
        sql = re.sub(r"\$(\d+)", lambda match: f"${offset + int(match[1])}", sql)
        args.extend(params)
        modes.append(sql)
    lexical, fuzzy = modes
    return f"""
        SELECT {index} AS tile, match.*
        FROM (SELECT * FROM scope WHERE cardinality(store_ids) > 0) scope
        CROSS JOIN LATERAL (
            WITH lexical AS MATERIALIZED ({lexical})
            SELECT * FROM lexical
            UNION ALL
            SELECT * FROM ({fuzzy}) fallback WHERE NOT EXISTS (SELECT 1 FROM lexical)
        ) match
    """


def _staple_batch_sql(town: str, date: dt.date) -> tuple[str, list[Any]]:
    args: list[Any] = [
        town,
        date,
        PLAN_WIDEN_RADIUS_KM * 1000,
        PLAN_WIDEN_RADIUS_MAX_KM * 1000,
        MAX_STORES_PER_TOWN,
    ]
    candidates = " UNION ALL ".join(
        _staple_candidate_sql(index, query, args)
        for index, query in enumerate(_HOME_STAPLES)
    )
    latest = _scoped_latest_prices_sql(
        "ARRAY(SELECT id FROM listings)", "(SELECT store_ids FROM scope)", "$2", "FALSE"
    )
    sql = f"""
        WITH scope AS MATERIALIZED ({_STAPLE_SCOPE_SQL}),
        matches AS MATERIALIZED ({candidates}),
        matched_ids AS (SELECT DISTINCT product_id FROM matches),
        listings AS MATERIALIZED (
            SELECT cp.*, c.code AS chain_code
            FROM matched_ids m
            JOIN public.chain_products cp ON cp.product_id = m.product_id
            JOIN public.chains c ON c.id = cp.chain_id
        )
        SELECT ARRAY(
            SELECT ROW(tile, product_id, tier)
            FROM matches ORDER BY tile, tier DESC, score DESC, product_id
        ) AS matches, ARRAY(
            SELECT ROW(id, ean, brand, name, quantity, unit, to_jsonb(p)->>'display_name')
            FROM matched_ids m JOIN public.products p ON p.id = m.product_id
        ) AS products, ARRAY(
            SELECT ROW({", ".join(_STAPLE_LISTING_FIELDS)}, chain_code)
            FROM listings
        ) AS listings, ARRAY(
            SELECT ROW({", ".join(_STAPLE_PRICE_FIELDS)}) FROM ({latest}) offers
        ) AS offers
    """
    return sql, args


def _first_priced_staple(
    products: list[dict[str, Any]],
) -> PricedStapleTile | UnpricedStapleTile:
    for product in products:
        offers = [
            offer
            for offer in product["chains"]
            if offer["min_price"] is not None and offer["price_date"] is not None
        ]
        if offers:
            # Search emits chain rows in code order. min() preserves that
            # order on price ties, just like the web's strict comparison.
            cheapest = min(offers, key=lambda offer: offer["min_price"])
            name = product["name"]
            return PricedStapleTile(
                hit=StapleHit(
                    product=StapleProduct(
                        ean=product["ean"],
                        name=name if name is not None else product["ean"],
                    ),
                    cheapest=StapleOffer(
                        price=cheapest["min_price"],
                        date=cheapest["price_date"],
                        chainCode=cheapest["chain"],
                    ),
                )
            )
    return UnpricedStapleTile()


@router.get("/staples/", include_in_schema=False)
@router.get(
    "/staples",
    summary="First priced town search hit for each home staple",
    responses={503: {"description": "The batch timed out. Retry the request."}},
)
async def staples(
    town: Annotated[str, Query(min_length=1, max_length=200, description="Town slug")],
    profile: Annotated[
        Literal["home"],
        Query(
            description="Tile order: mlijeko, kruh, jaja, ulje, šećer, brašno, kava, sol"
        ),
    ] = "home",
) -> StaplesResponse:
    """Return one tile per profile term, in order. Unknown towns give unpriced tiles."""
    town = town.strip()
    if not town:
        raise HTTPException(status_code=422, detail="Town is required")
    sql, args = _staple_batch_sql(town, dt.date.today())
    try:
        # Reuse the fixed statement's generic plan across towns. The
        # transaction-local matching settings mirror the individual searches.
        row = (
            await _v2db().fetch(
                sql,
                *args,
                set_config=(
                    *_SEARCH_FUZZY_CONFIG,
                    ("jit", "off"),
                    ("plan_cache_mode", "force_generic_plan"),
                ),
            )
        )[0]
    except QueryCanceledError as exc:
        raise HTTPException(
            status_code=503, detail="Staple price search timed out"
        ) from exc

    products = [
        dict(zip(_STAPLE_PRODUCT_FIELDS, product, strict=True))
        for product in row["products"]
    ]
    chain_codes = {listing[1]: listing[-1] for listing in row["listings"]}
    listings = [
        dict(zip(_STAPLE_LISTING_FIELDS, listing[:-1], strict=True))
        for listing in row["listings"]
    ]
    offers = [
        dict(zip(_STAPLE_PRICE_FIELDS, offer, strict=True)) for offer in row["offers"]
    ]
    matches: list[dict[int, int]] = [{} for _ in _HOME_STAPLES]
    for index, product_id, tier in row["matches"]:
        matches[index][product_id] = tier

    tiles = []
    for query, relevance in zip(_HOME_STAPLES, matches, strict=True):
        rules = listing_rules(query)
        listing_filter = (
            rules if rules.required_name or rules.excluded_category else None
        )
        matched_listings = [
            listing
            for listing in listings
            if listing["product_id"] in relevance
            and (
                listing_filter is None
                or listing_filter.accepts(listing["name"], listing["category"])
            )
        ]
        assembled = _assemble_products(
            list(relevance),
            products,
            matched_listings,
            offers,
            chain_codes,
            scoped_search=True,
            listing_filter=listing_filter,
            relevance=relevance,
        )
        ranked = _apply_town_relevance_tiering(assembled, query)[:_STAPLE_SEARCH_LIMIT]
        tiles.append(_first_priced_staple(ranked))
    return StaplesResponse(town=town, tiles=tiles)


# --------------------------------------------------------------------------
# Demand 7 — full product list for the sitemap (keyset pagination)
#
# Registered BEFORE "/products/{ean}/": Starlette matches routes in
# registration order, so a static "/products/list/" defined after the
# "{ean}" route would be swallowed by it (ean="list" -> 404).
# --------------------------------------------------------------------------


@router.get(
    "/products/list/",
    summary="Paginated full product list for the sitemap (public)",
)
async def products_list(
    cursor: int = Query(0, ge=0, description="Keyset cursor: last product id seen"),
    limit: int = Query(500, ge=1, le=MAX_LIST_LIMIT),
) -> dict[str, Any]:
    """Keyset pagination over `public.products` (id-ordered).

    Keyset (not OFFSET) so deep pages stay index probes; `limit` is capped at
    1000 so no request can dump the table. Sitemap `lastmod` = the global
    latest published price date from `/v2/freshness/`.
    """
    rows = await _v2db().fetch(
        """
        SELECT id, ean, name, brand, unit, quantity,
               to_jsonb(products)->>'display_name' AS display_name
        FROM public.products
        WHERE id > $1
        ORDER BY id
        LIMIT $2
        """,
        cursor,
        limit,
    )
    products = [
        {
            "id": r["id"],
            "ean": r["ean"],
            "name": r.get("display_name") or r["name"],
            "display_name": r.get("display_name") or r["name"],
            "raw_name": r["name"],
            "brand": r["brand"],
            "unit": r["unit"],
            "quantity": _f(r["quantity"]),
        }
        for r in rows
    ]
    next_cursor = products[-1]["id"] if products else None
    return {
        "products": products,
        "next_cursor": next_cursor,
        "has_more": len(products) == limit,
    }


PRODUCT_FALLBACK_MAX_KM = 20.0


async def _product_price_fallback(
    product_id: int,
    town_slug: str,
    date: dt.date,
    chain_codes: list[str] | None,
    radius_km: float,
    include_unavailable: bool,
) -> dict[str, Any]:
    """Product-only fallback kept separate from local chain prices.

    The nearby_offer fallback is limited to GEOCODED stores: a store with a
    NULL earth_point can never satisfy the earth_box/earth_distance
    predicates, so the query states that limit explicitly (Luna PR#262
    finding on #1280). Coordinate-less stores are surfaced through the
    town/store_town mappings on the town-scoped routes instead; they are
    deliberately not matched here, where distance_m is the ranking key.
    """
    chain_ids = None
    if chain_codes is not None:
        chain_ids = [
            cid
            for cid, code in (await _chain_id_to_code()).items()
            if code in chain_codes
        ]
    listings = await _chain_products_ids([product_id], chain_ids)
    fallback: dict[str, Any] = {"nearby_offer": None, "national_price_range": None}
    if not listings:
        return fallback
    town = await _resolve_town(town_slug)
    if town is not None and town["lat"] is not None and town["lon"] is not None:
        latest_row = _LATEST_LISTING_STORE_SQL.format(
            listing_id="cp.id", store_id="s.id", date="$2"
        )
        price = _EFF.format(a="p")
        nearby = await _v2db().fetchrow(
            f"""
            SELECT c.code AS chain, s.city, s.address, {price} AS price,
                   p.price_date, earth_distance(s.earth_point, center.point) AS distance_m
            FROM public.stores s
            JOIN public.chains c ON c.id = s.chain_id
            JOIN public.chain_products cp ON cp.chain_id = s.chain_id AND cp.id = ANY($1::int[])
            CROSS JOIN LATERAL (SELECT ll_to_earth($3, $4) AS point) center
            CROSS JOIN LATERAL ({latest_row}) p
            WHERE s.earth_point IS NOT NULL
              AND s.earth_point && earth_box(center.point, $5)
              AND earth_distance(s.earth_point, center.point) <= $5
              AND ($6::bool OR p.available IS DISTINCT FROM FALSE)
              AND {price} > 0
            ORDER BY distance_m, price, s.id, cp.id
            LIMIT 1
            """,
            listings,
            date,
            town["lat"],
            town["lon"],
            radius_km * 1000,
            include_unavailable,
        )
        if nearby is not None:
            fallback["nearby_offer"] = {
                **dict(nearby),
                "price": _f(nearby["price"]),
                "price_date": nearby["price_date"].isoformat(),
            }
    # Reuse the national product pricing rule (latest observation per
    # listing/branch) while returning only the two bounds from PostgreSQL.
    latest = _LATEST_PRICES_SQL.format(eff=_EFF.format(a="p"))
    bounds = await _v2db().fetchrow(
        f"""
        SELECT min(eff_price) AS min, max(eff_price) AS max
        FROM ({latest}) national
        WHERE eff_price > 0
        """,
        listings,
        date,
        None,
        include_unavailable,
    )
    if bounds is not None and bounds["min"] is not None:
        fallback["national_price_range"] = {
            "min": _f(bounds["min"]),
            "max": _f(bounds["max"]),
        }
    return fallback


#: Media types for the photo route (issue #388). Keys are lowercased file
#: suffixes; anything else streams as application/octet-stream.
_PHOTO_MEDIA_TYPES = {
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
}


async def _photo_licence(ean: str, source: str) -> str | None:
    """Attribution string for a stored photo, or None when it is not indexed.

    The photo route streams the file from PHOTO_ROOT, but a file on disk is
    not provenance: product_photo must have a row for (ean, source) — the
    row is written at fetch time from the image's ACTUAL source metadata
    (Luna FIX round 8, PR #395 finding 1). No row, or the DB unreachable so
    provenance cannot be confirmed, returns None and the route 404s. When
    the row EXISTS but carries no licence, fall back to :func:`license_for`
    — the unconfirmed base for OFF, never a fabricated CC-BY-SA claim (Luna
    FIX rounds 5 and 9, PR #395 findings 1).
    """
    try:
        row = await _v2db().fetchrow(
            "SELECT licence FROM public.product_photo WHERE ean = $1 AND source = $2",
            ean,
            source,
        )
    except Exception:  # noqa: BLE001 - no confirmed row, no serve
        return None
    if row is None:
        return None
    return row["licence"] or license_for(source)


@router.get(
    "/products/{ean}/photo",
    summary="Product photo for an EAN (public)",
)
async def product_photo(
    ean: str,
    size: Literal["thumb", "full"] = Query(
        "thumb",
        description="'thumb' = 320 px WebP thumbnail; 'full' = stored original",
    ),
) -> Response:
    """Stream the stored product photo for an EAN (issue #388, epic #306).

    The files under PHOTO_ROOT are the source of truth for the IMAGE. Both
    sizes prefer the OFF source and never show different product photos by
    size (Luna FIX round 3, PR #395 finding 1): size=thumb uses
    crawler.store.photo_store.find_stored_thumb (per-source thumbs, OFF
    preferred) and size=full uses find_stored_photo (OFF preferred). 404
    when no photo is stored for the EAN. A file on disk alone is not enough
    to serve (Luna FIX round 8, PR #395 finding 1): product_photo must have
    a row for the selected source — the indexed provenance written at fetch
    time — or the route 404s. The attribution (X-Photo-Licence) is read
    from that row, so the licence version stored from the image's actual
    metadata travels with the photo (Luna FIX round 5, PR #395 finding 1).
    Photos are fetched and indexed by the shared helper
    (crawler/store/photo_store.py); the web display on cards/search rows is
    hr#1392.
    """
    key = normalize_barcode(ean) or ean
    # Validate the EAN before touching the filesystem (Luna FIX, PR #395
    # finding 1): a wildcard/invalid EAN must never glob- or path-match
    # another product's photo. Both branches reject it identically (404).
    if not is_valid_ean(key):
        raise HTTPException(status_code=404, detail=f"No photo stored for EAN {ean}")
    root = Path(settings.photo_root)
    if size == "thumb":
        path: Path | None = find_stored_thumb(root, key)
    else:
        path = find_stored_photo(root, key)
    if path is None:
        raise HTTPException(status_code=404, detail=f"No photo stored for EAN {ean}")
    # Per-source layout: <root>/<source>/<ean>.* and <root>/thumb/<source>/
    # <ean>.webp — so the immediate parent directory name is the source for
    # BOTH sizes.
    source = path.parent.name
    licence = await _photo_licence(key, source)
    if licence is None:
        # Luna FIX round 8: file on disk but no product_photo row (or the DB
        # is unreachable, so the row cannot be confirmed) — not indexed
        # provenance, do not serve it publicly.
        raise HTTPException(status_code=404, detail=f"No indexed photo for EAN {ean}")
    media_type = _PHOTO_MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(
        path,
        media_type=media_type,
        headers={
            "Cache-Control": "public, max-age=86400",
            "X-Photo-Licence": licence,
        },
    )


@router.get(
    "/products/{ean}/",
    summary="Product detail with town-scoped per-chain prices (public)",
    openapi_extra=_offer_response_schema(**_PRODUCT_OFFER_PROPERTIES),
)
async def product_detail(
    ean: str,
    town: str | None = Query(None, description="Town slug; prices scoped to that town"),
    chains: str | None = Query(None, description="Comma-separated chain codes"),
    date: dt.date | None = Query(None, description="Price date, defaults to today"),
    include_unavailable: bool = Query(False),
    radius_km: Annotated[
        float,
        Query(
            gt=0, le=PRODUCT_FALLBACK_MAX_KM, description="Nearby offer radius in km"
        ),
    ] = PRODUCT_FALLBACK_MAX_KM,
) -> dict[str, Any]:
    """Product by EAN (leading zeros stripped, `chain:code` pseudo-EANs as-is).

    Per chain: min/max/avg effective price across the town's stores (or all
    stores when no town), newest price date, `unit`/`base_quantity` for €/kg
    and €/l rendering, and `reference_price`/`reference_price_date` — the
    bazna (sidrena) cijena required by NN 132/2026.

    If that town's price scope has no priced offer, nearby_offer identifies
    the closest published offer from a GEOCODED store (stores with a NULL
    earth_point are excluded — the fallback is explicitly limited to
    geocoded stores) within radius_km, and national_price_range
    gives the national bounds when available. Both are separate from chains.

    Each chain row also carries `akcija` (cjena-hr #104): the fake-discount
    verdict for the chain's displayed special price, with every number that
    produced it (current/best_price_30/regular/history_min/reference), or
    None when the chain carries no special-price claim.

    Also carries `product_info` (issue #178): the canonical EU 1169/2011 label
    facts (nutrition per 100 g/ml, ingredients, allergens, origin, storage,
    producer, brand, net quantity, Open Food Facts image + license) merged from
    Open Food Facts and chain sources, or None when the product has no facts or
    the operator has not applied the #178 migration yet. Facts are keyed by the
    exact valid EAN (GS1 check digit) only — never by name (owner ruling).
    """
    effective_date = date or dt.date.today()
    key = normalize_barcode(ean) or ean
    product = await _v2db().fetchrow(
        "SELECT id, ean, brand, name, quantity, unit FROM public.products WHERE ean = $1",
        key,
    )
    if product is None:
        raise HTTPException(status_code=404, detail=f"Product with EAN {ean} not found")
    # cjena-hr#607: the fallback provenance keys ride on the payload when
    # a town is given (same additive keys as GET /v2/basket/).
    store_meta: dict[str, Any] = {}
    chain_codes = _parse_chain_param(chains)
    products = await _build_products_response(
        [product["id"]],
        effective_date,
        town,
        chain_codes,
        include_unavailable,
        with_akcija=True,
        store_meta=store_meta,
    )
    if not products:
        raise HTTPException(
            status_code=404,
            detail=f"No priced product information found for EAN {ean}",
        )
    payload = products[0]
    if town is not None:
        payload.update(store_meta)
        if not any((row["min_price"] or 0) > 0 for row in payload["chains"]):
            payload.update(
                await _product_price_fallback(
                    product["id"],
                    town,
                    effective_date,
                    chain_codes,
                    radius_km,
                    include_unavailable,
                )
            )
    # issue #178: additive label-facts field. None when the product has no
    # facts or the migration is not applied yet (fetch_product_info degrades
    # gracefully); keyed by the exact valid EAN, never by name.
    payload["product_info"] = await fetch_product_info(_v2db(), canonical_ean(ean))
    return payload


# --------------------------------------------------------------------------
# Demand 3 — price history: daily points + weekly rollup
# --------------------------------------------------------------------------


@router.get(
    "/history/",
    summary="Price history: daily points + weekly rollup (public)",
)
async def price_history(
    product: str = Query(..., description="EAN barcode of the product"),
    town: str | None = Query(None, description="Town slug; omit for national scope"),
    chains: str | None = Query(None, description="Comma-separated chain codes"),
    date_from: dt.date | None = Query(None, alias="from", description="YYYY-MM-DD"),
    date_to: dt.date | None = Query(None, alias="to", description="YYYY-MM-DD"),
) -> dict[str, Any]:
    """Daily points and a weekly rollup for one product.

    - `town` given → town scope, computed from `cjena.price_spans` through
      `cjena.spans_to_days()` (half-open `[valid_from, valid_to)`), so history
      survives the 45-day `prices` retention. Weekly averages are weighted
      averages over per-store-day observations, computed from the spans.
    - town omitted → national scope from `public.chain_prices` (daily) and
      `cjena.chain_weekly` (weekly, correctly weighted by construction).
      The UI must label this "nacionalno" (plan-v2 A7).
    - Range is capped at 1095 days; `statement_timeout` bounds the work.
    """
    today = dt.date.today()
    to_date = date_to or today
    from_date = date_from or (to_date - dt.timedelta(days=90))
    if from_date > to_date:
        raise HTTPException(status_code=400, detail="'from' must be <= 'to'")
    if (to_date - from_date).days > MAX_HISTORY_DAYS:
        raise HTTPException(
            status_code=400,
            detail=f"Range capped at {MAX_HISTORY_DAYS} days",
        )

    key = normalize_barcode(product) or product
    prod = await _v2db().fetchrow(
        "SELECT id, ean, brand, name, quantity, unit FROM public.products WHERE ean = $1",
        key,
    )
    if prod is None:
        raise HTTPException(
            status_code=404, detail=f"Product with EAN {product} not found"
        )

    chain_id_to_code = await _chain_id_to_code()
    chain_codes = _parse_chain_param(chains)
    chain_ids: list[int] | None = None
    if chain_codes is not None:
        rows = await _v2db().fetch(
            "SELECT id FROM public.chains WHERE code = ANY($1::text[])", chain_codes
        )
        chain_ids = [r["id"] for r in rows]

    def _code(chain_id: int) -> str:
        code = chain_id_to_code.get(chain_id, "unknown")
        return code

    scope = "town" if town is not None else "national"
    points: list[dict[str, Any]] = []
    weekly: list[dict[str, Any]] = []

    if town is not None:
        t = await _resolve_town(town)
        if t is None:
            raise HTTPException(status_code=404, detail=f"Town '{town}' not found")
        store_ids = await _town_store_ids(t["id"])
        cp_rows = await _v2db().fetch(
            """
            SELECT id FROM public.chain_products
            WHERE product_id = $1 AND ($2::int[] IS NULL OR chain_id = ANY($2::int[]))
            """,
            prod["id"],
            chain_ids,
        )
        cp_ids = [r["id"] for r in cp_rows]
        if store_ids and cp_ids:
            days_cte = """
                WITH days AS (
                    SELECT d.chain_id, d.day, d.store_id,
                           LEAST(COALESCE(d.regular_price, d.special_price),
                                 COALESCE(d.special_price, d.regular_price)) AS eff_price
                    FROM cjena.spans_to_days($1::date, $2::date, NULL, $3::int[], $4::int[]) d
                    WHERE d.available IS DISTINCT FROM FALSE
                )
            """
            daily_rows = await _v2db().fetch(
                days_cte
                + """
                SELECT day, chain_id,
                       min(eff_price) AS min_price,
                       round(avg(eff_price), 2) AS avg_price,
                       max(eff_price) AS max_price,
                       count(DISTINCT store_id) AS n_stores,
                       count(*) AS n_observations
                FROM days GROUP BY day, chain_id ORDER BY day, chain_id
                """,
                from_date,
                to_date,
                cp_ids,
                store_ids,
            )
            points = [
                {
                    "date": r["day"].isoformat(),
                    "chain": _code(r["chain_id"]),
                    "chain_name": chain_display_name(_code(r["chain_id"])),
                    "min_price": _f(r["min_price"]),
                    "avg_price": _f(r["avg_price"]),
                    "max_price": _f(r["max_price"]),
                    "n_stores": r["n_stores"],
                    "n_observations": r["n_observations"],
                }
                for r in daily_rows
            ]
            weekly_rows = await _v2db().fetch(
                days_cte
                + """
                SELECT cjena.week_start_of(day) AS week_start, chain_id,
                       min(eff_price) AS min_price,
                       round(avg(eff_price), 2) AS avg_price,
                       max(eff_price) AS max_price,
                       count(DISTINCT store_id) AS n_stores,
                       count(*) AS n_observations,
                       count(DISTINCT day) AS n_days
                FROM days GROUP BY 1, 2 ORDER BY 1, 2
                """,
                from_date,
                to_date,
                cp_ids,
                store_ids,
            )
            weekly = [
                {
                    "week_start": r["week_start"].isoformat(),
                    "chain": _code(r["chain_id"]),
                    "chain_name": chain_display_name(_code(r["chain_id"])),
                    "min_price": _f(r["min_price"]),
                    "avg_price": _f(r["avg_price"]),
                    "max_price": _f(r["max_price"]),
                    "n_stores": r["n_stores"],
                    "n_days": r["n_days"],
                    "n_observations": r["n_observations"],
                }
                for r in weekly_rows
            ]
    else:
        # National scope: precomputed aggregates, no span expansion.
        # $4 always referenced so PG can infer its type (asyncpg sends it).
        chain_clause = "AND ($4::int[] IS NULL OR cp.chain_id = ANY($4::int[]))"
        daily_rows = await _v2db().fetch(
            f"""
            SELECT cp.chain_id, cpr.price_date,
                   cpr.min_price, cpr.max_price, cpr.avg_price
            FROM public.chain_prices cpr
            JOIN public.chain_products cp ON cp.id = cpr.chain_product_id
            WHERE cp.product_id = $1
              AND cpr.price_date BETWEEN $2::date AND $3::date
              {chain_clause}
            ORDER BY cpr.price_date, cp.chain_id
            """,
            prod["id"],
            from_date,
            to_date,
            chain_ids,
        )
        # merge the (rare) case of several chain_products per chain-day
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        for r in daily_rows:
            k = (_code(r["chain_id"]), r["price_date"].isoformat())
            m = merged.get(k)
            if m is None:
                merged[k] = {
                    "date": k[1],
                    "chain": k[0],
                    "chain_name": chain_display_name(k[0]),
                    "min_price": _f(r["min_price"]),
                    "avg_price": _f(r["avg_price"]),
                    "max_price": _f(r["max_price"]),
                    "_min": r["min_price"],
                    "_max": r["max_price"],
                    "_n": 1,
                }
            else:
                m["_min"] = min(m["_min"], r["min_price"])
                m["_max"] = max(m["_max"], r["max_price"])
                m["_n"] += 1
                m["avg_price"] = _f(
                    (m["avg_price"] * (m["_n"] - 1) + float(r["avg_price"])) / m["_n"]
                )
        points = []
        for m in merged.values():
            m["min_price"] = _f(m["_min"])
            m["max_price"] = _f(m["_max"])
            del m["_min"], m["_max"], m["_n"]
            points.append(m)
        points.sort(key=lambda p: (p["date"], p["chain"]))

        weekly_rows = await _v2db().fetch(
            """
            SELECT chain_id, week_start, min_price, max_price, avg_price, n_stores, n_days
            FROM cjena.chain_weekly
            WHERE product_id = $1
              AND week_start >= cjena.week_start_of($2::date)
              AND week_start <= $3::date
              AND ($4::int[] IS NULL OR chain_id = ANY($4::int[]))
            ORDER BY week_start, chain_id
            """,
            prod["id"],
            from_date,
            to_date,
            chain_ids,
        )
        weekly = [
            {
                "week_start": r["week_start"].isoformat(),
                "chain": _code(r["chain_id"]),
                "chain_name": chain_display_name(_code(r["chain_id"])),
                "min_price": _f(r["min_price"]),
                "avg_price": _f(r["avg_price"]),
                "max_price": _f(r["max_price"]),
                "n_stores": r["n_stores"],
                "n_days": r["n_days"],
            }
            for r in weekly_rows
        ]

    return {
        "product": {
            "ean": prod["ean"],
            "name": prod["name"],
            "brand": prod["brand"],
            "unit": prod["unit"],
            "quantity": _f(prod["quantity"]),
        },
        "scope": scope,
        "town": town,
        "label": "cijene u Hrvatskoj" if scope == "national" else None,
        "from": from_date.isoformat(),
        "to": to_date.isoformat(),
        "points": points,
        "weekly": weekly,
    }


# --------------------------------------------------------------------------
# Demand 6 — freshness (newest price date per chain)
# --------------------------------------------------------------------------

# RC5-T7 (issue #291): the freshness summary read is BOUNDED and has NO
# fallback. The read runs under a transaction-local statement_timeout of
# ~1 s via the ro.py set_config mechanism (same pattern as the #166/#619
# pg_trgm overrides; applied inside an always-rolled-back transaction, so
# it cannot leak to the next query on the pooled connection). The failure
# modes are explicit:
#   - canceled (QueryCanceledError) -> 503 + ``Retry-After: 60``;
#   - cjena.chain_latest_price missing or unreadable (UndefinedTableError /
#     InsufficientPrivilegeError), or present-but-empty -> 200 with the
#     honest empty shape (generated_at today, latest_price_date null,
#     chains []);
#   - otherwise the summary rows are served.
# History: cjena-hr#860 measured the legacy grouped scan of public.prices
# at 4443-5597 ms (45.7M rows, EXPLAIN ANALYZE) against the pool's 2000 ms
# default; #168 added the O(1) summary table (measured 4887 ms -> sub-100 ms)
# and kept the grouped scan as a fallback while the migration/seed landed.
# RC5-T7 removes that fallback: a staleness badge must never trigger a full
# scan of the continuously-ingested prices table. The startup hook
# service.db.schema_ready.warn_chain_latest_price_startup logs ERROR when
# the summary table is missing or empty, so an un-migrated or un-seeded
# database fails loud at boot instead of per request.
_FRESHNESS_SUMMARY_TIMEOUT_MS = "1000"
_FRESHNESS_RETRY_AFTER_SECONDS = "60"

# The summary path (issue #168, RC5-T7 #291): the prices side is the O(1)
# cjena.chain_latest_price summary (maintained by
# service.db.import.update_chain_latest_price at import time and
# seeded/repaired by scripts/backfill_freshness.py) instead of the legacy
# grouped scan of public.prices — which RC5-T7 removed as a fallback. The
# fold_runs LATERAL is unchanged — it is already cheap (PK/index lookup over
# a small table) and is what gate_verified and the folded-day half of
# GREATEST come from. #763 (GREATEST(folded fold day, newest price day)) and
# #61 (gate_verified) semantics are preserved here verbatim.
#
# ``summary_price`` is the RAW cjena.chain_latest_price.latest_price for the
# chain (NULL when the chain has no summary row). The endpoint needs it to
# tell "summary table is empty/unseeded" from "summary table has data": this
# query is FROM public.chains LEFT JOIN ..., so it returns one row per chain
# EVEN when the summary table is empty — and in that case the prices side is
# NULL for every chain. When no row carries a summary_price the endpoint
# serves the honest empty shape (RC5-T7 contract item 3; see freshness()).
# summary_price is not part of the response; it is a detection column only.
_FRESHNESS_SUMMARY_SQL = """
SELECT c.id AS chain_id,
       c.code,
       GREATEST(lr.price_date, clp.latest_price) AS latest_date,
       clp.latest_price AS summary_price,
       CASE
           WHEN lr.price_date IS NULL AND clp.latest_price IS NULL
               THEN NULL
           WHEN lr.price_date IS NOT NULL
                AND (clp.latest_price IS NULL
                     OR lr.price_date >= clp.latest_price)
               THEN lr.gate_reason IS NULL
                    OR lr.gate_reason NOT LIKE '%A1 NOT enforced%'
           ELSE false
       END AS gate_verified
FROM public.chains c
LEFT JOIN LATERAL (
    SELECT fr.price_date, fr.gate_reason
    FROM cjena.fold_runs fr
    WHERE fr.chain_id = c.id
      AND fr.verdict = 'folded'
    ORDER BY fr.price_date DESC
    LIMIT 1
) lr ON true
LEFT JOIN cjena.chain_latest_price clp ON clp.chain_id = c.id
ORDER BY c.code
"""

# Bounded completeness probe (Luna FIX on PR #366, issue #291): the summary
# read returns one row per chain, so a PARTIALLY seeded summary table (some
# chains seeded, a prices-bearing chain missing its row) would pass the
# "any summary_price is not None" empty check and silently drop the missing
# chain's prices-only date. This probe answers, for the chains the summary
# read reports WITHOUT a summary row, whether ANY of them carries prices —
# i.e. whether the summary is incomplete. It is BOUNDED and never a grouped
# scan of public.prices:
#   * it runs only for the chain_ids the summary read flagged as missing
#     (empty set -> the probe is skipped entirely);
#   * EXISTS short-circuits on the first price row found;
#   * chain_products is reached through UNIQUE (chain_id, code) and prices
#     through UNIQUE (chain_product_id, store_id, price_date) — index probes,
#     no sequential scan;
#   * it runs under the same ~1 s transaction-local statement_timeout as the
#     summary read; a canceled probe answers 503 + Retry-After: 60 like the
#     summary read (no fallback query).
_FRESHNESS_COMPLETENESS_SQL = """
SELECT EXISTS(
    SELECT 1
    FROM public.prices p
    JOIN public.chain_products cp ON cp.id = p.chain_product_id
    WHERE cp.chain_id = ANY($1::int[])
) AS has_prices_without_summary
"""


def _empty_freshness_payload() -> dict[str, Any]:
    """The honest empty shape (RC5-T7 / issue #291 contract item 3): 200
    with no chains. Served when cjena.chain_latest_price is missing or
    unreadable, or present-but-empty — never a 503, never the legacy
    grouped scan. The startup hook
    service.db.schema_ready.warn_chain_latest_price_startup logs ERROR for
    the same condition at boot."""
    today = dt.date.today()
    return {
        "generated_at": today.isoformat(),
        "latest_price_date": None,
        "chains": [],
    }


@router.get(
    "/freshness/",
    summary="Newest published price date per chain (public)",
)
async def freshness() -> dict[str, Any]:
    """Per-chain freshness for the UI's "Podaci od DD.MM." badges.

    `latest_price_date` comes from the ACTUAL published prices —
    `public.prices` via `chain_products`, the same source /v2/search/
    serves from — because a chain whose fold landed verdict='blocked'
    (gate rule 7; lidl, studenac, tommy) still has real prices, and
    deriving the date only from `fold_runs` reported `null` for them
    (#763). `gate_verified` still comes from `cjena.fold_runs` (the
    publication gate — schema-reconcile §0b withdrew `v_chain_freshness`):
    it is the verification status of the served date, not its source.
    Deliberately consumer-safe per the lead's ratification (2026-12-06):
    NO operational state (`fold_runs.verdict`, `n_stores`, ingest status)
    is exposed here.
    Under NN 132/2026 a chain that published nothing on a day it changed
    nothing is LAWFUL — a quiet day renders as the ordinary staleness badge,
    never as an alarm. Ops reads fold_runs directly; this endpoint answers
    exactly one consumer question: "what is the newest price date I can trust
    for this chain?" (the date from public.prices; gate_verified from
    verdict='folded' rows only).

    Issue #61 (fold-visibility): "trust" is a claim, and a fold written with
    the documented escape hatch — `fold_chain_day(gate=None,
    allow_missing_checks=True)` — lands in `fold_runs` with verdict='folded'
    AND gate_reason labelled "(A1 NOT enforced)" (fold.py: every run it
    produces is labelled there). Without this field the public response could
    not tell a gate-cleared day from an unvalidated one, so the trust question
    above was answered dishonestly for ungated folds. `gate_verified` carries
    that fact to the consumer:
      true  — the served date is a folded day that passed the publication
              gate (the gate ran);
      false — the served date was folded ungated (A1 NOT enforced), or it
              comes from public.prices with no folded day behind it (#763:
              a prices-only date has no gate verification);
      null  — the chain has no date at all (no folded day and no prices).
    This is not the operational state the 2026-12-06 ratification hid:
    verdict/n_stores/ingest stay hidden; this is the verification status of
    the very date being served. The matched token is fold.py's documented
    labelling contract, not free-form prose parsing.

    Issue #168 (cjena-hr, S2 Speed): the prices side used to be a grouped
    scan of public.prices (45.7M rows, measured ~4.9 s per call). It now
    reads the one-row-per-chain summary cjena.chain_latest_price (a PK
    lookup), which service.db.import keeps current at import time and
    scripts/backfill_freshness.py seeds/repairs.

    RC5-T7 (issue #291) removed the legacy grouped-scan fallback: the
    summary read is bounded by a ~1 s transaction-local statement_timeout
    and the failure modes are explicit — a canceled read answers 503 with
    ``Retry-After: 60``; a missing/unreadable or empty summary table
    answers 200 with the honest empty shape (``chains: []``). The startup
    hook ``service.db.schema_ready.warn_chain_latest_price_startup`` logs
    ERROR when the summary table is missing or empty, so an un-migrated or
    un-seeded database fails loud at boot instead of per request. A
    PARTIALLY seeded summary (Luna FIX on PR #366) is caught by a bounded
    completeness probe — an index-driven EXISTS over ONLY the chains the
    summary read reports without a summary row, under the same ~1 s
    timeout: if any of them carries prices, the summary is incomplete and
    the endpoint answers the honest empty shape instead of silently
    dropping those chains' prices-only dates. The GREATEST(folded fold day,
    newest price day) semantics of #763 and the gate_verified logic of #61
    are unchanged on this path.
    """
    db = _v2db()
    try:
        rows = await db.fetch(
            _FRESHNESS_SUMMARY_SQL,
            set_config=[("statement_timeout", _FRESHNESS_SUMMARY_TIMEOUT_MS)],
        )
    except QueryCanceledError as exc:
        # RC5-T7: the bounded summary read was canceled -> 503 with a
        # Retry-After hint (same header pattern as the 429 limiter and the
        # staple-search timeout 503). NO legacy grouped-scan fallback: a
        # staleness badge must never trigger a full scan of public.prices.
        raise HTTPException(
            status_code=503,
            detail="Freshness summary read timed out",
            headers={"Retry-After": _FRESHNESS_RETRY_AFTER_SECONDS},
        ) from exc
    except (UndefinedTableError, InsufficientPrivilegeError):
        # Summary table not migrated yet, or this role cannot read it:
        # honest empty shape (200), not 503 and not a legacy fallback. The
        # startup hook in service/db/schema_ready.py logs ERROR for this
        # condition at boot, so the gap fails loud without a request.
        return _empty_freshness_payload()
    if not any(r["summary_price"] is not None for r in rows):
        # The summary query is FROM public.chains LEFT JOIN ..., so it
        # returns one row per chain EVEN when cjena.chain_latest_price is
        # empty — and then every summary_price is NULL. Present-but-empty
        # is the same honest condition as missing: serve the empty shape
        # (RC5-T7 contract item 3), never the legacy grouped scan.
        return _empty_freshness_payload()
    # Bounded completeness check (Luna FIX on PR #366, issue #291): a
    # PARTIALLY seeded summary — some chains seeded, a prices-bearing chain
    # missing its row — would pass the check above and silently drop the
    # missing chain's prices-only date. Probe ONLY the chains this read
    # reports without a summary row (index-driven EXISTS, same ~1 s
    # statement_timeout — never a grouped scan): if any of them carries
    # prices, the summary is incomplete and the honest answer is the empty
    # shape. Chains legitimately without prices (no summary row) do not
    # trip it.
    missing_ids = [r["chain_id"] for r in rows if r["summary_price"] is None]
    if missing_ids:
        try:
            probe = await db.fetch(
                _FRESHNESS_COMPLETENESS_SQL,
                missing_ids,
                set_config=[("statement_timeout", _FRESHNESS_SUMMARY_TIMEOUT_MS)],
            )
        except QueryCanceledError as exc:
            # The bounded completeness read was canceled -> 503 with a
            # Retry-After hint, same as the summary read. NO fallback.
            raise HTTPException(
                status_code=503,
                detail="Freshness summary read timed out",
                headers={"Retry-After": _FRESHNESS_RETRY_AFTER_SECONDS},
            ) from exc
        except (UndefinedTableError, InsufficientPrivilegeError):
            # public.prices/chain_products unreadable: completeness cannot
            # be verified -> the honest empty shape (never a per-chain guess
            # that could drop a prices-only date).
            return _empty_freshness_payload()
        if probe and probe[0]["has_prices_without_summary"]:
            return _empty_freshness_payload()
    chains_out = []
    global_latest: dt.date | None = None
    today = dt.date.today()
    for r in rows:
        # #763: the served date is GREATEST(newest folded day, newest price
        # day) — computed in SQL as latest_date. A chain with neither source
        # reports null (latest_date NULL), keeping the pre-#763 shape.
        latest = r["latest_date"]
        if latest is not None and (global_latest is None or latest > global_latest):
            global_latest = latest
        chains_out.append(
            {
                "chain": r["code"],
                "chain_name": chain_display_name(r["code"]),
                "latest_price_date": latest.isoformat() if latest else None,
                "stale_days": (today - latest).days if latest else None,
                # #61/#763: explicit bool whenever a date is served (folded or
                # prices-only); None only when the chain has no date at all.
                "gate_verified": r["gate_verified"],
            }
        )
    return {
        "generated_at": today.isoformat(),
        "latest_price_date": global_latest.isoformat() if global_latest else None,
        "chains": chains_out,
    }


# --------------------------------------------------------------------------
# Demand 9 — basket (stores × items, incomplete never wins)
# --------------------------------------------------------------------------


@router.get(
    "/basket/",
    summary="Basket comparison across a town's stores (public)",
    openapi_extra=_offer_response_schema(
        stores=_BASKET_STORES, ranking=_PRODUCT_OFFERS
    ),
)
async def basket(
    town: str = Query(..., description="Town slug (required)"),
    eans: str = Query(..., description="Comma-separated EAN barcodes"),
    chains: str | None = Query(None, description="Comma-separated chain codes"),
    include_unavailable: bool = Query(False),
) -> dict[str, Any]:
    """Basket prices per store in one town.

    Guarantees the UI relies on (AC13 / web-scaffold §e):
    - a store missing ANY basket item gets `total: null`, `complete: false`
      and `missing_count`/`missing_eans`;
    - every store row carries `store_type` — the REAL `public.stores.type`
      (nullable; "unknown type" stays null, never invented), issue
      cjena-hr#562;
    - `ranking` contains COMPLETE stores only, sorted by total asc — an
      incomplete store can never win the cheapest ranking;
    - `cheapest` is the first complete store or null.

    Bounded: at most 50 items (400 beyond), one town, per-store latest price
    on or before today, `statement_timeout` applies.
    """
    ean_list = _parse_eans(eans)
    if not ean_list:
        raise HTTPException(status_code=400, detail="At least one EAN is required")
    if len(ean_list) > MAX_BASKET_ITEMS:
        raise HTTPException(
            status_code=400,
            detail=f"Basket is limited to {MAX_BASKET_ITEMS} items",
        )

    chain_filter = _parse_chain_param(chains)
    t = await _resolve_town_with_mapping(town)
    if t is None:
        raise HTTPException(status_code=404, detail=f"Town '{town}' not found")
    mapped_rows = await _v2db().fetch(
        f"""
        WITH scope AS ({_TOWN_SETTLEMENTS_BY_SLUG})
        SELECT s.id AS store_id, c.code AS chain_code, s.code AS store_code,
               COALESCE(s.address, st.address) AS address, s.type AS store_type,
               st.town_slug <> $1 AS nearby, member.name AS town_name,
               CASE WHEN st.town_slug <> $1 THEN earth_distance(
                   COALESCE(s.earth_point, ll_to_earth(member.lat, member.lon)),
                   ll_to_earth(picked.lat, picked.lon)
               ) END AS distance_m
        FROM cjena.store_town st
        JOIN cjena.towns member ON member.slug = st.town_slug
        JOIN cjena.towns picked ON picked.slug = $1
        JOIN public.chains c ON c.code = st.chain_code
        JOIN public.stores s ON s.chain_id = c.id AND s.code = st.store_code
        WHERE st.town_slug IN (SELECT slug FROM scope)
          AND ($2::text[] IS NULL OR c.code = ANY($2::text[]))
        ORDER BY c.code, s.code, (st.town_slug = $1) DESC, st.store_key
        """,
        town,
        chain_filter,
    )
    store_rows: list[dict[str, Any]] = [dict(r) for r in mapped_rows]
    # cjena-crawler#113: store_town can map the same physical store more
    # than once (Zagreb has two rows for tommy:10142 — store_keys
    # "tommy:10142" and "tommy:10142#2" — both resolving to the same
    # public.stores.id). POST /basket/plan/ already collapses these with a
    # seen_store_ids set; apply the identical rule here so API callers never
    # receive duplicate store rows in stores/ranking from GET /basket/.
    # First row wins; the duplicate rows are identical in every field read
    # here. Data-level cleanup is tracked separately (cjena-crawler#10).
    seen_store_ids: set[str] = set()
    deduped_store_rows = []
    for r in store_rows:
        sid = str(r["store_id"])
        if sid not in seen_store_ids:
            seen_store_ids.add(sid)
            deduped_store_rows.append(r)
    store_rows = deduped_store_rows
    store_meta: dict[str, Any] = dict(
        store_source="store_town", radius_km=None, radius_widened=False
    )
    if not store_rows and not t.get("town_has_mapping"):
        rows, radius_km, radius_widened = await _radius_widen_stores(t, chain_filter)
        if rows:
            store_rows = [dict(row, nearby=True) for row in rows]
            store_meta.update(
                store_source="town_radius",
                radius_km=radius_km,
                radius_widened=radius_widened,
            )
    scope = _TownOfferScope(
        t, {row["store_id"]: row for row in store_rows}, chain_filter
    )

    # Resolve EANs → product ids; report unknown EANs instead of failing.
    # cjena-crawler#285 (RC3-T3a): the product NAME and the listing's
    # name/quantity/unit are the pack inputs canonicalise_pack needs, so the
    # basket quotes the same canonical pack as /v2/search for the same
    # listing (parity rule, issue #285).
    prod_rows = await _v2db().fetch(
        "SELECT id, ean, name FROM public.products WHERE ean = ANY($1::text[])",
        ean_list,
    )
    ean_by_product = {r["id"]: r["ean"] for r in prod_rows}
    found_eans = {r["ean"] for r in prod_rows}
    unknown_eans = [e for e in ean_list if e not in found_eans]
    product_name_by_ean = {r["ean"]: r.get("name") for r in prod_rows}

    cp_rows = await _v2db().fetch(
        """
        SELECT id, chain_id, product_id, name, quantity, unit
        FROM public.chain_products
        WHERE product_id = ANY($1::int[])
        """,
        list(ean_by_product.keys()),
    )
    ean_by_cp = {r["id"]: ean_by_product.get(r["product_id"]) for r in cp_rows}
    cp_by_id = {r["id"]: r for r in cp_rows}

    today = dt.date.today()
    store_ids = [r["store_id"] for r in store_rows]
    price_rows: list[dict[str, Any]] = []
    if ean_by_cp:
        price_rows = await _latest_prices(
            list(ean_by_cp.keys()), today, store_ids, include_unavailable
        )

    nearby_prices = await _nearby_prices_for_missing(
        scope, ean_by_cp, price_rows, today, include_unavailable
    )
    # cjena-crawler#285 (RC3-T3a) + Luna FIX #7 (PR #383): the parity pool
    # is the SAME row set a town-scoped /v2/search aggregates for this town
    # — the town-scope latest prices plus the nearby gap-scan rows for EANs
    # the town scope does not price. /v2/basket requires a town, so its
    # parity fields must agree with /v2/search?town=X (and with
    # /v2/products/{ean}/?town=X), never with the global-minimum variant:
    # a chain minimum outside the town scope must not leak into the basket.
    # Captured BEFORE the nearby-join replacement below rewrites price_rows
    # (that replacement fetches ALL EANs at joined nearby stores, a superset
    # of the gap scan, which would let out-of-town rows leak in).
    parity_pool = list(price_rows) + nearby_prices
    nearby = scope.nearby or {}
    nearby_ids = dict.fromkeys(row["store_id"] for row in nearby_prices)
    if nearby_ids:
        # cjena-crawler#273 (RC1-T1b): the gap scan above prices nearby stores
        # ONLY for the globally missing EANs, so a nearby store that carries
        # the whole basket joined stores[] looking incomplete. Once a nearby
        # store joins, fetch the latest price for ALL requested EANs there in
        # ONE batched query; complete/total/ranking are computed from that
        # full set. The partial gap-scan rows for these stores are a subset
        # of the full fetch, so they are replaced, not appended.
        joined_ids = list(nearby_ids)
        full_nearby_prices = await _latest_prices(
            list(ean_by_cp.keys()), today, joined_ids, include_unavailable
        )
        price_rows = [
            row for row in price_rows if row["store_id"] not in nearby_ids
        ] + full_nearby_prices
    store_rows.extend(nearby[sid] for sid in nearby_ids)
    locations = nearby | scope.stores
    if not store_rows:
        return {
            "town": town,
            "town_name": t["name"],
            "items_requested": len(ean_list),
            "stores": [],
            "ranking": [],
            "cheapest": None,
            **store_meta,
            "note": "No stores mapped to this town (or no stores imported yet).",
        }

    # (store_id, ean) → price row. cjena-crawler#36: when several retailer
    # codes map to one global product, the same key can appear more than
    # once; the CHEAPEST row wins deterministically (see _cheapest_price_rows)
    # instead of the old last-row-wins overwrite.
    price_index: dict[tuple[int, str], dict[str, Any]] = _cheapest_price_rows(
        price_rows, ean_by_cp
    )

    # cjena-crawler#285 (RC3-T3a) + Luna FIX #7 (PR #383): the basket's
    # parity fields quote the SAME price row a town-scoped /v2/search
    # exposes for this town — the parity_pool above (town-scope rows +
    # nearby gap rows), no unscoped fetch. The selection mirrors
    # _aggregate_chains: priced rows only (eff_price > 0), the cheapest
    # eff_price wins, ties by chain_product_id then store_id.
    chain_min_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    if ean_by_cp:
        code_by_chain_id = await _chain_id_to_code()
        for grow in parity_pool:
            eff = grow["eff_price"]
            if eff is None or eff <= 0:
                continue
            ean = ean_by_cp.get(grow["chain_product_id"])
            cp = cp_by_id.get(grow["chain_product_id"])
            if not ean or cp is None:
                continue
            key = (code_by_chain_id.get(cp["chain_id"], "unknown"), ean)
            current = chain_min_by_key.get(key)
            if current is None or (
                eff,
                grow["chain_product_id"],
                grow["store_id"],
            ) < (
                current["eff_price"],
                current["chain_product_id"],
                current["store_id"],
            ):
                chain_min_by_key[key] = grow

    stores_out = []
    for sr in store_rows:
        items = []
        missing: list[str] = []
        total = Decimal("0")
        complete = True
        for ean in ean_list:
            row = price_index.get((sr["store_id"], ean))
            # cjena-hr#609: a row with a NULL effective price is "not carried"
            # — the same rule POST /basket/plan/ already applies (missing key
            # or NULL = not carried, cjena-hr#247). It must not enter the
            # total (`total += None` used to raise TypeError → HTTP 500), and
            # the store stays incomplete so it can never win the ranking with
            # a silently under-summed total. The item stays visible with a
            # null price, exactly like a store that does not carry the EAN.
            if row is None or row["eff_price"] is None:
                missing.append(ean)
                items.append({"ean": ean, "price": None})
                complete = False
            else:
                eff = row["eff_price"]
                total += eff
                # cjena-crawler#285 (RC3-T3a) + Luna FIX #7 (PR #383): the
                # parity fields quote the town-scoped minimum price row —
                # the SAME selection a town-scoped /v2/search makes — so
                # basket and search return identical unit_price_min/
                # base_quantity for the same town and listing. The item's
                # own price/unit_price keep this store's values untouched.
                # If the town scope (plus nearby gap rows) carries no
                # priced row for this chain/EAN, the item's own row is the
                # quote: the fields stay non-null, but they then mirror
                # search only if search itself quoted this store's row.
                quote_row = chain_min_by_key.get((sr["chain_code"], ean), row)
                items.append(
                    {
                        "ean": ean,
                        "price": _f(eff),
                        "unit_price": _f(row["unit_price"]),
                        "regular_price": _f(row["regular_price"]),
                        "special_price": _f(row["special_price"]),
                        "price_date": row["price_date"].isoformat(),
                        **_pack_parity_fields(
                            cp_by_id.get(quote_row["chain_product_id"]),
                            chain_code=sr["chain_code"],
                            price_row=quote_row,
                            product_name=product_name_by_ean.get(ean),
                        ),
                        **_offer_location(
                            locations.get(sr["store_id"], {"town_name": t["name"]})
                        ),
                    }
                )
        stores_out.append(
            {
                "chain": sr["chain_code"],
                "chain_name": chain_display_name(sr["chain_code"]),
                "store_code": sr["store_code"],
                "address": sr["address"],
                **(
                    {"town_name": sr["town_name"]}
                    if sr.get("town_name") and sr["town_name"] != t["name"]
                    else {}
                ),
                # Issue cjena-hr#562: the REAL store type from public.stores
                # (same column the towns/stores endpoints expose as
                # `store_type`), so clients can label petrol stations /
                # kiosks / pet shops without a hardcoded chain map. `.get`
                # keeps offline test doubles that predate the column working:
                # they honestly yield null ("unknown type"), never an invented
                # value — some rows are null in the live data too (e.g.
                # mueller), per the issue's data caveats.
                "store_type": sr.get("store_type"),
                **_offer_location(
                    locations.get(sr["store_id"], {"town_name": t["name"]})
                ),
                "complete": complete,
                "missing_count": len(missing),
                "missing_eans": missing,
                # CRITICAL: an incomplete basket has NO total — it cannot win.
                "total": (
                    float(total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
                    if complete
                    else None
                ),
                "items": items,
            }
        )

    ranking = [
        {
            "chain": s["chain"],
            "chain_name": s["chain_name"],
            "store_code": s["store_code"],
            # Issue cjena-hr#800: ranking rows (and `cheapest`, which is
            # ranking[0]) carry the REAL store_type too, so consumers that
            # read the ranking (e.g. the F7 petrol-station filter) can
            # distinguish store types without a second lookup. Same value as
            # the matching `stores` row (public.stores.type via #562).
            "store_type": s["store_type"],
            "total": s["total"],
            "offer_scope": s["offer_scope"],
            "distance_km": s["distance_km"],
            "town_name": s["town_name"],
        }
        for s in sorted(
            (s for s in stores_out if s["complete"]),
            key=lambda s: (s["total"], s["chain"], s["store_code"]),
        )
    ]
    return {
        "town": town,
        "town_name": t["name"],
        "as_of": today.isoformat(),
        "items_requested": len(ean_list),
        "unknown_eans": unknown_eans,
        "stores": stores_out,
        "ranking": ranking,
        "cheapest": ranking[0] if ranking else None,
        **store_meta,
        "rule": "Incomplete stores (missing_count > 0) never enter the ranking; total is null.",
    }


# --------------------------------------------------------------------------
# Issue #17 (GOAL F1/F2) — town + radius store filter over the
# stores.earth_point GiST index (idx_stores_earth_point). Additive hunk:
# town membership comes from the real cjena.store_town mapping (issue #15),
# the optional radius narrows it with earth_box() + earth_distance(), the
# documented GiST-compatible form (measured: Bitmap Index Scan on
# idx_stores_earth_point; the bare `<->` distance predicate does not use it).
# Issue #130: towns WITHOUT store_town mapping rows used to return 0 stores
# even with a radius; when (and only when) the town has coordinates and
# genuinely has NO store_town mapping rows, the endpoint falls back to a
# purely geospatial earth_box/earth_distance query around the town centre
# (same GiST form).
# Issue #181: "the mapping query is empty" is NOT the fallback condition —
# a chains=/radius_km filter can empty it while mapping rows exist. Mapping
# existence is checked independently (EXISTS on the town row), so filtered
# towns return the filtered (empty) result instead of far-away fallback
# stores labelled source:"town_radius".
# Issue #863: the fallback ALSO fires for thin-coverage towns — mapping
# rows exist, but none is grocery-type (the Buzin shape: kiosks/newsstands
# only). The client's honest adoption check (source === "town_radius",
# #315/#829) then adopts the radius-widened rows; towns that already have
# grocery coverage keep the unchanged source:"store_town" response.
# --------------------------------------------------------------------------

MAX_RADIUS_KM = 50.0

# Issue #863: store_type values that never price a grocery basket —
# newsstand kiosks and petrol-station post offices. Mirrors the client-side
# denylist of the #829 fix (web/lib/api.ts NON_GROCERY_STORE_TYPES), so
# server and client agree on what "grocery coverage" means. Conservative
# DENYLIST: any store_type not listed here — including unknown/NULL — counts
# as usable grocery coverage, so the fallback is never fabricated from an
# unclassified row (a town with one unclassified store stays "store_town").
NON_GROCERY_STORE_TYPES = ("kiosk", "benzinska_postaja")


def _empty_to_none(v: Any) -> Any:
    """#783: `?radius_km=` (empty, or whitespace-only) means "no radius given".

    FastAPI/pydantic coerce the empty string to a float and answer 422; a
    client that clears a filter field should get the unfiltered list instead.
    Anything else passes through untouched, so `abc`, `0` and `>50` still 422
    via the Query(gt=0, le=MAX_RADIUS_KM) constraints.
    """
    if isinstance(v, str) and not v.strip():
        return None
    return v


@router.get(
    "/stores/",
    summary="Stores in a town, optionally within a radius (public)",
)
async def stores_by_town(
    town: str = Query(
        ...,
        min_length=1,
        max_length=100,
        description="Town slug (from GET /v2/towns/)",
    ),
    radius_km: Annotated[
        float | None,
        Query(
            gt=0,
            le=MAX_RADIUS_KM,
            description="Keep only stores within this many km of the town centre "
            "(uses the stores.earth_point GiST index; stores without coordinates "
            "are excluded when a radius is given)",
        ),
        BeforeValidator(_empty_to_none),
    ] = None,
    chains: str | None = Query(None, description="Comma-separated chain codes"),
    limit: int = Query(
        200,
        ge=1,
        le=MAX_STORES_PER_TOWN,
        description=f"Page size, 1..{MAX_STORES_PER_TOWN} (default 200; "
        "hard row cap per issue #188)",
    ),
    offset: int = Query(
        0,
        ge=0,
        description="Rows to skip (pagination offset, issue #188)",
    ),
) -> dict[str, Any]:
    """GET /v2/stores/?town=<slug>[&radius_km=<km>] — issue #17.

    Returns only stores mapped to the requested town via `cjena.store_town`
    (the real mapping, never upstream's substring city match). With
    `radius_km`, the result is further narrowed to stores within that many
    kilometres of the town centre, computed with `earth_distance` and bounded
    by `earth_box` so the planner can use the GiST index on
    `stores.earth_point`. Stores with a NULL `earth_point` cannot be verified
    inside the radius and are excluded when a radius is given (same rule as
    upstream's geolocation filter). `distance_m` is the great-circle distance
    to the town centre in metres (null only when no radius was requested).

    Issue #130 fallback: some towns have NO `cjena.store_town` mapping rows
    at all (e.g. Gornji Bogićevci), so the mapping-first query above returns
    0 stores even when the town centre is surrounded by stores. When — and
    only when — the town genuinely has NO mapping rows AND the town has
    coordinates, the endpoint falls back to a purely geospatial query: every
    store within the requested radius of the town centre (or within
    `MAX_RADIUS_KM` when no radius was requested), selected via
    `earth_box`/`earth_distance` around the town's lat/lon. The response
    gains the additive keys `source` ("store_town" or "town_radius") and
    `radius_applied_km` (the radius actually used), so clients can tell
    which path produced the rows.

    Issue #181: mapping existence is checked INDEPENDENTLY of the
    `chains=`/`radius_km` filters (an `EXISTS` flag on the town row), so a
    filter that merely excludes every mapped store no longer triggers the
    fallback — e.g. `?town=zagreb&chains=<chain with no Zagreb mapping>`
    returns the filtered (empty) result with `source: "store_town"`, never
    far-away fallback stores. Only a town with zero mapping rows at all
    falls back.

    Issue #863 (thin-coverage towns): the fallback ALSO fires when the town
    HAS mapping rows but none of them is grocery-type — every mapped store
    has a `store_type` in :data:`NON_GROCERY_STORE_TYPES` (kiosk /
    benzinska_postaja; the Buzin shape: 13 kiosk + 4 prodavaonica rows that
    price no basket). The town query carries one extra EXISTS flag
    (`town_has_grocery_mapping`, computed WITHOUT the chains=/radius_km
    filters, like `town_has_mapping`); when it is false and the town has
    coordinates, the geospatial fallback runs and the response keeps the
    same `source: "town_radius"` / `radius_applied_km` semantics. Towns with
    any grocery-type mapped store keep the unchanged `source: "store_town"`
    response. The predicate is a conservative denylist mirroring the
    client-side #829 fix: unknown/NULL `store_type` counts as usable
    coverage, so a widening is never fabricated from an unclassified row.

    Issue #188 (S2) — bounded rows + pagination: at most `limit` rows are
    returned per request (default 200, hard cap 2000 rows); `offset` skips
    rows so clients can page through a town or radius. The response carries
    the additive keys `offset`, `has_more` (true when more matching rows
    exist beyond this page) and `total` (all matching rows for the
    request's town/radius/chain filters, independent of limit/offset).
    Every pre-existing key (`count`, `limit`, `stores`, `source`, ...) and
    all row values are unchanged for clients that ignore the new keys.
    """
    # Issue #181: resolve the town AND, in the same query, whether it has
    # ANY cjena.store_town mapping rows (EXISTS is independent of the
    # chains=/radius_km filters applied below). The #130 geospatial fallback
    # must fire only for genuinely unmapped towns, so a filter that excludes
    # every mapped store must not trigger it.
    # Issue #863: the same query also computes whether the town has ANY
    # GROCERY-type mapping row (denylist NON_GROCERY_STORE_TYPES, applied to
    # public.stores.type through the same chains/stores joins the mapping
    # query uses — a mapping row whose store is not imported does not count
    # as coverage, matching the client's `imported` gate). Like
    # `town_has_mapping`, it is computed WITHOUT the chains=/radius_km
    # filters. A pool that does not provide the flag (in-memory test doubles
    # predating #863) is treated as grocery-covered, so the pre-#863
    # behaviour is preserved for them.
    town_row = await _v2db().fetchrow(
        f"""
        WITH town_scope AS ({_town_settlements_sql("SELECT * FROM cjena.towns WHERE slug = $2")})
        SELECT t.id, t.slug, t.name, t.municipality, t.county, t.lat, t.lon,
               EXISTS (
                   SELECT 1
                   FROM cjena.store_town st
                   WHERE st.town_slug IN (SELECT slug FROM town_scope)
               ) AS town_has_mapping,
               EXISTS (
                   SELECT 1
                   FROM cjena.store_town st2
                   JOIN public.chains c2 ON c2.code::text = st2.chain_code
                   JOIN public.stores s2 ON s2.chain_id = c2.id
                        AND s2.code::text = st2.store_code
                   WHERE st2.town_slug IN (SELECT slug FROM town_scope)
                     AND (s2.type IS NULL
                          OR lower(s2.type) <> ALL($1::text[]))
               ) AS town_has_grocery_mapping
        FROM cjena.towns t
        WHERE t.slug = $2
        """,
        list(NON_GROCERY_STORE_TYPES),
        town,
    )
    if town_row is None:
        raise HTTPException(status_code=404, detail=f"Town '{town}' not found")
    town_lat = _f(town_row["lat"])
    town_lon = _f(town_row["lon"])
    if radius_km is not None and (town_lat is None or town_lon is None):
        raise HTTPException(
            status_code=422,
            detail=f"Town '{town}' has no coordinates; radius_km needs lat/lon",
        )
    chain_filter = _parse_chain_param(chains)
    radius_m = radius_km * 1000.0 if radius_km is not None else None
    rows = await _v2db().fetch(
        f"""
        WITH town_scope AS ({_TOWN_SETTLEMENTS_BY_SLUG})
        SELECT s.id AS store_id,
               c.code AS chain_code,
               s.code AS store_code,
               -- cjena-hr#896: NULLIF so an empty-string type (the Müller
               -- shape: public.stores.type='' for all 95 rows) serves as a
               -- null "unknown" instead of a misleading "". The REAL
               -- 'prodavaonica' value lives only in the enrichment CSV / the
               -- 2026-12-08 crawl, not in the live DB — serving it needs a
               -- data backfill (reported as a follow-up), not a projection
               -- change. NULLIF only touches '' rows, so every non-empty
               -- type passes through byte-identical.
               NULLIF(s.type, '') AS store_type,
               -- cjena-hr#896: fall back column-by-column to the
               -- cjena.store_town mapping row this query already joins. For
               -- the Müller shape public.stores carries NULL address/city/
               -- zipcode (the crawl that fed the live import had them empty)
               -- while cjena.store_town carries the real street + city (95/95
               -- rows, method 'city'). public.stores stays authoritative
               -- where present, so no existing row changes — only the NULLs
               -- fill. (Same column-by-column fallback direction as the
               -- GET /v2/basket/ query above, which already does
               -- COALESCE(s.address, st.address).)
               --
               -- The mapping-table columns are read via to_jsonb(st)->>col
               -- rather than a bare st.col: the offline/scratch test doubles
               -- (tests/test_radius_spatial.py et al.) create MINIMAL
               -- cjena.store_town mirrors that carry only some of these
               -- columns, and a bare reference to a missing column is a
               -- hard UndefinedColumnError. to_jsonb(st)->>col yields NULL
               -- for a column the mirror does not have, so COALESCE simply
               -- falls through to the public.stores value — identical
               -- behaviour on the full production schema, no error on a
               -- minimal mirror. (Verified identical on the live DB.)
               COALESCE(s.address, to_jsonb(st)->>'address') AS address,
               COALESCE(s.city, to_jsonb(st)->>'city') AS city,
               COALESCE(s.zipcode, NULLIF(to_jsonb(st)->>'zipcode', '')) AS zipcode,
               s.lat, s.lon,
               earth_distance(s.earth_point, ll_to_earth($4, $5)) AS distance_m,
               count(*) OVER () AS total_count
        FROM cjena.store_town st
        JOIN cjena.towns t ON t.slug = st.town_slug
        JOIN public.chains c ON c.code::text = st.chain_code
        JOIN public.stores s ON s.chain_id = c.id AND s.code::text = st.store_code
        WHERE st.town_slug IN (SELECT slug FROM town_scope)
          AND ($2::text[] IS NULL OR st.chain_code = ANY($2::text[]))
          AND ($3::double precision IS NULL OR (
                s.earth_point IS NOT NULL
                AND s.earth_point && earth_box(ll_to_earth($4, $5), $3)
                AND earth_distance(s.earth_point, ll_to_earth($4, $5)) <= $3))
        ORDER BY (earth_distance(s.earth_point, ll_to_earth($4, $5)) IS NULL),
                 earth_distance(s.earth_point, ll_to_earth($4, $5)),
                 c.code, s.code
        LIMIT $6 OFFSET $7
        """,
        town,
        chain_filter,
        radius_m,
        town_lat,
        town_lon,
        limit,
        offset,
    )
    source = "store_town"
    radius_applied_km = radius_km
    if (
        town_lat is not None
        and town_lon is not None
        # Issue #181: fall back ONLY when the town genuinely has no mapping
        # rows OR (issue #863) no GROCERY-type mapping row. Both flags come
        # from the town query above and are computed WITHOUT the
        # chains=/radius_km filters, so a filter that excluded every mapped
        # store leaves the (filtered) result standing instead of leaking
        # far-away fallback rows — for grocery-covered towns. The unmapped
        # branch keeps the pre-#863 `not rows` guard, so an in-memory pool
        # that does not provide the flags (pre-#863 test doubles: missing
        # flags are treated as unmapped / grocery-covered) keeps the exact
        # pre-#863 behaviour.
        and (
            (not town_row.get("town_has_mapping") and not rows)
            or town_row.get("town_has_grocery_mapping") is False
        )
    ):
        # Issue #130: the town has no store_town mapping rows. Issue #863:
        # or it has rows but none is grocery-type (every mapped store is a
        # kiosk / benzinska_postaja — the Buzin shape). Either way, fall
        # back to the geospatial query around the town centre — the same
        # earth_box / earth_distance form, so the GiST index is still used.
        # The town's own non-grocery mapped rows are replaced by the
        # radius-widened list (same response shape as the #130 fallback);
        # `source: "town_radius"` flags it distinctly for the client's
        # adoption check (#315/#829).
        source = "town_radius"
        radius_applied_km = radius_km if radius_km is not None else MAX_RADIUS_KM
        radius_m = radius_applied_km * 1000.0
        rows = await _v2db().fetch(
            """
            SELECT s.id AS store_id,
                   c.code AS chain_code,
                   s.code AS store_code,
                   s.type AS store_type,
                   s.address, s.city, s.zipcode, s.lat, s.lon,
                   earth_distance(s.earth_point, ll_to_earth($2, $3)) AS distance_m,
                   count(*) OVER () AS total_count
            FROM public.stores s
            JOIN public.chains c ON c.id = s.chain_id
            WHERE s.earth_point IS NOT NULL
              AND s.earth_point && earth_box(ll_to_earth($2, $3), $1)
              AND earth_distance(s.earth_point, ll_to_earth($2, $3)) <= $1
              AND ($4::text[] IS NULL OR c.code::text = ANY($4::text[]))
            ORDER BY earth_distance(s.earth_point, ll_to_earth($2, $3)),
                     c.code, s.code
            LIMIT $5 OFFSET $6
            """,
            radius_m,
            town_lat,
            town_lon,
            chain_filter,
            limit,
            offset,
        )
    # Issue #188: `total_count` is a window count over the page query's full
    # row space (computed before LIMIT/OFFSET), so it needs no second query
    # and stays exact for whichever path ran — mapping or #130 fallback.
    # In-memory test doubles that predate #188 do not provide the column;
    # they fall back to the page length (has_more then False).
    total = (
        int(rows[0]["total_count"]) if rows and "total_count" in rows[0] else len(rows)
    )
    stores = []
    for r in rows:
        d = dict(r)
        d.pop("total_count", None)
        d["chain_name"] = chain_display_name(d["chain_code"])
        d["lat"] = _f(d["lat"])
        d["lon"] = _f(d["lon"])
        d["distance_m"] = _f(d["distance_m"])
        stores.append(d)
    return {
        "town": town,
        "town_name": town_row["name"],
        "radius_km": radius_km,
        "count": len(stores),
        "limit": limit,
        "stores": stores,
        # Additive (issue #130): which path produced the rows and the
        # radius actually applied (MAX_RADIUS_KM when the fallback ran
        # without an explicit radius_km).
        "source": source,
        "radius_applied_km": radius_applied_km,
        # Additive (issue #188): pagination indicators. `count` stays the
        # page length (unchanged semantics); `total` is the full matching
        # row count, independent of limit/offset.
        "offset": offset,
        "has_more": offset + len(stores) < total,
        "total": total,
    }


# --------------------------------------------------------------------------
# Issue #89 (owner ask): two-store basket plan — F7/F8 of GOAL.md
# --------------------------------------------------------------------------


class BasketPlanItem(BaseModel):
    """One requested basket line.

    Typed loosely ON PURPOSE: ``ean``/``qty`` stay ``Any`` so pydantic never
    coerces them. Each line's qty is validated in the endpoint BEFORE any
    duplicate-EAN summing (issue #40 / audit F09-S2) and mapped to 400; the
    vendored optimiser then rejects malformed MERGED quantities with
    ValueError/TypeError, which this endpoint also maps to 400. Pydantic 422
    is reserved for structural body errors only (missing ``town``, ``items``
    not a list).

    ``qty`` is genuinely OPTIONAL (cjena-hr#842): an OMITTED qty defaults to
    1 — the same contract GET /v2/basket/ already documents for its lines
    ("qty must be an integer (optional, default 1)", service/basket_lines.py).
    An explicitly-sent ``"qty": null`` is NOT an omission: it stays a 400
    (the #40 audit wording, locked by tests/test_basket_qty_40.py), so the
    endpoint can tell "client left it out" from "client sent null". The
    distinction is made with ``model_fields_set`` below, not with the field
    default, precisely so the two cases stay separable.
    """

    ean: Any = None
    qty: Any = None


class BasketPlanRequest(BaseModel):
    town: str = Field(min_length=1, max_length=200)
    items: list[BasketPlanItem]


@router.post(
    "/basket/plan/",
    summary="Basket plan — one, two or three stores, cheapest (public)",
)
async def basket_plan(payload: BasketPlanRequest) -> dict[str, Any]:
    """Where to buy the whole basket in one town: one store, two, three, or none.

    Owner ask (issue bureksirovic-web/cjena-hr#89; GOAL.md features F7/F8):
    - F7 — only stores that stock EVERY basket item compete for "single";
      a store missing items can never be cheapest (the optimiser skips
      incomplete stores entirely, mirroring GET /v2/basket/'s ranking rule).
    - F8 — a two-store visit is offered ONLY when the split saves enough to
      be worth a second trip (see the threshold below); ties and losses fall
      back to "single". The frontend maps single/none to hiding the section
      ("never render najjeftinije over an empty set").

    Familiarity threshold (issue bureksirovic-web/cjena-hr#147): a live case
    recommended a two-store visit saving €0.15. A two-store visit is now
    RECOMMENDED only when its saving is >= max(€2.00, 5 % of the best
    single-store total) (`min_saving_required_eur` in the response); below
    that the recommendation stays "single" and the note says how much a
    second visit would have saved. COMPLETION claims (no single store can
    finish the basket) are exempt — there is no single total to take 5 % of.
    A three-store visit is also evaluated and recommended only when it beats
    the best two-store visit by the same threshold. `three_store`,
    `three_store_reason` and `min_saving_required_eur` are ADDITIVE response
    fields; when the three-store visit is recommended, `recommendation` is
    the issue #9 / GOAL F8 value "multi" (the optimiser's internal name for
    the same case is "three_store" — the vendored contract in
    `service/basket_opt.py`, locked by its test suite; the mapping to the
    public response value happens here and nowhere else).

    Contract (agreed seam, web/lib/api.ts getTwoStorePlan):
    - duplicate EANs are summed SERVER-SIDE (normalised via normalize_barcode,
      first-seen order preserved); every line's qty is validated BEFORE the
      summing (issue #40 / audit F09-S2: int-only, >= 1, <= MAX_BASKET_LINE_QTY)
      and a malformed qty anywhere is a 400, never silently dropped — the
      optimiser then validates every merged value; an OMITTED qty defaults to
      1 (cjena-hr#842), while an explicit "qty": null stays a 400;
    - prices come from the SAME COALESCE(special_price, regular_price) path
      (`_latest_prices` / `_EFF`) as GET /v2/basket/;
    - `degraded: true` means the data is partial (thin coverage or no single
      store completes the basket) — a degraded two-store plan is still a real
      offer and must be rendered with its `note` and coverage counts;
    - unknown EANs are reported (`unknown_eans`), not fatal;
    - an empty basket is valid and yields recommendation "none".

    Issue cjena-hr#130 (GOAL F2 "never an empty page"): a town with NO
    stores of its own used to answer recommendation "none" even when stores
    were a few km away (live case: gornji-bogicevci — 0 store_town rows,
    coords present, 26 geocoded stores within 15 km). The endpoint now
    widens to a geospatial radius search around the town centre when — and
    only when — the town's own store list is empty AND the town has
    coordinates: first within PLAN_WIDEN_RADIUS_KM (15 km), then within
    PLAN_WIDEN_RADIUS_MAX_KM (30 km) with `radius_widened: true`. The
    response gains the ADDITIVE keys `store_source` ("store_town" or
    "town_radius"), `radius_km` (the widening radius applied, null when the
    town's own stores were used) and `radius_widened` (true only when the
    15 km ring was empty and 30 km was used) — safe for old frontends. The
    widened set goes through the same #180 nearest-MAX_PLAN_STORES cap.

    Bounded: raw body ≤ 1000 entries (seam cap), distinct items ≤ 50 (same
    as GET /v2/basket/), optimizer input ≤ 80 stores per town (cjena-hr#180:
    over-cap towns are computed on the 80 stores nearest the town centre —
    deterministic tie-break by store_id; 400 only when the town has no
    coordinates to rank by), one town, per-store latest price on or before
    today, statement_timeout applies, rate limiter inherited from the router.
    The optimizer itself runs in a worker thread (asyncio.to_thread) so its
    O(S^2*I) CPU work never blocks the event loop.
    """
    if len(payload.items) > MAX_PLAN_RAW_ITEMS:
        raise HTTPException(
            status_code=400,
            detail=f"Basket is limited to {MAX_PLAN_RAW_ITEMS} raw entries",
        )

    t = await _resolve_town(payload.town)
    if t is None:
        raise HTTPException(status_code=404, detail=f"Town '{payload.town}' not found")

    # Sum duplicate EANs server-side. Each line's qty is validated BEFORE
    # any summing (issue #40 / audit F09-S2): the optimiser only ever sees
    # MERGED values, so a garbage individual qty (non-int, bool, < 1, absurdly
    # large) used to disappear into a valid-looking sum (0 + 5 = 5) or sail
    # through unbounded (no upper bound existed). The first occurrence's qty
    # is still kept UNTOUCHED (no arithmetic); only genuine duplicates are
    # added, and the optimiser remains the final validator of the merged
    # basket. Error wording mirrors service/basket_opt.py's own messages so
    # clients see one consistent vocabulary for qty rejections.
    basket: dict[Any, Any] = {}
    try:
        for item in payload.items:
            ean = item.ean
            # cjena-hr#842: an OMITTED qty defaults to 1 — the contract GET
            # /v2/basket/ already documents for its lines. An explicitly-sent
            # "qty": null is NOT an omission and stays a 400 (the #40 audit
            # wording), so "left out" and "sent null" remain separable via
            # model_fields_set rather than via the field default.
            if "qty" not in item.model_fields_set:
                qty = 1
            else:
                qty = item.qty
            if isinstance(qty, bool) or not isinstance(qty, int):
                raise ValueError(
                    f"quantity for ean {ean!r} must be an int, got {type(qty).__name__}"
                )
            if qty < 1:
                raise ValueError(f"quantity for ean {ean!r} must be >= 1, got {qty}")
            if qty > MAX_BASKET_LINE_QTY:
                raise ValueError(
                    f"quantity for ean {ean!r} must be <= {MAX_BASKET_LINE_QTY}, "
                    f"got {qty}"
                )
            # cjena-hr#609: keep the raw value when normalize_barcode returns
            # None (the `or ean` fallback every other call site uses —
            # _parse_eans and the product/history lookups). Without it a
            # pseudo-EAN the normaliser rejects would collapse to key None
            # and the optimiser would answer 400 "basket ean must be a
            # non-empty string, got None" instead of reporting the EAN.
            key: Any = (
                (normalize_barcode(ean) or ean) if isinstance(ean, str) and ean else ean
            )
            if key in basket:
                basket[key] = basket[key] + qty
            else:
                basket[key] = qty
    except (TypeError, ValueError) as exc:  # unhashable ean, or bad qty
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if len(basket) > MAX_BASKET_ITEMS:
        raise HTTPException(
            status_code=400,
            detail=f"Basket is limited to {MAX_BASKET_ITEMS} items",
        )

    # Same store-scoping query as GET /v2/basket/ (town → store_town → chains
    # → stores), no chain filter. st.lat/st.lon ride along ONLY to rank the
    # nearest-MAX_PLAN_STORES subset for over-cap towns (cjena-hr#180); the
    # pre-#130 response fields are unchanged, so the plan logic for towns
    # with their own stores is untouched (the #130 keys store_source /
    # radius_km / radius_widened are additive).
    store_rows = [
        dict(r)
        for r in await _v2db().fetch(
            f"""
            WITH scope AS ({_TOWN_SETTLEMENTS_BY_SLUG})
            SELECT s.id AS store_id, c.code AS chain_code, s.code AS store_code,
                   COALESCE(s.address, st.address) AS address,
                   s.type AS store_type,
                   COALESCE(st.lat, s.lat) AS lat, COALESCE(st.lon, s.lon) AS lon
            FROM cjena.store_town st
            JOIN public.chains c ON c.code = st.chain_code
            JOIN public.stores s ON s.chain_id = c.id AND s.code = st.store_code
            WHERE st.town_slug IN (SELECT slug FROM scope)
              AND ($2::text[] IS NULL OR c.code = ANY($2::text[]))
            ORDER BY c.code, s.code
            """,
            payload.town,
            None,
        )
    ]
    # store_town can map the same physical store more than once (Zagreb has
    # two rows for tommy:10142 — store_keys "tommy:10142" and "tommy:10142#2"
    # — both resolving to public.stores.id 701). The optimiser rejects
    # duplicate store_ids, so collapse to one row per store_id (first wins;
    # the duplicate rows are identical in every field read here). The
    # data-level duplicate mapping row is filed as cjena-crawler#10.
    seen_store_ids: set[str] = set()
    deduped_store_rows = []
    for r in store_rows:
        sid = str(r["store_id"])
        if sid not in seen_store_ids:
            seen_store_ids.add(sid)
            deduped_store_rows.append(r)
    store_rows = deduped_store_rows
    store_meta = {str(r["store_id"]): r for r in store_rows}

    # Issue cjena-hr#130 (GOAL F2 "never an empty page"): when the town has
    # NO stores of its own, widen to a geospatial radius search around the
    # town centre — the same earth_box/earth_distance form as the #181
    # stores fallback, so the GiST index on stores.earth_point is used.
    # 15 km first; when that ring is empty, 30 km with `radius_widened`
    # set. Towns without coordinates cannot widen (previous behaviour:
    # "none"); a town WITH its own stores never widens (#180/#147/#89
    # behaviour untouched). The widened set is bounded by
    # MAX_STORES_PER_TOWN here and then goes through the #180
    # nearest-MAX_PLAN_STORES cap below, exactly like a mapped set.
    store_source = "store_town"
    plan_radius_km: float | None = None
    radius_widened = False
    if not store_rows and t.get("lat") is not None and t.get("lon") is not None:
        town_lat = _f(t["lat"])
        town_lon = _f(t["lon"])
        for radius_km, widened in (
            (PLAN_WIDEN_RADIUS_KM, False),
            (PLAN_WIDEN_RADIUS_MAX_KM, True),
        ):
            radius_rows = await _v2db().fetch(
                """
                SELECT s.id AS store_id, c.code AS chain_code, s.code AS store_code,
                       s.address AS address, s.type AS store_type,
                       s.lat AS lat, s.lon AS lon
                FROM public.stores s
                JOIN public.chains c ON c.id = s.chain_id
                WHERE s.earth_point IS NOT NULL
                  AND s.earth_point && earth_box(ll_to_earth($2, $3), $1)
                  AND earth_distance(s.earth_point, ll_to_earth($2, $3)) <= $1
                ORDER BY earth_distance(s.earth_point, ll_to_earth($2, $3)),
                         c.code, s.code
                LIMIT $4
                """,
                radius_km * 1000.0,
                town_lat,
                town_lon,
                MAX_STORES_PER_TOWN,
            )
            if radius_rows:
                store_rows = [dict(r) for r in radius_rows]
                store_meta = {str(r["store_id"]): r for r in store_rows}
                store_source = "town_radius"
                plan_radius_km = radius_km
                radius_widened = widened
                break

    # Issue cjena-hr#180: bound the optimizer input explicitly. The pair scan
    # is O(S^2*I); past MAX_PLAN_STORES distinct stores the plan is computed
    # on a bounded subset — bounded CPU (80 × items) without breaking demo
    # towns like Zagreb (~702 mapped stores), where a hard 400 would make
    # the frontend hide the plan.
    # Issue cjena-hr#247: the subset is selected by COMPLETE-basket price
    # FIRST (selection runs right after the price lookup below, reusing
    # price_index — no extra query). The optimiser only scores stores
    # carrying EVERY basket item for the "single" recommendation (rule F7),
    # so the pre-#247 distance-only cap silently dropped the true cheapest
    # complete store (live case: Zagreb — GET /v2/basket/ ranked Konzum
    # Aleja Javora 2A at 8.20 € cheapest, while the plan answered Spar at
    # 8.40 € because Konzum fell outside the 80-nearest subset). Stores
    # carrying every requested EAN are ranked by that store's basket total
    # (tie-break: squared distance to the town centre, then store_id);
    # incomplete stores can never win "single", so they only fill remaining
    # slots by distance (ties by store_id). When NO store is complete — or
    # the basket cannot be priced — selection degenerates to the pre-#247
    # nearest-MAX_PLAN_STORES rule exactly. Deterministic; the ≤80 bound,
    # the response contract and the 400-only-when-no-town-coords behaviour
    # are unchanged. Towns within the cap never reach this block.
    over_cap = len(store_rows) > MAX_PLAN_STORES
    if over_cap:
        town_lat, town_lon = t.get("lat"), t.get("lon")
        if town_lat is None or town_lon is None:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Town '{payload.town}' has {len(store_rows)} stores and no "
                    f"coordinates; a basket plan is limited to "
                    f"{MAX_PLAN_STORES} stores"
                ),
            )

    # Resolve EANs → product ids → chain_products → latest prices, reusing
    # the exact lookup path of GET /v2/basket/ (incl. _EFF COALESCE rule).
    ean_keys = [e for e in basket if isinstance(e, str)]
    prod_rows = await _v2db().fetch(
        "SELECT id, ean FROM public.products WHERE ean = ANY($1::text[])", ean_keys
    )
    ean_by_product = {r["id"]: r["ean"] for r in prod_rows}
    found_eans = {r["ean"] for r in prod_rows}
    unknown_eans = [e for e in basket if isinstance(e, str) and e not in found_eans]

    cp_rows = await _v2db().fetch(
        """
        SELECT id, chain_id, product_id FROM public.chain_products
        WHERE product_id = ANY($1::int[])
        """,
        list(ean_by_product.keys()),
    )
    ean_by_cp = {r["id"]: ean_by_product.get(r["product_id"]) for r in cp_rows}

    today = dt.date.today()
    store_ids = [r["store_id"] for r in store_rows]
    price_rows: list[dict[str, Any]] = []
    if ean_by_cp:
        price_rows = await _latest_prices(list(ean_by_cp.keys()), today, store_ids)

    # (store_id, ean) → eff_price of the CHEAPEST row; a missing key means
    # "not carried". cjena-crawler#36: duplicate keys (several retailer codes
    # mapping to one global product) are resolved deterministically by
    # _cheapest_price_rows instead of the old last-row-wins overwrite.
    price_index: dict[tuple[int, str], Any] = {
        key: _f(row["eff_price"])
        for key, row in _cheapest_price_rows(price_rows, ean_by_cp).items()
    }

    if over_cap:
        # cjena-hr#247: price-first selection on the over-cap subset, using
        # price_index (zero extra queries). "Complete" mirrors the optimiser
        # rule exactly: a price for EVERY basket EAN, with a non-NULL
        # effective price (missing key or NULL = not carried, F7).
        str_eans = [e for e in basket if isinstance(e, str)]
        qty_priced = all(
            isinstance(q, int) and not isinstance(q, bool) for q in basket.values()
        )
        totals: dict[Any, float] = {}
        if str_eans and len(str_eans) == len(basket) and qty_priced:
            for sr in store_rows:
                sid = sr["store_id"]
                carried = {
                    ean: price_index[(sid, ean)]
                    for ean in basket
                    if (sid, ean) in price_index and price_index[(sid, ean)] is not None
                }
                if len(carried) == len(basket):
                    totals[sid] = sum(
                        price_index[(sid, ean)] * basket[ean] for ean in basket
                    )

        def _dist2(sr: dict[str, Any]) -> float:
            lat, lon = sr.get("lat"), sr.get("lon")
            if lat is None or lon is None:
                return float("inf")  # unrankable stores go last
            # Town coords are non-None here: the 400 check above rejects
            # over-cap towns without coordinates before any query runs.
            return (float(lat) - float(t["lat"])) ** 2 + (
                float(lon) - float(t["lon"])
            ) ** 2

        complete = [sr for sr in store_rows if sr["store_id"] in totals]
        incomplete = [sr for sr in store_rows if sr["store_id"] not in totals]
        # Complete stores first by basket total (tie: distance, then id);
        # incomplete stores can never win "single", so they only fill the
        # remaining slots by distance. With no complete stores this is
        # exactly the pre-#247 nearest-MAX_PLAN_STORES ordering.
        complete.sort(
            key=lambda sr: (totals[sr["store_id"]], _dist2(sr), sr["store_id"])
        )
        incomplete.sort(key=lambda sr: (_dist2(sr), sr["store_id"]))
        store_rows = (complete + incomplete)[:MAX_PLAN_STORES]
        store_meta = {str(r["store_id"]): r for r in store_rows}

    store_prices = [
        StorePrices(
            store_id=str(sr["store_id"]),
            name=sr["address"] or sr["store_code"] or "",
            chain_code=sr["chain_code"],
            prices={
                ean: price_index[(sr["store_id"], ean)]
                for ean in basket
                if (sr["store_id"], ean) in price_index
            },
        )
        for sr in store_rows
    ]

    try:
        # Issue cjena-hr#180: the optimizer is pure CPU (O(S^2*I) pair scan,
        # O(S^3*I) three-store scan) and synchronous. Run it in a worker
        # thread so a single request cannot block the event loop; the input
        # is bounded above (MAX_PLAN_STORES / MAX_BASKET_ITEMS) and the call
        # is deterministic, so the response is unchanged.
        # cjena-crawler#219: for an over-cap town the optimiser only sees
        # the MAX_PLAN_STORES subset, so its "carried by no store" note is
        # scoped to the considered stores — the unscoped claim is false
        # when a carrying store sits outside the subset (GET /v2/basket/
        # prices the item there for the same as_of).
        result = await asyncio.to_thread(
            optimize_basket, store_prices, basket, store_set_capped=over_cap
        )
    except (ValueError, TypeError) as exc:  # malformed qty/ean/price → 400
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Issue bureksirovic-web/cjena-hr#131 (part 1): a 1-item cart needs no
    # split, so the optimiser's thin-coverage phrasing ("coverage too thin
    # ... only 1 of 1 basket items (100%)") is a contradiction — 100 % of
    # the cart IS carried, there is simply nothing to divide. When the
    # basket is exactly 1 item AND a store carries it (recommendation
    # "single"), replace the note with the plain sentence and clear the
    # degraded flag: a 1-item cart is not "degraded coverage", it is "no
    # split possible". Honest degraded semantics kept: when NO store
    # carries the item the recommendation is "none" — a genuine gap — so
    # degraded stays True and the explanatory note stays. A still-present
    # 1-item pair/three_store block keeps its honest untrustworthy_reason;
    # the frontend hides both (recommendation is "single", never pair).
    if (
        result.basket_size == 1
        and result.recommendation == "single"
        and result.single is not None
    ):
        result = dataclasses.replace(
            result, note=ONE_ITEM_NO_SPLIT_NOTE, degraded=False
        )

    def _store_ref(store_id: str) -> dict[str, Any]:
        meta = store_meta.get(store_id, {})
        chain = meta.get("chain_code", "")
        return {
            "store_id": store_id,
            "store_code": meta.get("store_code"),
            "address": meta.get("address"),
            "chain": chain,
            "chain_name": chain_display_name(chain),
            # Issue cjena-hr#800: every store object the plan returns
            # (single, pair.store_a/store_b, three_store.store_a/b/c) carries
            # the REAL store_type from public.stores.type, so the F7
            # petrol-station filter can distinguish store types from the plan
            # alone. `.get` keeps test doubles that predate the column honest
            # ("unknown type" stays null, never invented).
            "store_type": meta.get("store_type"),
        }

    single_out = None
    if result.single is not None:
        single_out = {
            **_store_ref(result.single.store_id),
            "total": _f(result.single.total),
        }

    pair_out = None
    if result.pair is not None:
        p = result.pair
        pair_out = {
            "store_a": _store_ref(p.store_a_id),
            "store_b": _store_ref(p.store_b_id),
            "total": _f(p.total),
            "saving_vs_single": _f(p.saving_vs_single),
            "trustworthy": p.trustworthy,
            "untrustworthy_reason": p.untrustworthy_reason,
            "split": [
                {
                    "ean": line.ean,
                    "store_id": line.store_id,
                    "store_name": line.store_name,
                    "unit_price": _f(line.unit_price),
                    "qty": line.qty,
                    "line_total": _f(line.line_total),
                }
                for line in p.split
            ],
        }

    three_store_out = None
    if result.three_store is not None:
        t3 = result.three_store
        three_store_out = {
            "store_a": _store_ref(t3.store_a_id),
            "store_b": _store_ref(t3.store_b_id),
            "store_c": _store_ref(t3.store_c_id),
            "total": _f(t3.total),
            "saving_vs_single": _f(t3.saving_vs_single),
            "improvement_vs_pair": _f(t3.improvement_vs_pair),
            "trustworthy": t3.trustworthy,
            "untrustworthy_reason": t3.untrustworthy_reason,
            "split": [
                {
                    "ean": line.ean,
                    "store_id": line.store_id,
                    "store_name": line.store_name,
                    "unit_price": _f(line.unit_price),
                    "qty": line.qty,
                    "line_total": _f(line.line_total),
                }
                for line in t3.split
            ],
        }

    return {
        "town": payload.town,
        "town_name": t["name"],
        "as_of": today.isoformat(),
        "items_requested": len(payload.items),
        "basket_size": result.basket_size,
        "stores_considered": result.stores_considered,
        "unknown_eans": unknown_eans,
        # Issue #9 / GOAL F8: the response value for a recommended
        # three-store visit is "multi" (the issue's name). The optimiser's
        # canonical value is "three_store" (vendored contract); the mapping
        # lives here only — the optimiser and its tests are unchanged.
        "recommendation": (
            "multi" if result.recommendation == "three_store" else result.recommendation
        ),  # "multi" | "pair" | "single" | "none"
        "degraded": result.degraded,
        "note": result.note,
        "single": single_out,
        "single_reason": result.single_reason,
        "pair": pair_out,
        "pair_reason": result.pair_reason,
        # Additive fields (issue #147): the three-store option and the
        # familiarity threshold actually applied. Safe for old frontends.
        "three_store": three_store_out,
        "three_store_reason": result.three_store_reason,
        "min_saving_required_eur": _f(result.min_saving_required_eur),
        # Additive fields (issue #130, GOAL F2): which store set produced
        # the plan and whether the radius was widened. `radius_km` is null
        # when the town's own stores were used; `radius_widened` is true
        # only when the 15 km ring was empty and 30 km was applied. Safe
        # for old frontends.
        "store_source": store_source,
        "radius_km": plan_radius_km,
        "radius_widened": radius_widened,
        "coverage": {
            "basket_size": result.coverage.basket_size,
            "comparable_items": result.coverage.comparable_items,
            "coverage_fraction": _f(result.coverage.coverage_fraction),
            "thin": result.coverage.thin,
            "per_item": [
                {
                    "ean": ic.ean,
                    "stores_with_price": ic.stores_with_price,
                    "chains_with_price": ic.chains_with_price,
                    "comparable": ic.comparable,
                }
                for ic in result.coverage.per_item
            ],
        },
        "rule": (
            "F7: only stores stocking EVERY item compete for 'single' — a "
            "store missing items is never cheapest. F8/#147: a two-store "
            "visit is recommended only when it saves >= max(€2.00, 5 % of "
            "the best single-store total) (min_saving_required_eur); below "
            "that the answer stays 'single'. A three-store visit is "
            "recommended only when it beats the best two-store visit by the "
            "same threshold. Completion claims (no single store finishes "
            "the basket) are exempt from the threshold."
        ),
    }


# --------------------------------------------------------------------------
# Issue bureksirovic-web/cjena-hr#893: village vs city — "is the trip to
# the nearest town worth it for my shopping list?"
# --------------------------------------------------------------------------

#: Issue #893: candidate towns are ranked by store count and the top
#: MAX_COMPARE_TOWNS are compared.
MAX_COMPARE_TOWNS = 3


def _compare_trip_cap_stores(
    store_rows: list[dict[str, Any]],
    price_index: dict[tuple[int, str], float | None],
    basket: dict[str, int],
    town_lat: float | None,
    town_lon: float | None,
) -> list[dict[str, Any]]:
    """Bound the optimizer input at MAX_PLAN_STORES, price-first (#247 rule).

    Mirrors the over-cap selection in POST /basket/plan/: stores carrying
    EVERY basket item are ranked by their basket total first (a complete
    store can win the trip; an incomplete one can never be "best single"),
    ties broken by squared distance to the town centre then store_id;
    incomplete stores fill the remaining slots by distance. Stores without
    coordinates rank last (distance inf). Deterministic.
    """

    def _dist2(sr: dict[str, Any]) -> float:
        lat, lon = sr.get("lat"), sr.get("lon")
        if lat is None or lon is None or town_lat is None or town_lon is None:
            return float("inf")
        return (float(lat) - town_lat) ** 2 + (float(lon) - town_lon) ** 2

    totals: dict[Any, float] = {}
    for sr in store_rows:
        sid = sr["store_id"]
        carried: dict[str, float] = {
            ean: price
            for ean in basket
            if (price := price_index.get((sid, ean))) is not None
        }
        if len(carried) == len(basket):
            totals[sid] = sum(carried[ean] * basket[ean] for ean in basket)

    complete = [sr for sr in store_rows if sr["store_id"] in totals]
    incomplete = [sr for sr in store_rows if sr["store_id"] not in totals]
    complete.sort(key=lambda sr: (totals[sr["store_id"]], _dist2(sr), sr["store_id"]))
    incomplete.sort(key=lambda sr: (_dist2(sr), sr["store_id"]))
    return (complete + incomplete)[:MAX_PLAN_STORES]


# ---------------------------------------------------------------------------
# Response models for GET /basket/compare-trip (Luna BLOCK, cjena-hr PR
# #1522 finding 2): the generated client schema was a bare
# `{ [key: string]: unknown }`, so hr clients could not type-check the trip
# totals, missing items, travel cost or savings. These models declare the
# ACTUAL response shape of ``basket_compare_trip`` — every field the
# endpoint returns, typed as it really is (EUR/km floats via _f, None stays
# None, never fabricated). Inline here, matching the file's existing style
# (OfferLocation and friends).
# ---------------------------------------------------------------------------


class CompareTripStoreRef(BaseModel):
    """One store named in the response (the reference half of a single or
    pair option)."""

    store_id: str = Field(description="Internal store id.")
    store_code: str | None = Field(
        default=None, description="Store code, when the catalog knows it."
    )
    address: str | None = Field(
        default=None, description="Store address, when the catalog knows it."
    )
    chain: str = Field(description="Chain code of the store.")
    chain_name: str = Field(description="Human-readable chain display name.")
    store_type: str | None = Field(
        default=None,
        description="The REAL public.stores.type (cjena-hr#800: null stays "
        "null, never invented).",
    )


class CompareTripSingleStore(CompareTripStoreRef):
    """The best store that carries the ENTIRE basket, plus its total."""

    total: float = Field(description="Basket total in EUR at this store.")


class CompareTripMissingItem(BaseModel):
    """A basket item NO store of the town carries — reported BY NAME
    (#893), never silently dropped."""

    ean: str = Field(description="EAN barcode of the missing item.")
    name: str | None = Field(
        default=None, description="Product name, when the catalog knows it."
    )


class CompareTripTownCoverage(BaseModel):
    """Store-coverage counts for one town (stores with vs without coords)."""

    stores_considered: int = Field(description="Stores considered for this town.")
    stores_with_coords: int = Field(
        description="Of those, the stores that HAVE coordinates."
    )


class CompareTripSplitLine(BaseModel):
    """Where one basket item is bought in the best two-store visit."""

    ean: str = Field(description="EAN barcode of the item.")
    store_id: str = Field(description="Store of the pair that supplies this item.")
    store_name: str = Field(description="Name/address of that store.")
    unit_price: float = Field(description="Unit price in EUR.")
    qty: int = Field(description="Quantity from the basket.")
    line_total: float = Field(description="qty × unit_price, in EUR.")


class CompareTripPair(BaseModel):
    """The best eligible two-store visit for a city, if one exists."""

    store_a: CompareTripStoreRef = Field(description="First store of the pair.")
    store_b: CompareTripStoreRef = Field(description="Second store of the pair.")
    total: float = Field(description="Pair total in EUR (exact arithmetic).")
    trustworthy: bool = Field(
        description="False when basket coverage is too thin for the saving "
        "claim to mean anything."
    )
    untrustworthy_reason: str | None = Field(
        default=None, description="Why the pair is untrustworthy, when it is."
    )
    split: list[CompareTripSplitLine] = Field(
        description="Which store buys which item, in basket order."
    )


class CompareTripLocalTown(BaseModel):
    """The local town — the baseline of the comparison, never an option."""

    slug: str = Field(description="Town slug.")
    name: str = Field(description="Town name.")
    centroid: list[float] = Field(
        description="[lat, lon] centroid: the mean of the stores that HAVE "
        "coordinates, falling back to the town row's coordinates."
    )
    store_source: Literal["store_town", "town_radius"] = Field(
        description="How the local stores were resolved: the store_town "
        "mapping, or the geospatial radius widening (storeless town, #607)."
    )
    stores_considered: int = Field(description="Local stores considered.")
    stores_with_coords: int = Field(
        description="Of those, the stores that HAVE coordinates."
    )


class CompareTripLocalOption(BaseModel):
    """The local (village) side of the comparison."""

    single: CompareTripSingleStore | None = Field(
        default=None,
        description="Best single local store carrying the ENTIRE basket, with "
        "its total; None when no local store is complete (never fabricated).",
    )
    single_reason: str | None = Field(
        default=None, description="Why there is no local single option."
    )
    missing_items: list[CompareTripMissingItem] = Field(
        description="Basket items NO local store carries, by name."
    )
    coverage: CompareTripTownCoverage = Field(
        description="Local store coverage (stores with vs without coords)."
    )


class CompareTripOptionTown(BaseModel):
    """The candidate (city) town of one option."""

    slug: str = Field(description="Town slug.")
    name: str = Field(description="Town name.")
    store_count: int = Field(description="Stores mapped to this town.")
    stores_with_coords: int = Field(
        description="Of those, the stores that HAVE coordinates."
    )


class CompareTripOption(BaseModel):
    """One candidate-city option: what the trip there costs and saves."""

    town: CompareTripOptionTown = Field(description="The candidate town.")
    straight_km: float = Field(
        description="Straight-line distance from the local centroid, km."
    )
    road_km: float = Field(
        description="Road distance (straight-line × 1.3 road factor), km."
    )
    travel_km: float = Field(
        description="Driven distance for this visit (× 2 when round_trip)."
    )
    travel_cost: float = Field(
        description="EUR cost of the drive: travel_km × km_cost."
    )
    single: CompareTripSingleStore | None = Field(
        default=None,
        description="Best single store in this town carrying the ENTIRE "
        "basket, with its total; None when none is complete.",
    )
    single_reason: str | None = Field(
        default=None, description="Why there is no single option in this town."
    )
    pair: CompareTripPair | None = Field(
        default=None,
        description="Best two-store visit in this town, if one exists.",
    )
    pair_reason: str | None = Field(
        default=None, description="Why there is no pair option in this town."
    )
    best_total: float | None = Field(
        default=None,
        description="Best total in this town (single or pair, whichever is "
        "cheaper); None when the town cannot supply the basket.",
    )
    net_saving: float | None = Field(
        default=None,
        description="NET SAVING = local_total - city_total - travel_cost, in "
        "EUR; None whenever a total is unknown (never a fabricated claim). "
        "Negative means the trip does not pay.",
    )
    missing_items: list[CompareTripMissingItem] = Field(
        description="Basket items NO store of this town carries, by name."
    )
    coverage: CompareTripTownCoverage = Field(
        description="Town store coverage (stores with vs without coords)."
    )


class CompareTripExcludedTown(BaseModel):
    """A town WITH stores but NO coordinates anywhere: signalled, never
    given a wrong distance (acceptance criterion 2 of #893)."""

    slug: str = Field(description="Town slug.")
    name: str = Field(description="Town name.")
    store_count: int = Field(description="Stores mapped to this town.")


class CompareTripSummaryCoverage(BaseModel):
    """Coverage counts for the whole comparison."""

    basket_size: int = Field(description="Number of basket items (deduped EANs).")
    towns_considered: int = Field(
        description="Towns considered: the local town plus every option."
    )
    towns_without_coords: int = Field(
        description="Towns signalled in excluded_towns_without_coords."
    )
    stores_considered: int = Field(
        description="Distinct stores across every town considered."
    )


class CompareTripResponse(BaseModel):
    """Response of GET /v2/basket/compare-trip (#893): is the drive to a
    bigger town's supermarkets worth it? Concrete types for the totals,
    missing items, travel cost and savings (Luna BLOCK, cjena-hr#1522)."""

    local_town: CompareTripLocalTown = Field(description="The local baseline town.")
    local: CompareTripLocalOption = Field(
        description="The local side: best single store, missing items, coverage."
    )
    options: list[CompareTripOption] = Field(
        description="Candidate-city options, ranked by store count (top "
        "MAX_COMPARE_TOWNS), each with travel cost and net saving."
    )
    excluded_towns_without_coords: list[CompareTripExcludedTown] = Field(
        description="Towns with stores but no coordinates: signalled, never "
        "given a wrong distance (the UI hides their card)."
    )
    unknown_eans: list[str] = Field(
        description="Basket EANs the catalog does not know (missing "
        "everywhere, reported not fatal)."
    )
    radius_km: float = Field(description="Candidate-town radius used, road km.")
    km_cost: float = Field(description="EUR per km driven used.")
    round_trip: bool = Field(description="Whether the driven distance is doubled.")
    coverage: CompareTripSummaryCoverage = Field(
        description="Coverage counts for the whole comparison."
    )
    rule: str = Field(
        description="Plain-language statement of the comparison rule (#893)."
    )


@router.get(
    "/basket/compare-trip",
    summary="Village vs city: is the trip to the nearest town worth it? (public)",
    response_model=CompareTripResponse,
)
async def basket_compare_trip(
    town: str = Query(..., description="Local town slug (required)"),
    eans: str = Query(..., description="Comma-separated EAN barcodes"),
    radius_km: float = Query(
        DEFAULT_RADIUS_KM, description="Candidate-town radius in road km (max 500)"
    ),
    km_cost: float = Query(
        float(DEFAULT_KM_COST), description="EUR per km driven (max 10.00)"
    ),
    round_trip: bool = Query(True, description="Double the one-way road distance"),
) -> dict[str, Any]:
    """Is the drive to a bigger town's supermarkets worth it? (#893).

    Inputs: the local town, the basket (comma-separated EANs, same shape as
    GET /v2/basket/), radius_km (road km, default 40), km_cost (EUR/km,
    default 0.20) and round_trip (default true).

    Candidate towns: every town WITH AT LEAST ONE STORE whose centroid is
    within radius_km by straight-line distance × 1.3 road factor, ranked by
    store count, top MAX_COMPARE_TOWNS (the local town itself is the
    baseline, never a candidate; 0-store towns are skipped even when the
    town row's own coordinates fall inside the radius, S2-1). A town's centroid is the mean of its stores that HAVE
    coordinates; a town with no store coordinates falls back to the town
    row's own coordinates; a town with neither is SIGNALLED (listed in
    ``excluded_towns_without_coords``) instead of given a wrong distance —
    the UI hides its card (acceptance criterion 2). A local town with no
    coordinates at all answers 400 for the same reason.

    Per option: the best single store (F7: complete coverage only) and its
    total; for each city also the best two-store split; travel km and cost;
    and the NET SAVING ``local_total - city_total - travel_cost`` — None
    (never fabricated) when the local basket has no complete store or the
    city cannot supply the basket. Items missing at an option are reported
    BY NAME (``missing_items``), never silently dropped.

    Coverage is reported: stores with vs without coordinates, towns
    considered, EANs unknown to the catalog (``unknown_eans``).

    Bounded: ≤ MAX_BASKET_ITEMS items, ≤ MAX_PLAN_STORES stores scored per
    town (#247 price-first selection beyond the cap), radius ≤ 500 km,
    km_cost ≤ 10.00, town 404, statement_timeout applies. Read-only.
    """
    ean_list = _parse_eans(eans)
    if not ean_list:
        raise HTTPException(status_code=400, detail="At least one EAN is required")
    if len(ean_list) > MAX_BASKET_ITEMS:
        raise HTTPException(
            status_code=400,
            detail=f"Basket is limited to {MAX_BASKET_ITEMS} items",
        )
    # S2-2 (#893): `<= 0` and `> MAX` are BOTH False for NaN, so the old
    # pair of checks let Decimal("NaN") through into comparisons → 500.
    # `not (0 < x <= MAX)` rejects NaN, inf and out-of-range in one test.
    if not (0 < radius_km <= MAX_TRIP_RADIUS_KM):
        raise HTTPException(
            status_code=400,
            detail=f"radius_km must be a finite number > 0 and <= {MAX_TRIP_RADIUS_KM}",
        )
    if not (0 < km_cost <= float(MAX_KM_COST)):
        raise HTTPException(
            status_code=400,
            detail=(f"km_cost must be a finite number > 0 and <= {float(MAX_KM_COST)}"),
        )
    basket: dict[str, int] = {e: 1 for e in ean_list}
    km_cost_dec = Decimal(str(km_cost))
    radius_dec = Decimal(str(radius_km))

    # -- local town ----------------------------------------------------------
    # Town resolution reuses the #186 town-first lookup path: the mapping
    # row (with its store_town EXISTS flag) first; the storeless-town
    # geospatial widening (_radius_widen_stores) only when the town has NO
    # mapping rows at all — the same rule _product_store_scope applies for
    # search (#607/#186), no duplicated resolution logic.
    t = await _resolve_town_with_mapping(town)
    if t is None:
        raise HTTPException(status_code=404, detail=f"Town '{town}' not found")

    store_rows = [
        dict(r)
        for r in await _v2db().fetch(
            f"""
            WITH scope AS ({_TOWN_SETTLEMENTS_BY_SLUG})
            SELECT s.id AS store_id, c.code AS chain_code, s.code AS store_code,
                   COALESCE(s.address, st.address) AS address,
                   s.type AS store_type,
                   COALESCE(st.lat, s.lat) AS lat, COALESCE(st.lon, s.lon) AS lon
            FROM cjena.store_town st
            JOIN public.chains c ON c.code = st.chain_code
            JOIN public.stores s ON s.chain_id = c.id AND s.code = st.store_code
            WHERE st.town_slug IN (SELECT slug FROM scope)
            ORDER BY c.code, s.code
            """,
            town,
        )
    ]
    # store_town can map the same physical store more than once (cjena-crawler#113):
    # collapse to one row per store_id, first wins — the rule GET /v2/basket/ and
    # POST /v2/basket/plan/ already apply.
    seen_store_ids: set[str] = set()
    deduped_store_rows = []
    for r in store_rows:
        sid = str(r["store_id"])
        if sid not in seen_store_ids:
            seen_store_ids.add(sid)
            deduped_store_rows.append(r)
    store_rows = deduped_store_rows

    store_source = "store_town"
    if not store_rows and not t.get("town_has_mapping"):
        # Storeless town (#607 F2): widen to the geospatial radius search,
        # exactly like POST /basket/plan/ does.
        widened_rows, _w_radius, _w_widened = await _radius_widen_stores(t)
        if widened_rows:
            store_rows = [dict(r) for r in widened_rows]
            store_source = "town_radius"

    local_centroid = town_centroid(
        ((r.get("lat"), r.get("lon")) for r in store_rows),
        (t.get("lat"), t.get("lon")),
    )
    if local_centroid is None:
        # Acceptance criterion 2: no coordinates anywhere → signal, never a
        # wrong distance. The UI hides the trip card on this 400.
        raise HTTPException(
            status_code=400,
            detail=(
                f"Town '{town}' has no coordinates (neither its stores nor the "
                f"town row); a trip comparison cannot compute distances"
            ),
        )

    # -- candidate towns -----------------------------------------------------
    # One cheap query over the towns table + the store_town mapping: per-town
    # store count, the mean of the coordinates of its stores that HAVE both
    # (NULL when none do), and the town row's own coordinates as the
    # fallback. The mapping table is written cjena."store_town" (quoted) so
    # this probe does not contain the bare cjena.store_town substring the
    # #562 test double keys on (same reason as _resolve_town_with_mapping).
    cand_rows = [
        dict(r)
        for r in await _v2db().fetch(
            """
            SELECT t.slug, t.name, t.lat AS town_lat, t.lon AS town_lon,
                   COALESCE(sc.store_count, 0) AS store_count,
                   sc.stores_with_coords, sc.coord_lat_avg, sc.coord_lon_avg
            FROM cjena.towns t
            LEFT JOIN (
                SELECT st.town_slug,
                       count(DISTINCT s.id) AS store_count,
                       count(DISTINCT s.id) FILTER (
                           WHERE COALESCE(st.lat, s.lat) IS NOT NULL
                             AND COALESCE(st.lon, s.lon) IS NOT NULL
                       ) AS stores_with_coords,
                       avg(COALESCE(st.lat, s.lat)) FILTER (
                           WHERE COALESCE(st.lat, s.lat) IS NOT NULL
                             AND COALESCE(st.lon, s.lon) IS NOT NULL
                       ) AS coord_lat_avg,
                       avg(COALESCE(st.lon, s.lon)) FILTER (
                           WHERE COALESCE(st.lat, s.lat) IS NOT NULL
                             AND COALESCE(st.lon, s.lon) IS NOT NULL
                       ) AS coord_lon_avg
                FROM cjena."store_town" st
                JOIN public.chains c ON c.code = st.chain_code
                JOIN public.stores s ON s.chain_id = c.id AND s.code = st.store_code
                GROUP BY st.town_slug
            ) sc ON sc.town_slug = t.slug
            """
        )
    ]

    candidates: list[dict[str, Any]] = []
    towns_without_coords: list[dict[str, Any]] = []
    for r in cand_rows:
        if r["slug"] == town:
            continue  # the local town is the baseline, never a candidate
        if not r["store_count"]:
            # S2-1 (#893): a 0-store town has nothing to compare even when
            # the town row's own coordinates fall inside radius_km — skip it
            # instead of offering an option with an empty store list.
            continue
        # The centroid rule (issue #893): stores WITH coordinates first,
        # the town row's coordinates as fallback — town_centroid() owns
        # that rule; the SQL average of the town's store coordinates IS
        # that average, so it is passed as the single store coordinate.
        store_coords = (
            [(r["coord_lat_avg"], r["coord_lon_avg"])]
            if r["coord_lat_avg"] is not None and r["coord_lon_avg"] is not None
            else []
        )
        centroid = town_centroid(store_coords, (r["town_lat"], r["town_lon"]))
        if centroid is None:
            if r["store_count"] > 0:
                towns_without_coords.append(
                    {
                        "slug": r["slug"],
                        "name": r["name"],
                        "store_count": r["store_count"],
                    }
                )
            continue
        straight = haversine_km(local_centroid[0], local_centroid[1], *centroid)
        road = road_km(straight)
        if road > radius_dec:
            continue
        candidates.append(
            {
                "slug": r["slug"],
                "name": r["name"],
                "store_count": r["store_count"],
                "stores_with_coords": r["stores_with_coords"],
                "straight_km": straight,
                "road_km": road,
            }
        )

    # Acceptance-criterion-2 signal: towns that HAVE stores but no
    # coordinates at all are named (bounded), so the UI knows they were
    # skipped for a real reason, not silently dropped.
    towns_without_coords.sort(key=lambda x: (-x["store_count"], x["slug"]))
    towns_without_coords = towns_without_coords[:10]

    # Ranked by store count (issue #893), deterministic tie-break by slug.
    candidates.sort(key=lambda c: (-c["store_count"], c["slug"]))
    candidates = candidates[:MAX_COMPARE_TOWNS]

    # -- stores + prices for every town considered ---------------------------
    town_store_rows: dict[str, list[dict[str, Any]]] = {town: store_rows}
    for c in candidates:
        rows = [
            dict(r)
            for r in await _v2db().fetch(
                """
                SELECT s.id AS store_id, c.code AS chain_code, s.code AS store_code,
                       COALESCE(s.address, st.address) AS address,
                       s.type AS store_type,
                       COALESCE(st.lat, s.lat) AS lat, COALESCE(st.lon, s.lon) AS lon
                FROM cjena.store_town st
                JOIN public.chains c ON c.code = st.chain_code
                JOIN public.stores s ON s.chain_id = c.id AND s.code = st.store_code
                WHERE st.town_slug = $1
                ORDER BY c.code, s.code
                """,
                c["slug"],
            )
        ]
        seen: set[str] = set()
        deduped = []
        for r in rows:
            sid = str(r["store_id"])
            if sid not in seen:
                seen.add(sid)
                deduped.append(r)
        town_store_rows[c["slug"]] = deduped

    all_store_ids = sorted(
        {r["store_id"] for rows in town_store_rows.values() for r in rows}
    )
    prod_rows = await _v2db().fetch(
        "SELECT id, ean, name FROM public.products WHERE ean = ANY($1::text[])",
        ean_list,
    )
    ean_by_product = {r["id"]: r["ean"] for r in prod_rows}
    name_by_ean = {r["ean"]: r["name"] for r in prod_rows}
    found_eans = {r["ean"] for r in prod_rows}
    unknown_eans = [e for e in ean_list if e not in found_eans]

    cp_rows = await _v2db().fetch(
        """
        SELECT id, chain_id, product_id FROM public.chain_products
        WHERE product_id = ANY($1::int[])
        """,
        list(ean_by_product.keys()),
    )
    ean_by_cp = {r["id"]: ean_by_product.get(r["product_id"]) for r in cp_rows}

    today = dt.date.today()
    price_rows: list[dict[str, Any]] = []
    if ean_by_cp and all_store_ids:
        price_rows = await _latest_prices(list(ean_by_cp.keys()), today, all_store_ids)
    price_index: dict[tuple[int, str], float | None] = {
        key: _f(row["eff_price"])
        for key, row in _cheapest_price_rows(price_rows, ean_by_cp).items()
    }

    def _missing_items(slug: str) -> list[dict[str, Any]]:
        """Basket items NO store of this town carries — by name, never
        silently dropped (#893). Unknown EANs are missing everywhere."""
        per_store = [
            {e: price_index.get((r["store_id"], e)) for e in basket}
            for r in town_store_rows[slug]
        ]
        return [
            {"ean": ean, "name": name_by_ean.get(ean) or None}
            for ean in items_missing(basket, per_store)
        ]

    def _town_coverage(slug: str) -> dict[str, Any]:
        rows = town_store_rows[slug]
        return {
            "stores_considered": len(rows),
            "stores_with_coords": sum(
                1 for r in rows if r.get("lat") is not None and r.get("lon") is not None
            ),
        }

    # -- local option (best single store; #893 asks single + total only) ----
    local_rows = store_rows
    # cjena-crawler#219: record whether the optimiser will only see a capped
    # subset, so its uncarryable note is scoped to the considered stores.
    local_capped = len(local_rows) > MAX_PLAN_STORES
    if local_capped:
        local_rows = _compare_trip_cap_stores(
            local_rows, price_index, basket, *local_centroid
        )
    local_prices = [
        StorePrices(
            store_id=str(sr["store_id"]),
            name=sr["address"] or sr["store_code"] or "",
            chain_code=sr["chain_code"],
            prices={
                e: price_index[(sr["store_id"], e)]
                for e in basket
                if (sr["store_id"], e) in price_index
            },
        )
        for sr in local_rows
    ]
    try:
        # cjena-crawler#219: over-cap towns score a MAX_PLAN_STORES subset,
        # so the uncarryable note is scoped to the considered stores.
        local_opt = await asyncio.to_thread(
            optimize_basket,
            local_prices,
            basket,
            max_triple_stores=1,
            store_set_capped=local_capped,
        )
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    local_total: Decimal | None = (
        local_opt.single.total if local_opt.single is not None else None
    )

    def _store_ref(slug: str, store_id: str) -> dict[str, Any]:
        meta = next(
            (r for r in town_store_rows[slug] if str(r["store_id"]) == store_id), {}
        )
        chain = meta.get("chain_code", "")
        return {
            "store_id": store_id,
            "store_code": meta.get("store_code"),
            "address": meta.get("address"),
            "chain": chain,
            "chain_name": chain_display_name(chain),
            # Issue cjena-hr#800: the REAL public.stores.type rides along
            # (null stays null, never invented).
            "store_type": meta.get("store_type"),
        }

    local_out: dict[str, Any] = {
        "single": (
            {
                **_store_ref(town, local_opt.single.store_id),
                "total": _f(local_opt.single.total),
            }
            if local_opt.single is not None
            else None
        ),
        "single_reason": local_opt.single_reason,
        "missing_items": _missing_items(town),
        "coverage": _town_coverage(town),
    }

    # -- city options ---------------------------------------------------------
    options: list[dict[str, Any]] = []
    for c in candidates:
        slug = c["slug"]
        rows = town_store_rows[slug]
        scored_rows = rows
        # cjena-crawler#219: same scoping as the local option — the candidate
        # town's pair_reason must not claim an absolute over a capped subset.
        city_capped = len(rows) > MAX_PLAN_STORES
        if city_capped:
            # The candidate ranking already used the SQL store-coordinate
            # aggregate; the tie-break distance needs a point — recompute
            # with the same town_centroid rule (same result, shared code).
            town_centroid_pt = town_centroid(
                ((r.get("lat"), r.get("lon")) for r in rows), None
            )
            scored_rows = _compare_trip_cap_stores(
                rows, price_index, basket, *(town_centroid_pt or (None, None))
            )
        city_prices = [
            StorePrices(
                store_id=str(sr["store_id"]),
                name=sr["address"] or sr["store_code"] or "",
                chain_code=sr["chain_code"],
                prices={
                    e: price_index[(sr["store_id"], e)]
                    for e in basket
                    if (sr["store_id"], e) in price_index
                },
            )
            for sr in scored_rows
        ]
        try:
            # cjena-crawler#219: over-cap candidate towns score a
            # MAX_PLAN_STORES subset; scope the uncarryable note to it.
            opt = await asyncio.to_thread(
                optimize_basket,
                city_prices,
                basket,
                max_triple_stores=1,
                store_set_capped=city_capped,
            )
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        city_total: Decimal | None = None
        if opt.single is not None:
            city_total = opt.single.total
        if opt.pair is not None and (city_total is None or opt.pair.total < city_total):
            city_total = opt.pair.total

        driven = travel_km(c["road_km"], round_trip)
        cost = travel_cost(driven, km_cost_dec)
        saving = net_saving(local_total, city_total, cost)

        options.append(
            {
                "town": {
                    "slug": slug,
                    "name": c["name"],
                    "store_count": c["store_count"],
                    "stores_with_coords": c["stores_with_coords"],
                },
                "straight_km": quant_km(c["straight_km"]),
                "road_km": c["road_km"],
                "travel_km": driven,
                "travel_cost": cost,
                "single": (
                    {
                        **_store_ref(slug, opt.single.store_id),
                        "total": _f(opt.single.total),
                    }
                    if opt.single is not None
                    else None
                ),
                "single_reason": opt.single_reason,
                "pair": (
                    {
                        "store_a": _store_ref(slug, opt.pair.store_a_id),
                        "store_b": _store_ref(slug, opt.pair.store_b_id),
                        "total": _f(opt.pair.total),
                        "trustworthy": opt.pair.trustworthy,
                        "untrustworthy_reason": opt.pair.untrustworthy_reason,
                        "split": [
                            {
                                "ean": line.ean,
                                "store_id": line.store_id,
                                "store_name": line.store_name,
                                "unit_price": _f(line.unit_price),
                                "qty": line.qty,
                                "line_total": _f(line.line_total),
                            }
                            for line in opt.pair.split
                        ],
                    }
                    if opt.pair is not None
                    else None
                ),
                "pair_reason": opt.pair_reason,
                "best_total": _f(city_total),
                "net_saving": _f(saving),
                "missing_items": _missing_items(slug),
                "coverage": _town_coverage(slug),
            }
        )

    # JSON-safe km/money floats (Decimal → float, None passes through).
    for o in options:
        o["straight_km"] = _f(o["straight_km"])
        o["road_km"] = _f(o["road_km"])
        o["travel_km"] = _f(o["travel_km"])
        o["travel_cost"] = _f(o["travel_cost"])

    return {
        "local_town": {
            "slug": town,
            "name": t["name"],
            "centroid": [local_centroid[0], local_centroid[1]],
            "store_source": store_source,
            **_town_coverage(town),
        },
        "local": local_out,
        "options": options,
        "excluded_towns_without_coords": towns_without_coords,
        "unknown_eans": unknown_eans,
        "radius_km": radius_km,
        "km_cost": km_cost,
        "round_trip": round_trip,
        "coverage": {
            "basket_size": len(basket),
            "towns_considered": 1 + len(options),
            "towns_without_coords": len(towns_without_coords),
            "stores_considered": len(all_store_ids),
        },
        "rule": (
            "#893: candidate towns are those within radius_km by straight-line "
            "distance × 1.3 road factor, ranked by store count, top "
            f"{MAX_COMPARE_TOWNS}; the local town is the baseline, never a "
            "candidate. Town centroids are the mean of the stores that HAVE "
            "coordinates, falling back to the town row's coordinates; towns "
            "with neither are signalled in excluded_towns_without_coords "
            "(the UI hides their card), never given a wrong distance. "
            "net_saving = local_total - city_total - travel_cost, where "
            "travel_cost = road_km × (2 if round_trip else 1) × km_cost; "
            "None whenever a total is unknown (a city that cannot supply "
            "the basket gets no saving claim, never a fabricated one). "
            "Items missing at an option are listed by name in missing_items, "
            "never silently dropped. Store caps follow #180/#247 (price-first "
            "selection beyond MAX_PLAN_STORES)."
        ),
    }


@router.post(
    "/basket/lines",
    summary="Generic-line basket comparison — paste a shopping list (public)",
)
async def basket_lines(payload: BasketLinesRequest) -> dict[str, Any]:
    """Generic-line basket comparison (issue bureksirovic-web/cjena-hr#278,
    GOAL F3): POST a whole shopping list as text lines (``query``) or exact
    EANs (``ean``) and get the cheapest store per line, the single-store
    total, the F8 split and the full ranking.

    Thin route only — every rule (relevance whitelist, unit pricing,
    missing flags, ambiguity suggestions, split threshold) lives in
    ``service/basket_lines.py`` (contract comment 7493017093). Malformed
    lines are 422 with field-level errors; EAN lines bypass the relevance
    guard; a line is never silently dropped (``missing: true``).
    """
    return await basket_lines_response(payload.town, payload.lines)


# cjena-hr #602: the web frontend's primary CTA posts to
# ``POST /api/v2/basket-lines/?town=<slug>`` with body ``{lines}``
# (web/components/PasteListPanel.tsx, LIVE_URL) — a shape the frozen
# contract (/v2/basket/lines, body {town, lines}) does not cover, so the
# frontend fell back to invented mock prices. THIN alias route: same
# handler, same response shape, same 404/422 behaviour; `town` arrives as
# the required query parameter instead of a body field.


class BasketLinesAliasRequest(BaseModel):
    """POST /v2/basket-lines/ body (cjena-hr #602).

    The frozen contract's ``lines`` array, unchanged. A ``town`` key in the
    body (the frozen contract carries one) is accepted and IGNORED — the
    query parameter is the single source of truth — so a frozen-contract
    body posts to the alias unchanged.
    """

    lines: list[dict[str, Any]] = Field(..., min_length=1)


@router.post(
    "/basket-lines/",
    summary="Alias of /v2/basket/lines — town as a query parameter (public)",
)
async def basket_lines_alias(
    payload: BasketLinesAliasRequest,
    town: str = Query(
        ...,
        min_length=1,
        max_length=200,
        description="Town slug (query parameter — the frontend's #602 shape)",
    ),
    radius_km: float | None = Query(None, gt=0, le=MAX_RADIUS_KM),
) -> dict[str, Any]:
    """Alias of POST /v2/basket/lines for the frontend's #602 call shape.

    Delegates to the SAME handler (``service/basket_lines.basket_lines_response``):
    identical response shape, identical 404 (unknown town slug) and 422
    (malformed lines / missing town) behaviour. No logic lives here.
    """
    return await basket_lines_response(town, payload.lines, radius_km)
