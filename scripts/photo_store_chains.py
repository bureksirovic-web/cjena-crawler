#!/usr/bin/env python3
"""Chain product-photo crawl (issue #310, epic #306).

Downloads product photos from chain websites that publish product
metadata (``sku`` + ``image``) on their product pages, and stores them
through the shared helper (crawler/store/photo_store.py, foundation
#388 / PR #395) keyed by the chain's own EAN. Extraction prefers JSON-LD
``Product`` blocks; live chain pages may publish NO JSON-LD at all (Luna
finding, PR #473: real zoocity.hr product pages carry zero
``application/ld+json`` blocks), so the parser also reads the live inline
shape — Magento ``x-magento-init`` / dataLayer inline JSON (``sku`` /
``item_id``) and the ``og:image`` meta — before giving up:

1. ``load_sku_map`` reads the chain's SKU -> EAN map from the crawler DB
   (``chain_products`` joined to ``products``, scoped by ``chains.code``).
   Codes and EANs stay STRINGS: leading zeros are never stripped.
2. ``iter_product_urls`` reads the chain sitemap (robots-checked) and
   yields product page URLs; one level of sitemap-index expansion is
   supported (real chain sitemaps are indexes).
3. Each product page is fetched, its ``sku``/``image`` extracted
   (``parse_zoocity_product``: JSON-LD ``Product`` first, then the live
   inline shape — with same-product verification: an ambiguous page
   identity is skipped, counted ``ambiguous``, never guessed), and the
   ``sku`` matched against the chain-scoped map. Missing SKU, null
   product link or an invalid EAN skips the download (counted
   ``unmatched``).
4. Matched images are stored via ``PhotoStore.fetch`` (original + 320 px
   WebP thumbnail, progress.jsonl, resumable) under
   ``<root>/<source>/<ean>.<ext>`` with the chain's proprietary licence.
5. ``product_photo`` rows are written to the STAGING database
   (default cjena_facts_konzum), same additive pattern as
   scripts/photo_store_dryrun.py.

Network etiquette (binding decisions on #310):

* ONE strict :class:`~crawler.store.locator.LocatorHttp` is shared with
  ``PhotoStore.fetch``: ``strict_403=True`` makes a robots.txt 403 fail
  closed and marks the host blocked for the run, so a robots or content
  403 STOPS further requests to that host (run-level tracking).
* Redirects and CDN images get independent robots checks: LocatorHttp
  re-checks every hop and every new host, so an image CDN host needs its
  own robots.txt before any of its bytes are fetched.
* dm is only probed through robots-permitted public access (this runner
  uses the public sitemap + product pages); undocumented endpoints are
  skipped. Spar and Kaufland are skipped entirely: their sitemaps carry
  no deterministic SKU/EAN match (ticket evidence, 2026-12-10 photo
  inventory: "EAN on page no" for both) — see photo-chains-310-report.md.
* SSRF guard (Luna FIX verdict, PR #473): sitemap entries and image URLs
  come from remote content and can point at localhost/private/internal
  hosts. Every URL must be ``https`` on a globally-routable host
  (:func:`is_fetchable_public_url`, fail-closed) BEFORE any request;
  rejected URLs are skipped + logged, never fetched. The same check
  rides along on the shared LocatorHttp (``url_validator=``), so every
  redirect hop — including hops to internal targets — is validated
  before it is fetched. Hostnames are approved only when ALL resolved
  addresses are global, and approved hostnames are PINNED to their
  validated IP at connect time (:class:`PinnedIPTransport`), closing the
  DNS-rebinding TOCTOU (Luna VERDICT FIX, round 7, PR #473).

Safety (issue #388 constraints): writes ONLY under ``--root`` (validated
outside the repo and /tmp) and ONLY to the staging DB; the SKU-map
lookup is a read-only SELECT against the crawler DB (never prod writes).

Usage:
    uv run python scripts/photo_store_chains.py --chain zoocity
    uv run python scripts/photo_store_chains.py --chain zoocity --dry-db
    uv run python scripts/photo_store_chains.py --sku-map-file map.json
"""

from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import re
import socket
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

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
    CHAIN_IMAGE_LICENSE,
    PhotoRecord,
    PhotoStore,
    PhotoStoreError,
    is_valid_ean,
    validate_photo_root,
)
from scripts.photo_store_dryrun import write_staging_rows  # noqa: E402

logger = logging.getLogger(__name__)

#: The chain this runner implements (issue #310). Spar/Kaufland are
#: excluded (no deterministic SKU matching); dm is probe-only through
#: robots-permitted public access.
CHAIN_CODE = "zoocity"

#: ``source`` label for stored files and product_photo rows.
CHAIN_SOURCE = CHAIN_CODE

#: Zoocity publishes its product URLs through a sitemap index.
ZOOCITY_SITEMAP_URL = "https://www.zoocity.hr/sitemap.xml"

#: Read-only SKU map query: chain_products.code -> products.ean, scoped
#: by the chain code. Both columns are VARCHAR: values are used as
#: strings, so leading zeros survive. ``product_id IS NULL`` rows drop
#: out through the INNER JOIN (a null product link means no EAN).
SKU_MAP_SQL = """
SELECT cp.code AS code, p.ean AS ean
FROM chain_products cp
JOIN chains c ON c.id = cp.chain_id
JOIN products p ON p.id = cp.product_id
WHERE c.code = $1
"""

#: Chains this runner supports. Others exit with a clear message instead
#: of a silent empty run (binding decision: no deterministic matcher).
SUPPORTED_CHAINS = frozenset({CHAIN_CODE})


# -- SKU map ------------------------------------------------------------------


async def load_sku_map(conn, chain_code: str) -> dict[str, str]:
    """Return the chain's SKU -> EAN map, scoped by ``chain_code``.

    ``conn`` is an asyncpg connection (the crawler DB; read-only). Keys
    and values are STRINGS exactly as stored: a SKU ``'00123'`` keeps its
    leading zeros, and the same code under a different chain maps to a
    different EAN (the lookup is chain-scoped). Rows with a null product
    link drop out via the SQL INNER JOIN; invalid EANs are filtered here
    so a bad link can never reach ``PhotoStore.fetch``.
    """
    rows = await conn.fetch(SKU_MAP_SQL, chain_code)
    mapping: dict[str, str] = {}
    for row in rows:
        code = row["code"]
        ean = row["ean"]
        if not code or not is_valid_ean(ean):
            continue
        mapping[str(code)] = str(ean)
    return mapping


async def _load_sku_map_from_dsn(dsn: str, chain_code: str) -> dict[str, str]:
    conn = await asyncpg.connect(dsn)
    try:
        return await load_sku_map(conn, chain_code)
    finally:
        await conn.close()


# -- SSRF guard (Luna FIX verdict, PR #473) ----------------------------------

#: Numeric-only hostnames that are NOT valid IP literals (e.g. ``127.1``,
#: ``2130706433``): OS resolver shortcuts can point at loopback/private
#: targets. No real public site needs them, so they are rejected
#: fail-closed instead of being resolved by LocatorHttp.
_NUMERIC_HOST_RE = re.compile(r"\d+(?:\.\d+)*")


class UnapprovedHostError(LocatorError):
    """A URL's host is not an approved public host (SSRF guard, PR #473).

    Raised for the sitemap URL itself; product entries and image URLs are
    skipped + logged instead (see :func:`is_fetchable_public_url`)."""


def _is_global_addr(addr: str) -> bool:
    """True when ``addr`` is a globally-routable IP literal.

    Accepts the address strings ``socket.getaddrinfo`` returns (IPv4 and
    IPv6), stripping any IPv6 scope/zone suffix (``fe80::1%eth0``). A
    value that is not a parseable IP is treated as non-global (fail-closed).
    """
    try:
        return ipaddress.ip_address(addr.split("%", 1)[0]).is_global
    except ValueError:
        return False


def _resolve_hostnames(host: str) -> list[str]:
    """Resolve ``host`` to its IP addresses (fail-closed: ``[]`` on failure).

    SSRF guard (Luna finding, round 5, PR #473): a plain hostname can
    resolve to a loopback/private/link-local address, so approving it by
    name alone is not enough — the resolved addresses must be checked too.
    A DNS failure is a REJECTION (logged), never a crash: the guard is
    fail-closed, so an unresolvable host cannot be approved. Tests monkey
    patch this function for determinism; live runs use real DNS.
    """
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        logger.warning("ssrf-guard: DNS resolution failed for host %s", host)
        return []
    addrs: list[str] = []
    seen: set[str] = set()
    for info in infos:
        addr = info[4][0]
        # sockaddr is (address, port[, flowinfo, scope_id]); the address is
        # always a str — isinstance narrows it for the type checker and is
        # defensive against an unexpected non-str entry.
        if isinstance(addr, str) and addr not in seen:
            seen.add(addr)
            addrs.append(addr)
    return addrs


def is_fetchable_public_url(url: str, *, resolver=None) -> bool:
    """True only when ``url`` is safe for this crawler to fetch.

    SSRF guard (Luna finding, PR #473): sitemap ``<loc>`` entries and
    product-page image URLs come from remote content and can point at
    localhost, private-network or other unintended hosts — LocatorHttp
    would fetch them blindly. Fail-closed rejection rules:

    * scheme is not ``https`` (``http:`` cleartext, ``file:``, ``ftp:``,
      ``data:``, scheme-less ``//host/...``, ...). The lead's minimum
      bar for #310 is https-only; every URL in the live capture evidence
      is https, so nothing on this chain's path is lost;
    * missing/empty host;
    * host ``localhost`` / ``*.localhost`` (with or without trailing dot);
    * IP literal that is not globally routable: loopback (127.0.0.0/8,
      ::1), RFC1918 private (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16),
      link-local incl. cloud metadata (169.254.0.0/16, fe80::/10), IPv6
      unique-local (fc00::/7) — plus other non-global ranges (CGNAT,
      benchmarking, documentation, reserved, unspecified, IPv4-mapped);
    * numeric-only hostnames that are not valid IP literals (e.g.
      ``127.1``): resolver shortcuts can point at internal targets;
    * plain hostnames whose resolved addresses are not ALL globally
      routable (Luna findings, rounds 5 + 7, PR #473): the hostname is
      resolved with ``socket.getaddrinfo`` (or the injected ``resolver``)
      and approved ONLY when every resolved address is globally routable.
      A DNS failure resolves to ``[]`` and is therefore a rejection
      (logged, never a crash), and a MIXED public+private response is
      rejected too: the client could connect to any address in the
      response (DNS-rebinding TOCTOU), so one non-global address fails the
      whole hostname.

    DNS-rebinding mitigation (Luna VERDICT FIX, round 7, PR #473): when a
    hostname is approved, its first resolved (global) address is recorded
    in :data:`_VALIDATED_ADDRESSES`, and :class:`PinnedIPTransport` makes
    the fetch connect to that validated IP directly instead of
    re-resolving the hostname (Host header and TLS SNI stay on the
    original hostname). A hostile resolver can no longer swap in an
    internal address between guard time and connect time.
    The guard runs BEFORE any request: a rejected URL is reported
    (skipped + logged), never fetched. ``resolver`` is injectable for
    tests (``Callable[[str], list[str]] | None``); ``None`` uses real DNS.
    """
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return False
    if scheme != "https":
        return False
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        if _NUMERIC_HOST_RE.fullmatch(host):
            # Numeric-only shortcut (e.g. 127.1): not a valid IP literal.
            return False
        # Plain hostname: resolve and require EVERY address to be globally
        # routable (Luna findings, rounds 5 + 7, PR #473). A mixed
        # public+private DNS response is rejected: the client could connect
        # to any address in it (DNS-rebinding TOCTOU). DNS failure -> [] ->
        # rejected. On approval, record the first validated address so the
        # fetch pins it instead of re-resolving (PinnedIPTransport).
        resolve = resolver if resolver is not None else _resolve_hostnames
        addresses = resolve(host)
        if not addresses:
            return False
        if not all(_is_global_addr(a) for a in addresses):
            return False
        _VALIDATED_ADDRESSES[_pin_cache_key(host)] = addresses[0]
        return True
    return addr.is_global


#: hostname -> the first validated GLOBAL address recorded at guard time
#: (Luna VERDICT FIX, DNS-rebinding round 7, PR #473 / #310). A hostname is
#: recorded only when ALL its resolved addresses are globally routable;
#: :class:`PinnedIPTransport` then connects to the recorded IP instead of
#: re-resolving the hostname. The key is the IDNA ASCII form of the
#: hostname (:func:`_pin_cache_key`) so guard and transport agree on one
#: canonical key for IDN hosts. Bounded by the number of distinct hosts in
#: a run; single-threaded script, no locking needed.
_VALIDATED_ADDRESSES: dict[str, str] = {}


def _pin_cache_key(host: str) -> str:
    """IDNA ASCII (punycode) form of ``host`` — the canonical pin-cache key.

    The guard records hostnames from URL strings, where an IDN host keeps
    its unicode form, while ``str(httpx.URL)`` is punycode-encoded: without
    normalization an IDN hostname approved by the guard would not be found
    at connect time and would silently fall back to re-resolving (the
    TOCTOU this fix closes). The IDNA form is idempotent — plain-ASCII and
    already-punycode hosts map to themselves — so both sides agree on one
    key. A host the codec rejects (unencodable characters) falls back to
    the raw form: pinning degrades to pass-through for it (still guarded
    by the all-global rejection rule), never to a wrong pin."""
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


class PinnedIPTransport(httpx.BaseTransport):
    """httpx transport that pins validated hostnames to their IP (Luna
    VERDICT FIX, DNS rebinding, PR #473 / #310).

    The SSRF guard (:func:`is_fetchable_public_url`) approves a hostname
    only when ALL its resolved addresses are globally routable and records
    one of them in :data:`_VALIDATED_ADDRESSES`. This transport rewrites
    such requests to connect to the validated IP directly, so a hostile
    resolver cannot swap in an internal address between guard time and
    connect time (TOCTOU). The original ``Host`` header and TLS SNI
    (``sni_hostname`` extension, honoured by httpcore for both the SNI
    value and certificate verification) stay on the original hostname, so
    the server still sees the right virtual host and the certificate is
    verified against the hostname, not the IP. Hostnames without a
    recorded validation (IP literals, unvalidated hosts) pass through
    unchanged. The pin-cache key is the IDNA ASCII form of the hostname
    (:func:`_pin_cache_key`) so guard and transport agree on one canonical
    key for IDN hosts."""

    def __init__(self, inner: httpx.BaseTransport | None = None) -> None:
        self._inner = inner if inner is not None else httpx.HTTPTransport()

    def close(self) -> None:
        """Close the inner transport (and its connection pool)."""
        self._inner.close()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        parts = urlsplit(str(request.url))
        host = (parts.hostname or "").rstrip(".")
        pinned_ip = _VALIDATED_ADDRESSES.get(_pin_cache_key(host)) if host else None
        if pinned_ip is None:
            return self._inner.handle_request(request)
        try:
            port = parts.port
        except ValueError:
            # A port httpx accepts but urlsplit rejects (out of 0-65535):
            # fall back to pass-through rather than crash the run.
            return self._inner.handle_request(request)
        # IPv6 literals must be bracketed in a URL host component.
        host_literal = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
        netloc = f"{host_literal}:{port}" if port else host_literal
        request.url = httpx.URL(
            urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
        )
        # Keep Host (and TLS SNI) on the ORIGINAL hostname: strip userinfo
        # from the original netloc but preserve its case and port.
        original_host = parts.netloc.rsplit("@", 1)[-1]
        request.headers["Host"] = original_host
        request.extensions["sni_hostname"] = parts.hostname or host
        return self._inner.handle_request(request)


def _report_rejected(url: str, what: str) -> None:
    """Report a URL rejected by the SSRF guard (skipped, never fetched)."""
    message = f"skipped {what} (unapproved host, SSRF guard): {url}"
    logger.warning("ssrf-guard: %s", message)
    print(f"  {message}", file=sys.stderr)


def _report_malformed_loc(loc: str) -> None:
    """Report a malformed sitemap ``<loc>`` entry (skipped, never fetched).

    Luna finding, round 5 (PR #473): ``urlsplit`` raises ``ValueError`` on
    entries like ``https://[bad/``; the entry is skipped + logged instead
    of crashing the run.
    """
    message = f"skipped malformed sitemap entry (bad URL): {loc}"
    logger.warning("ssrf-guard: %s", message)
    print(f"  {message}", file=sys.stderr)


# -- sitemap ------------------------------------------------------------------


_LOC_RE = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")


def iter_product_urls(http: LocatorHttp, sitemap_url: str) -> tuple[list[str], int]:
    """Product page URLs from a sitemap, deduped, in document order.

    Returns ``(product_urls, malformed_count)``: the deduped product URLs
    and how many sitemap ``<loc>`` entries were skipped as malformed (Luna
    finding, round 5, PR #473 — ``urlsplit`` raises on entries like
    ``https://[bad/``; they are logged + counted, never crash the run).

    Every fetch (including sitemap-index sub-sitemaps) goes through
    ``LocatorHttp.get``: robots-checked per host, throttled, strict-403
    aware. One level of sitemap-index expansion is supported — real chain
    sitemaps (e.g. zoocity's sitemap.xml) are indexes over product
    sub-sitemaps; sub-sitemap entries are fetched and their locs yielded.

    SSRF guard (Luna finding, PR #473): every URL is checked with
    :func:`is_fetchable_public_url` BEFORE any request. The sitemap URL
    itself must be an approved public host (otherwise
    :class:`UnapprovedHostError`); ``<loc>`` entries pointing at
    localhost/private/internal hosts are skipped + logged, never fetched.
    """
    if not is_fetchable_public_url(sitemap_url):
        raise UnapprovedHostError(
            f"{sitemap_url}: not an approved public host (SSRF guard)"
        )
    malformed: list[str] = []
    top_locs = _locs_of(http.get_text(sitemap_url), malformed=malformed)
    urls: list[str] = []
    for loc in top_locs:
        if not is_fetchable_public_url(loc):
            _report_rejected(loc, "sitemap entry")
            continue
        if loc.lower().endswith(".xml"):
            # Sitemap-index entry: expand one level (robots-checked).
            for sub in _locs_of(http.get_text(loc), malformed=malformed):
                if not is_fetchable_public_url(sub):
                    _report_rejected(sub, "sub-sitemap entry")
                    continue
                if not sub.lower().endswith(".xml"):
                    urls.append(sub)
        else:
            urls.append(loc)
    seen: set[str] = set()
    ordered: list[str] = []
    for url in urls:
        if url not in seen:
            seen.add(url)
            ordered.append(url)
    return ordered, len(malformed)


def _locs_of(body: str, *, malformed: list[str] | None = None) -> list[str]:
    """Valid ``<loc>`` entries from a sitemap body, in document order.

    Malformed entries (``urlsplit`` raises ``ValueError``, e.g.
    ``https://[bad/``) are skipped + logged, never crash the run (Luna
    finding, round 5, PR #473). When ``malformed`` is given, the skipped
    raw entries are appended to it so the caller can count them.
    """
    locs: list[str] = []
    for m in _LOC_RE.findall(body):
        try:
            netloc = urlsplit(m).netloc
        except ValueError:
            _report_malformed_loc(m)
            if malformed is not None:
                malformed.append(m)
            continue
        if netloc:
            locs.append(m)
    return locs


# -- product page parsing ----------------------------------------------------

_SCRIPT_RE = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.DOTALL | re.IGNORECASE)
_LD_JSON_TYPE_RE = re.compile(
    r"""type\s*=\s*["']?\s*application/ld\+json\s*["']?""", re.IGNORECASE
)

# Live pages carry NO JSON-LD Product block (Luna finding, PR #473): the
# sku appears as inline page JSON — flat "sku" objects inside
# text/x-magento-init blocks and ItemList-style "item_id" in the
# dataLayer view_item event — and the product image in the og:image meta.
_XMAGINIT_TYPE_RE = re.compile(
    r"""type\s*=\s*["']?\s*text/x-magento-init\s*["']?""", re.IGNORECASE
)
_INLINE_SKU_KEYS = ("item_id", "sku")
# Key-side quotes optional and word-bounded: JSON blocks quote the key
# ("sku": "..."), the dataLayer ``view_item`` event is JavaScript with
# unquoted keys ({item_id:'BBB'}) — the regex pass must read both shapes,
# while \b keeps longer field names (e.g. "product_sku") out.
_INLINE_ITEM_ID_RE = re.compile(r"""["']?\bitem_id["']?\s*:\s*["']([^"']+)["']""")
_INLINE_SKU_RE = re.compile(r"""["']?\bsku["']?\s*:\s*["']([^"']+)["']""")
_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_OG_IMAGE_ATTR_RE = re.compile(r"""property\s*=\s*["']?og:image["']?""", re.IGNORECASE)
_META_CONTENT_RE = re.compile(r"""content\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_GALLERY_MAIN_ALT_RE = re.compile(
    r"""alt\s*=\s*["']main product photo["']""", re.IGNORECASE
)
_IMG_SRC_RE = re.compile(r"""src\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


def parse_zoocity_product(
    html: str, base_url: str | None = None
) -> tuple[str | None, str | None, bool]:
    """Return ``(sku, image_url, ambiguous)`` from the page's metadata.

    Either value is None when absent; the function NEVER raises on
    malformed metadata — a broken JSON-LD block is skipped like a missing
    one, so the caller counts the page as safely unmatched instead of
    failing. ``sku`` is kept as the published string (leading zeros are
    preserved; a JSON number loses them at the source, which is the
    chain's own data loss, not ours). ``image`` may be a string, a list
    (schema.org allows arrays and ImageObject entries) or an ImageObject
    dict; relative URLs are resolved against ``base_url``.

    Extraction order: the JSON-LD ``Product`` block first (the guide's
    binding fixture is the contract; the sku and image must come from the
    SAME ``Product`` object — Luna finding 2, PR #473), then the live
    inline shape for pages that publish NO complete JSON-LD pair (Luna
    finding, PR #473).

    The inline fallback must prove SAME-PRODUCT pairing (Luna finding,
    round 4, PR #473): picking the first inline sku and the page-level
    ``og:image`` independently could pair one product's SKU with another
    product's photo. The fallback therefore collects ALL distinct inline
    sku/item_id identities and ALL distinct page-level image candidates
    (``og:image`` metas, else the gallery's "main product photo" imgs)
    and accepts the pair ONLY when:

    * exactly one sku identity AND exactly one image candidate exist, and
    * when the page also publishes JSON-LD Products, the single inline
      identity MATCHES one of their skus (verification that the
      page-level image belongs to the SKU's product).

    Otherwise the third return value is ``True`` (ambiguous): more than
    one identity, or a conflict with the JSON-LD identity. The caller
    must SKIP such pages (count them ambiguous, store nothing) instead of
    risking a wrong-product photo. Zero identities on a side simply means
    no metadata there (counted unmatched, not ambiguous). Malformed
    inline JSON is skipped with the same fail-soft style as malformed
    JSON-LD.
    """
    sku: str | None = None
    image: str | None = None
    ambiguous = False
    jsonld_products: list[dict] = []
    for attrs, content in _SCRIPT_RE.findall(html):
        if not _LD_JSON_TYPE_RE.search(attrs):
            continue
        try:
            data = json.loads(content)
        except ValueError:
            # Malformed JSON-LD: skip this block, keep scanning.
            continue
        products = _product_objects(data)
        jsonld_products.extend(products)
        for obj in products:
            # Pair from the SAME object only (Luna finding 2, PR #473):
            # combining a sku from one Product object with an image from
            # another would store the wrong product's photo under a
            # matched EAN. Objects missing either field are skipped and
            # the scan continues; if no object carries both, the inline
            # fallback below applies (with same-product verification).
            obj_sku = _string_field(obj.get("sku"))
            obj_image = _image_url(obj.get("image"))
            if obj_sku is not None and obj_image is not None:
                sku, image = obj_sku, obj_image
                break
        if sku is not None and image is not None:
            break
    if sku is None or image is None:
        # No complete pair from JSON-LD: the inline fallback must prove
        # same-product pairing (Luna finding, round 4). Live pages publish
        # a SINGLE product identity + a single page-level image (measured
        # on zoocity.hr, 2026-12-12) — that case pairs; anything else is
        # ambiguous and the caller skips the page.
        sku_identities = _inline_sku_identities(html)
        image_candidates = _inline_image_candidates(html)
        if len(sku_identities) > 1 or len(image_candidates) > 1:
            # Multiple product identities, or multiple different page-level
            # images: we cannot know which product the image belongs to.
            ambiguous = True
        elif sku_identities and image_candidates:
            # Both sides carry exactly one candidate: a single product
            # identity. When the page also publishes JSON-LD Products,
            # the inline identity must match one of them — that is the
            # verification that the page-level image belongs to the SKU's
            # product; a conflict means the identities disagree.
            inline_sku = sku_identities[0]
            if jsonld_products and not any(
                _string_field(p.get("sku")) == inline_sku for p in jsonld_products
            ):
                ambiguous = True
            else:
                sku, image = inline_sku, image_candidates[0]
        elif sku_identities:
            # Single identity but no page-level image: nothing to pair
            # (the run counts the page unmatched); the sku is still
            # reported. No wrong-photo risk: there is no image at all.
            sku = sku_identities[0]
        # No sku identity at all: nothing identifiable; a lone image
        # cannot be paired, so it is not reported.
    if image is not None and base_url:
        image = urljoin(base_url, image)
    return sku, image, ambiguous


def _inline_sku_identities(html: str) -> list[str]:
    """Distinct inline sku/item_id identities, in document order.

    Structured scan first: ``text/x-magento-init`` blocks are decoded
    JSON; any nested dict carrying an ``item_id`` (ItemList-style) or
    ``sku`` (flat Magento objects) key contributes its value. A regex
    pass then scans EVERY script block (including JSON-LD blocks) for the
    same string fields — the dataLayer ``view_item`` event is JavaScript,
    not pure JSON, so json.loads cannot read it. Malformed inline JSON is
    skipped; the function never raises. More than one distinct identity
    means the page carries several products' identities (ambiguous —
    Luna finding, round 4).
    """
    found: list[str] = []
    seen: set[str] = set()

    def _add(text: str | None) -> None:
        if text is not None and text not in seen:
            seen.add(text)
            found.append(text)

    for attrs, content in _SCRIPT_RE.findall(html):
        if not _XMAGINIT_TYPE_RE.search(attrs):
            continue
        try:
            data = json.loads(content)
        except ValueError:
            # Malformed inline JSON: skip this block, keep scanning.
            continue
        for value in _iter_field_values(data, _INLINE_SKU_KEYS):
            _add(_string_field(value))
    for _attrs, content in _SCRIPT_RE.findall(html):
        for pattern in (_INLINE_ITEM_ID_RE, _INLINE_SKU_RE):
            for match in pattern.finditer(content):
                _add(match.group(1).strip() or None)
    return found


def _inline_image_candidates(html: str) -> list[str]:
    """Distinct page-level product image candidates, in document order.

    The ``og:image`` meta values first (ALL of them); when the page has
    no ``og:image``, the gallery's ``main product photo`` img src values.
    More than one distinct candidate means the page-level image is
    ambiguous (Luna finding, round 4): the fallback then skips the page
    instead of guessing which image belongs to the SKU's product.
    """
    found: list[str] = []
    seen: set[str] = set()
    for tag in _META_TAG_RE.findall(html):
        if not _OG_IMAGE_ATTR_RE.search(tag):
            continue
        match = _META_CONTENT_RE.search(tag)
        if match:
            text = match.group(1).strip()
            if text and text not in seen:
                seen.add(text)
                found.append(text)
    if found:
        return found
    for tag in _IMG_TAG_RE.findall(html):
        if not _GALLERY_MAIN_ALT_RE.search(tag):
            continue
        match = _IMG_SRC_RE.search(tag)
        if match:
            text = match.group(1).strip()
            if text and text not in seen:
                seen.add(text)
                found.append(text)
    return found


def _iter_field_values(data: object, keys: tuple[str, ...]) -> Iterator[object]:
    """Yield values of ``keys`` found in any nested dict of decoded JSON,
    direct matches before deeper ones (document order)."""
    if isinstance(data, dict):
        for key, value in data.items():
            if key in keys:
                yield value
        for value in data.values():
            yield from _iter_field_values(value, keys)
    elif isinstance(data, list):
        for item in data:
            yield from _iter_field_values(item, keys)


def _product_objects(data: object) -> list[dict]:
    """Dicts with ``@type`` Product from a decoded JSON-LD document."""
    if isinstance(data, dict):
        candidates: list[object] = [data]
        graph = data.get("@graph")
        if isinstance(graph, list):
            candidates.extend(graph)
    elif isinstance(data, list):
        candidates = list(data)
    else:
        return []
    products: list[dict] = []
    for cand in candidates:
        if not isinstance(cand, dict):
            continue
        declared = cand.get("@type")
        types = declared if isinstance(declared, list) else [declared]
        if any(isinstance(t, str) and t.lower() == "product" for t in types):
            products.append(cand)
    return products


def _string_field(value: object) -> str | None:
    """String form of a scalar JSON field (bool excluded); None if unusable."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (str, int)):
        text = str(value).strip()
        return text or None
    return None


def _image_url(value: object) -> str | None:
    """First usable image URL from a schema.org ``image`` field."""
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        return _string_field(value.get("url")) or _string_field(value.get("contentUrl"))
    if isinstance(value, list):
        for item in value:
            found = _image_url(item)
            if found is not None:
                return found
    return None


# -- run ----------------------------------------------------------------------


@dataclass
class ChainRunResult:
    """Counts and stored records for one chain run.

    Counting rules:

    * ``stored``: photos whose bytes were written on this run.
    * ``cached``: photos already on disk (resumability: never re-downloaded).
    * ``unmatched``: page fetched but no usable (sku, image) pair, or the
      SKU is not in the chain's map, or its EAN is invalid.
    * ``ambiguous``: page fetched but its product identity could not be
      paired reliably — more than one inline sku/image identity, or the
      inline identity conflicts with the JSON-LD one (Luna finding,
      round 4, PR #473). Ambiguous pages are SKIPPED (nothing stored,
      reported on stderr) instead of risking a wrong-product photo.
    * ``blocked``: robots.txt disallow or HTTP 403 (strict mode also stops
      further requests to that host entirely).
    * ``rejected``: URL refused by the SSRF guard before ANY request —
      sitemap URL, product URL or image URL on a non-public host (Luna
      finding, PR #473). Reported on stderr; the URL was never fetched.
      (Sitemap ``<loc>`` entries rejected inside ``iter_product_urls``
      are logged there per URL, not counted here.)
    * ``malformed``: sitemap ``<loc>`` entries skipped because ``urlsplit``
      raised on them (e.g. ``https://[bad/``) — Luna finding, round 5,
      PR #473. Logged per URL inside ``iter_product_urls``; counted here so
      the run summary reports them. They are skipped, never fetched.
    * ``failed``: any other fetch or store error (HTTP status, network,
      unparsable image bytes).
    """

    stored: int = 0
    cached: int = 0
    unmatched: int = 0
    ambiguous: int = 0
    blocked: int = 0
    rejected: int = 0
    malformed: int = 0
    failed: int = 0
    records: list[PhotoRecord] = field(default_factory=list)


def run_zoocity(
    http: LocatorHttp,
    store: PhotoStore,
    sku_map: Mapping[str, str],
    sitemap_url: str = ZOOCITY_SITEMAP_URL,
    *,
    limit: int | None = None,
) -> ChainRunResult:
    """Crawl the chain sitemap and store photos for matched SKUs.

    ``http`` MUST be the same (strict) LocatorHttp shared with ``store``
    — the binding decision on #310: one client enforces robots, pacing,
    retries and run-level 403 host blocking for page fetches AND image
    downloads alike. ``limit`` caps the run at ``limit`` collected photos
    (stored + cached); None means no cap. A non-positive limit returns an
    EMPTY result WITHOUT any network request (Luna finding 2: the cap was
    checked inside the loop, so ``--limit 0`` still fetched the sitemap).

    A robots-blocked sitemap host is counted ``blocked`` and the run ends
    cleanly (Luna finding 1: the block used to propagate as rc=1 "failed"
    with blocked=0); a sitemap fetch error counts ``failed``. A sitemap
    URL rejected by the SSRF guard counts ``rejected`` (Luna finding,
    PR #473). All are reported on stderr — never silently swallowed.
    """
    result = ChainRunResult()
    if limit is not None and limit <= 0:
        return result
    try:
        product_urls, malformed_count = iter_product_urls(http, sitemap_url)
        result.malformed = malformed_count
    except UnapprovedHostError as exc:
        # SSRF guard: the sitemap URL itself points at an internal host.
        result.rejected += 1
        print(f"  sitemap rejected ({exc})", file=sys.stderr)
        return result
    except LocatorBlocked as exc:
        result.blocked += 1
        print(f"  sitemap blocked ({exc})", file=sys.stderr)
        return result
    except LocatorError as exc:
        result.failed += 1
        print(f"  sitemap fetch failed ({exc})", file=sys.stderr)
        return result
    for url in product_urls:
        if limit is not None and result.stored + result.cached >= limit:
            break
        if not is_fetchable_public_url(url):
            # Defense in depth: iter_product_urls already filters, but
            # every fetch path must hold the guard (SSRF guard, #473).
            result.rejected += 1
            _report_rejected(url, "product URL")
            continue
        try:
            html = http.get_text(url)
        except LocatorBlocked:
            result.blocked += 1
            continue
        except LocatorError as exc:
            print(f"  {url}: fetch failed ({exc})", file=sys.stderr)
            result.failed += 1
            continue

        sku, image_url, ambiguous = parse_zoocity_product(html, base_url=url)
        if ambiguous:
            # Luna finding, round 4 (PR #473): the page's product identity
            # is ambiguous (conflicting or multiple inline identities) —
            # SKIP the page rather than risk a wrong-product photo.
            result.ambiguous += 1
            print(f"  {url}: ambiguous product identity, skipped", file=sys.stderr)
            continue
        if image_url is not None and not is_fetchable_public_url(image_url):
            # SSRF guard (Luna finding, PR #473): an image URL from remote
            # page metadata can point at internal hosts — reject it BEFORE
            # PhotoStore.fetch, never request it.
            result.rejected += 1
            _report_rejected(image_url, f"image URL for {url}")
            continue
        ean = sku_map.get(sku) if sku is not None else None
        if image_url is None or ean is None or not is_valid_ean(ean):
            # Missing SKU / null product link / invalid EAN / missing
            # image: skip the download safely.
            result.unmatched += 1
            continue

        try:
            record = store.fetch(
                ean, CHAIN_SOURCE, image_url, licence=CHAIN_IMAGE_LICENSE
            )
        except LocatorBlocked:
            result.blocked += 1
            continue
        except (LocatorError, PhotoStoreError) as exc:
            # CLI logging default is WARNING, so the operator needs this
            # on stdout (the dry-run prints per-EAN failures the same way).
            print(f"  {url}: store failed ({exc})", file=sys.stderr)
            result.failed += 1
            continue

        if record.cached:
            result.cached += 1
        else:
            result.stored += 1
        result.records.append(record)
    return result


# -- CLI ----------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="photo_store_chains",
        description=__doc__.splitlines()[0],
    )
    ap.add_argument(
        "--chain",
        default=CHAIN_CODE,
        help="chain code (only 'zoocity' has a runner; Spar/Kaufland "
        "are excluded without deterministic matching)",
    )
    ap.add_argument(
        "--sitemap-url",
        default=ZOOCITY_SITEMAP_URL,
        help="chain sitemap URL (robots-checked)",
    )
    ap.add_argument(
        "--root",
        default="/mnt/e/cjena/photos",
        help="photo store root (never the repo, never inside /tmp)",
    )
    ap.add_argument(
        "--sku-dsn",
        default="postgresql:///cjena",
        help="READ-ONLY DSN for the SKU map lookup (chain_products/products)",
    )
    ap.add_argument(
        "--sku-map-file",
        default=None,
        help="JSON file {sku: ean}; skips the DB lookup (rehearsals)",
    )
    ap.add_argument(
        "--staging-dsn",
        default="postgresql:///cjena_facts_konzum",
        help="staging DB DSN for product_photo rows (default: our staging DB)",
    )
    ap.add_argument(
        "--dry-db",
        action="store_true",
        help="fetch + store files but skip the staging DB write",
    )
    ap.add_argument(
        "--limit",
        type=int,
        default=None,
        help="stop after this many photos (stored + cached)",
    )
    ap.add_argument(
        "--allow-tmp-root",
        action="store_true",
        help="TEST-ONLY opt-in: allow a --root inside /tmp (mirrors "
        "PhotoStore.allow_tmp_root; production roots stay outside /tmp)",
    )
    args = ap.parse_args(argv)

    if args.chain not in SUPPORTED_CHAINS:
        print(
            f"ERROR: no photo runner for chain {args.chain!r}; supported: "
            f"{sorted(SUPPORTED_CHAINS)}. Spar/Kaufland have no deterministic "
            "SKU matching; dm is probe-only via robots-permitted public "
            "access. See photo-chains-310-report.md.",
            file=sys.stderr,
        )
        return 2

    try:
        root = validate_photo_root(args.root, allow_tmp_root=args.allow_tmp_root)
    except PhotoStoreError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    # One STRICT LocatorHttp, shared with PhotoStore.fetch (binding
    # decision on #310): robots/content 403 mark the host blocked for the
    # run, so a refusal stops further requests to that host. The SSRF
    # guard (Luna FIX, PR #473) rides along: every URL — sitemap entries,
    # product pages, image URLs AND every redirect hop — is checked with
    # is_fetchable_public_url BEFORE any request (LocatorHttp re-validates
    # each hop; rejected URLs are refused, never fetched). The DNS-
    # rebinding fix (round 7) pins each approved hostname to its validated
    # IP via PinnedIPTransport: the fetch connects to the address the
    # guard saw, not to a re-resolved one (Host/SNI stay on the hostname).
    http = LocatorHttp(
        strict_403=True,
        url_validator=is_fetchable_public_url,
        transport=PinnedIPTransport(),
        log_path=_REPO_ROOT / "evidence" / "photo-chains-310" / "fetch-log.txt",
    )
    store = PhotoStore(root=root, http=http, allow_tmp_root=args.allow_tmp_root)
    try:
        try:
            if args.sku_map_file:
                try:
                    loaded = json.loads(
                        Path(args.sku_map_file).read_text(encoding="utf-8")
                    )
                except (OSError, ValueError) as exc:
                    print(
                        f"ERROR: could not read --sku-map-file: {exc}",
                        file=sys.stderr,
                    )
                    return 2
                if not isinstance(loaded, dict):
                    print(
                        "ERROR: --sku-map-file must contain a JSON object",
                        file=sys.stderr,
                    )
                    return 2
                sku_map: dict[str, str] = {str(k): str(v) for k, v in loaded.items()}
            else:
                sku_map = asyncio.run(_load_sku_map_from_dsn(args.sku_dsn, args.chain))
        except Exception as exc:  # noqa: BLE001 - CLI reports, never aborts
            print(f"ERROR: SKU map lookup failed: {exc}", file=sys.stderr)
            return 1

        try:
            result = run_zoocity(
                http, store, sku_map, args.sitemap_url, limit=args.limit
            )
        except LocatorError as exc:
            print(f"ERROR: sitemap fetch failed: {exc}", file=sys.stderr)
            return 1
    finally:
        http.close()  # store does not own the shared client

    print(
        f"\nRun complete: stored={result.stored} cached={result.cached} "
        f"unmatched={result.unmatched} ambiguous={result.ambiguous} "
        f"blocked={result.blocked} "
        f"rejected={result.rejected} malformed={result.malformed} "
        f"failed={result.failed}"
    )
    blocked = http.blocked_hosts
    if blocked:
        print(f"Blocked hosts (strict mode): {sorted(blocked)}")
    print(f"Photos root: {root}")

    if args.dry_db:
        print("--dry-db: skipped staging DB write.")
        return 0
    if not result.records:
        print("No records: nothing to write to staging.")
        return 0

    written = asyncio.run(write_staging_rows(args.staging_dsn, result.records))
    print(f"\nWrote {written} rows to staging ({args.staging_dsn}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
