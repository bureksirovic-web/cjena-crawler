#!/usr/bin/env python3
"""Tommy product photos (issue #308, epic #306).

Crawls the Tommy product sitemap and stores one product photo per page
keyed by the EXACT EAN published on the page (JSON-LD ``gtin13`` +
``image``), via the shared photo helper:

1. ``discover_pages`` fetches ``https://www.tommy.hr/sitemap.xml`` (a
   sitemap index), follows its child sitemaps (``sitemap-0.xml``) and
   returns the deduplicated product page URLs.
2. ``crawl`` fetches every page through the shared ``LocatorHttp``
   (robots.txt honoured, <= 1 req/s per host, retries, generic UA),
   parses the ``application/ld+json`` Product node, validates the GTIN
   with ``service.product_info.canonical_ean`` (check digit, GS1
   restricted-circulation and all-zero codes rejected BEFORE any
   download) and stores the image with ``PhotoStore.fetch`` under
   PHOTO_ROOT (default /mnt/e/cjena/photos — outside the repo).

   SKU resolution (Luna fix round 2): Tommy product pages publish the
   article barcode under ``sku`` (mainstream catalog) or an internal
   article number (fresh-produce block). A ``sku`` alone is NOT a GTIN
   (it can coincidentally pass the check digit); it is trusted only
   when corroborated by Tommy's OWN product master — the price-list
   CSVs published at ``spiza.tommy.hr`` (the same chain API
   ``crawler/store/tommy.py`` consumes for prices), whose
   ``BARKOD_ARTIKLA`` column is the chain's barcode register. A photo
   is stored for a sku-only page only when the sku appears in that
   register AND passes ``canonical_ean``; otherwise the page is
   skipped before any download. ``load_trusted_barcodes`` fetches the
   register (cached under the photo root, 7-day TTL).
3. Counters: ``pages`` counts every successful page fetch INCLUDING
   pages whose metadata is missing or malformed; ``stored`` counts only
   photos whose staging row was successfully indexed (verified cache
   hits included). The run requires nonzero pages and
   ``stored / pages >= 0.80`` (issue #308 AC3).

Safety (same constraints as scripts/photo_store_dryrun.py):
* Writes ONLY to the family-gated staging DB (default
  cjena_facts_konzum) — never prod ``cjena``. The upsert is idempotent
  on (ean, source), so a resumed run never duplicates rows.
* Writes image files ONLY under PHOTO_ROOT — never in the repo, never
  in /tmp (validate_photo_root enforces it).
* Chain photos are the chain's property: stored for display inside the
  family-gated app only, with the CHAIN_IMAGE_LICENSE label. No
  marketing copy is retained — only the EAN, the image URL and the
  image bytes themselves.
* Resumability: PhotoStore caches by sha256 under PHOTO_ROOT and never
  re-downloads a photo already on disk; progress appends to
  PHOTO_ROOT/progress.jsonl.
* SSRF gate (Luna fix round 3): a page response can make the crawler
  request arbitrary URLs through its JSON-LD ``image`` field and through
  HTTP redirects. Every request goes through TommySafeHttp, which
  rejects (before any request) any URL that is not HTTPS on an approved
  Tommy host with a public address — private, loopback and link-local
  literals included — and validates redirect targets hop by hop.

Usage:
    uv run python scripts/tommy_photos.py --limit 50 --dry-db
    uv run python scripts/tommy_photos.py            # full run + staging

Unit tests inject httpx.MockTransport, tmp_path roots
(allow_tmp_root=True) and a recording index stub, so the suite never
touches a live site.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import datetime as dt
import ipaddress
import io
import json
import sys
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import asyncpg  # noqa: E402
import httpx  # noqa: E402

from crawler.store.locator import (  # noqa: E402
    LocatorBlocked,
    LocatorError,
    LocatorHttp,
)
from crawler.store.photo_store import (  # noqa: E402
    PRODUCT_PHOTO_DDL,
    PHOTO_UPSERT_SQL,
    PhotoRecord,
    PhotoStore,
    PhotoStoreError,
    license_for,
    validate_photo_root,
)
from service.product_info import canonical_ean  # noqa: E402

#: The ``source`` column value for Tommy chain photos.
TOMMY_SOURCE = "tommy"

#: Sitemap index entry point (issue #308 decision 1).
SITEMAP_INDEX_URL = "https://www.tommy.hr/sitemap.xml"

#: Host allowlist (Luna review finding 1): a sitemap entry may point at
#: any URL, so discovery must never fetch anything outside the Tommy
#: shop — not even over plain HTTP. Only ``https://www.tommy.hr/...``
#: entries are followed.
TOMMY_HOST = "www.tommy.hr"

#: Tommy's own product master: the price-list CSVs published at
#: ``spiza.tommy.hr`` (the chain API ``crawler/store/tommy.py`` already
#: consumes for prices). The ``BARKOD_ARTIKLA`` column is the chain's
#: barcode register — the trusted SKU->EAN cross-reference for Luna fix
#: round 2. Only HTTPS on this exact host is ever fetched.
PRICE_API_BASE_URL = "https://spiza.tommy.hr/api/v2"
PRICE_API_HOST = "spiza.tommy.hr"
PRICE_TABLES_PATH = "/shop/store-prices-tables"

#: Every host this crawler may fetch from (SSRF gate, Luna fix round 3):
#: the shop host (sitemap, product pages, product images) and the chain
#: price API (barcode register + its image media cache — the hosts the
#: live fetch logs show images actually served from). Anything else —
#: sibling hosts, plain HTTP, private/loopback/link-local addresses —
#: is rejected before any request is made.
APPROVED_HOSTS = frozenset({TOMMY_HOST, PRICE_API_HOST})

#: Pagination cap for the price-table listing (bound the fetch effort).
MAX_PRICE_TABLE_PAGES = 10

#: Age (days) after which a cached barcode register is re-fetched.
SKU_MAP_MAX_AGE_DAYS = 7.0

#: Minimum stored/fetched ratio for a green run (issue #308 AC3).
MIN_COVERAGE = 0.80

#: JSON-LD keys a Tommy product node may carry the GTIN under, in
#: preference order — ONLY fields that explicitly identify a GTIN
#: (Luna review finding 2). ``sku`` is deliberately NOT a GTIN field:
#: Tommy pages also publish internal article numbers there (e.g.
#: ``158``, ``2105602``), and a numeric internal SKU can coincidentally
#: pass the EAN check digit and attach a photo to the wrong EAN. A sku
#: is trusted only when corroborated by Tommy's own barcode register
#: (:func:`load_trusted_barcodes`) AND it passes ``canonical_ean``
#: (Luna fix round 2). Every accepted candidate still passes the
#: ``canonical_ean`` gate (check digit, restricted, all-zero) BEFORE
#: any download.
_GTIN_KEYS = ("gtin13", "gtin14", "gtin12", "gtin")


# ---------------------------------------------------------------------------
# SSRF gate: approved hosts + public addresses (Luna fix round 3)
# ---------------------------------------------------------------------------


def _is_public_host(host: str) -> bool:
    """False when ``host`` is a literal private/loopback/link-local address.

    Product pages are untrusted input, so a JSON-LD ``image`` URL (or a
    redirect hop) could name an internal service. IP literals are
    checked with :mod:`ipaddress`; ``localhost`` counts as loopback.
    DNS names are governed by the host allowlist (:func:`_is_approved_url`)
    — resolving every name to an address would add a live DNS lookup to
    every fetch, and the approved hosts are chain-controlled. (A DNS
    name that RESOLVES to a private address — DNS rebinding — is
    therefore out of scope; documented in tommy-308-report.md.)
    """
    if not host:
        return False
    if host.lower() == "localhost":
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True  # a DNS name: the allowlist governs it
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_reserved
    )


def _is_approved_url(url: str, hosts: frozenset[str]) -> bool:
    """True when ``url`` is HTTPS, on one of ``hosts`` (exact,
    case-insensitive), carries NO userinfo and NO port other than the
    default HTTPS port (443), and is not a private/loopback/link-local
    address. Single implementation behind every host check in this
    module.

    Userinfo (`user[:pass]@`) or a non-default port (e.g. `:8080`)
    would make the crawler connect to an unapproved service even on an
    approved host (krapina/shibenik `_is_chain_url` pattern; Luna FIX
    round 4 on cr#484, finding #1); `:443` is the default HTTPS port
    and stays accepted, as does no port at all. A malformed port is
    rejected (it is not the default port)."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host not in hosts:
        return False
    if parts.username is not None or parts.password is not None:
        return False
    try:
        port = parts.port
    except ValueError:  # a malformed port is not the default port
        return False
    if port not in (None, 443):
        return False
    return _is_public_host(host)


class TommySafeHttp(LocatorHttp):
    """LocatorHttp with an SSRF gate on EVERY request (Luna fix round 3).

    A page response can make the crawler request arbitrary URLs through
    its JSON-LD ``image`` field and through HTTP redirects. This client
    rejects, before any request is made, any URL that is not HTTPS on an
    approved Tommy host with a non-private address — private, loopback
    and link-local literals included.

    Every request in :class:`LocatorHttp` goes through :meth:`_fetch`
    (the initial URL, each redirect hop, ``robots.txt`` and the robots
    file's own redirects), so overriding :meth:`_fetch` validates
    redirect targets too; :meth:`get` re-checks the initial URL for a
    fail-fast, clearly-worded error. Rejections raise
    :class:`LocatorBlocked`, which callers already treat as "skip this
    URL, never count it as stored".
    """

    def _ssrf_reject(self, url: str) -> None:
        if not _is_approved_url(url, APPROVED_HOSTS):
            raise LocatorBlocked(
                f"{url}: outside the approved Tommy hosts "
                f"({', '.join(sorted(APPROVED_HOSTS))}) or not a public "
                "HTTPS address (SSRF gate)"
            )

    def get(self, url: str) -> httpx.Response:
        self._ssrf_reject(url)
        return super().get(url)

    def _fetch(self, url: str, method: str = "GET") -> httpx.Response:
        # The single chokepoint: initial URL, every redirect hop, and
        # robots.txt (including the robots file's own redirects).
        self._ssrf_reject(url)
        return super()._fetch(url, method)


# ---------------------------------------------------------------------------
# JSON-LD extraction (pure, no network)
# ---------------------------------------------------------------------------


class _JSONLDScriptParser(HTMLParser):
    """Collect the raw text of every ``<script type="application/ld+json">``
    block.

    Matching is done with an HTML parser, not regex: tag and attribute
    names are case-insensitive and attribute order is irrelevant (same
    contract as scripts/photo_store_dryrun.py's meta parser). Each block
    is kept separately so a malformed block never hides a later valid one
    (issue #308 edge case 3).
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.blocks: list[str] = []
        self._in_script = False
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "script":
            return
        attr = {name.lower(): (value or "") for name, value in attrs}
        if attr.get("type", "").strip().lower() == "application/ld+json":
            self._in_script = True
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._in_script:
            self._in_script = False
            self.blocks.append("".join(self._buf))

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self._buf.append(data)


def _is_type_product(node: object) -> bool:
    """True when ``node`` is a dict whose ``@type`` includes "Product"
    (string or list form, case-insensitive)."""
    if not isinstance(node, dict):
        return False
    type_ = node.get("@type")
    types = type_ if isinstance(type_, list) else [type_]
    return any(isinstance(t, str) and t.strip().lower() == "product" for t in types)


def _product_nodes(data: object, out: list[dict]) -> None:
    """Collect every Product node in ``data`` (document order), walking
    dicts, lists, ``@graph`` and nested values. Never invents nodes."""
    if isinstance(data, dict):
        if _is_type_product(data):
            out.append(data)
        for value in data.values():
            _product_nodes(value, out)
    elif isinstance(data, list):
        for item in data:
            _product_nodes(item, out)


def _gtin_of(node: dict) -> str | None:
    """The node's published GTIN as a string, or None. JSON numbers are
    accepted (13 digits are exact in float64) but never re-formatted."""
    for key in _GTIN_KEYS:
        value = node.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (str, int)):
            text = str(value).strip()
            if text:
                return text
    return None


def _sku_of(node: dict) -> str | None:
    """The node's published ``sku`` as a string, or None (same value
    handling as :func:`_gtin_of`). The sku is a CANDIDATE identifier
    only: it becomes an EAN solely through the trusted-barcode gate in
    :func:`crawl` (Luna fix round 2)."""
    value = node.get("sku")
    if isinstance(value, bool):
        return None
    if isinstance(value, (str, int)):
        text = str(value).strip()
        if text:
            return text
    return None


def _image_url_of(value: object) -> str | None:
    """One image URL from a JSON-LD ``image`` field: a plain string, an
    ImageObject dict (``url``, falling back to ``@id``), or a list of
    either — first usable one wins."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, dict):
        for key in ("url", "@id"):
            inner = value.get(key)
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
        return None
    if isinstance(value, list):
        for item in value:
            found = _image_url_of(item)
            if found is not None:
                return found
    return None


def _parse_node(
    html: str, *, base_url: str | None = None
) -> tuple[str | None, str | None, str | None]:
    """Return ``(gtin, sku, image_url)`` for the page's product JSON-LD.

    The fields ALWAYS come from ONE product node — they are never
    combined across different products (issue #308 edge case 2):

    * the first node carrying BOTH an explicit GTIN and an image wins;
    * otherwise the FIRST node carrying EITHER field wins, and only its
      own fields are returned. The winning node's ``sku`` is reported
      alongside (a candidate identifier, trusted only through the
      barcode register in :func:`crawl` — Luna fix round 2), but the
      node SELECTION is keyed on the gtin/image fields exactly as
      before, so the sku never changes which node wins.

    A relative image URL is resolved against ``base_url``. Malformed
    JSON-LD blocks are skipped individually and never hide later valid
    blocks. A page with no Product node yields ``(None, None, None)``.
    """
    parser = _JSONLDScriptParser()
    parser.feed(html)
    parser.close()

    nodes: list[dict] = []
    for block in parser.blocks:
        try:
            data = json.loads(block)
        except ValueError:
            # Malformed block: skipped on its own, later blocks still run.
            continue
        _product_nodes(data, nodes)

    first_partial: tuple[str | None, str | None, str | None] | None = None
    for node in nodes:
        gtin = _gtin_of(node)
        sku = _sku_of(node)
        image = _image_url_of(node.get("image"))
        if image is not None and base_url and not urlsplit(image).netloc:
            image = urljoin(base_url, image)
        if gtin is not None and image is not None:
            return gtin, sku, image  # complete node: a same-product pair
        if first_partial is None and (gtin is not None or image is not None):
            # Remember ONE node's own fields; never mix nodes.
            first_partial = (gtin, sku, image)
    return first_partial if first_partial is not None else (None, None, None)


def parse_product(
    html: str, *, base_url: str | None = None
) -> tuple[str | None, str | None]:
    """Return ``(gtin, image_url)`` for the page's product JSON-LD.

    Thin wrapper over :func:`_parse_node` keeping the historical
    two-field contract (the sku is intentionally not exposed here: it
    is a candidate identifier resolved inside :func:`crawl`, not a
    published GTIN).
    """
    gtin, _sku, image = _parse_node(html, base_url=base_url)
    return gtin, image


# ---------------------------------------------------------------------------
# Sitemap discovery
# ---------------------------------------------------------------------------


def _local_name(tag: str) -> str:
    """Strip the XML namespace from a tag (sitemap dialects vary)."""
    return tag.rpartition("}")[2]


def _child_text(parent: ET.Element, name: str) -> str | None:
    for child in parent:
        if _local_name(child.tag) == name and child.text:
            return child.text.strip()
    return None


def _urls_from_urlset(root: ET.Element) -> list[str]:
    urls: list[str] = []
    for element in root:
        if _local_name(element.tag) != "url":
            continue
        loc = _child_text(element, "loc")
        if loc:
            urls.append(loc)
    return urls


#: Depth cap for nested sitemap indexes (the live index nests one level
#: deep; the cap keeps a cyclic or deep tree from looping forever).
MAX_SITEMAP_DEPTH = 3

#: Tommy product pages live under this path prefix on the hr site
#: (``https://www.tommy.hr/proizvodi/<slug>``, the pages the issue #308
#: sampled). The sitemap index also lists static pages (``/akcije``,
#: ``/novosti``, ``/stranice/...``), category/taxonomy pages and the
#: locale product sitemaps (``/<locale>/proizvodi/<slug>`` — the same
#: products under a language prefix). None of the non-product pages ever
#: carry a Product JSON-LD, so crawling them only burns requests and
#: drags the stored/pages coverage gate down. Discovery therefore keeps
#: ONLY the hr product pages; the locale duplicates (same EANs) can be
#: re-enabled by relaxing this predicate. Documented as an adaptation in
#: tommy-308-report.md.
PRODUCT_PATH_PREFIX = "/proizvodi/"


def _is_tommy_url(url: str) -> bool:
    """True when ``url`` is an HTTPS URL on the exact Tommy host.

    Luna review finding 1: a sitemap entry may name ANY URL, so nothing
    outside ``https://www.tommy.hr`` is ever fetched — not a sibling
    host, not plain HTTP (which could reach internal services). Host
    comparison is exact and case-insensitive (DNS is case-insensitive);
    the scheme must be ``https``. Delegates to the shared
    :func:`_is_approved_url` (Luna fix round 3).
    """
    return _is_approved_url(url, frozenset({TOMMY_HOST}))


def _is_product_url(url: str) -> bool:
    """True when ``url`` points at an hr Tommy product page."""
    return _is_tommy_url(url) and urlsplit(url).path.startswith(PRODUCT_PATH_PREFIX)


def _collect_urls(http: LocatorHttp, url: str, depth: int) -> list[str]:
    """URLs published by ``url``: a urlset's locs, or — for a nested
    sitemap index — the union of its children's URLs (recursively).

    The top-level index (depth 0) must be XML with a known root or this
    raises; deeper children are softer: a child that serves HTML (the
    live site currently does this for parts of ``server-sitemap.xml``)
    or a non-XML root is logged and skipped, never fatal.
    """
    text = http.get_text(url)
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        if depth == 0:
            raise LocatorError(f"{url}: sitemap is not valid XML: {exc}") from exc
        print(f"note: skipping {url}: not valid XML ({exc})", file=sys.stderr)
        return []
    tag = _local_name(root.tag)
    if tag == "urlset":
        return _urls_from_urlset(root)
    if tag == "sitemapindex":
        if depth >= MAX_SITEMAP_DEPTH:
            print(
                f"note: skipping {url}: sitemap index deeper than "
                f"{MAX_SITEMAP_DEPTH} levels",
                file=sys.stderr,
            )
            return []
        urls: list[str] = []
        for element in root:
            if _local_name(element.tag) != "sitemap":
                continue
            child_url = _child_text(element, "loc")
            if child_url is None:
                continue
            if not _is_tommy_url(child_url):
                # Luna finding 1: never recurse into (and thus never fetch)
                # a child sitemap on another host or over plain HTTP.
                print(
                    f"note: skipping off-host sitemap child {child_url}",
                    file=sys.stderr,
                )
                continue
            urls.extend(_collect_urls(http, child_url, depth + 1))
        return urls
    if depth == 0:
        raise LocatorError(f"{url}: expected <sitemapindex> or <urlset>, got <{tag}>")
    print(f"note: skipping {url}: unexpected root <{tag}>", file=sys.stderr)
    return []


def discover_pages(http: LocatorHttp) -> list[str]:
    """Deduplicated Tommy PRODUCT page URLs from the sitemap index.

    Fetches :data:`SITEMAP_INDEX_URL` (robots + throttle enforced by
    LocatorHttp), follows every child sitemap listed in the index —
    ``sitemap-0.xml`` carries the product pages (issue #308 decision 1) —
    recursing into nested sitemap indexes, and returns their ``<loc>``
    URLs restricted to the hr product pages (:func:`_is_product_url`),
    deduplicated and in document order. Empty loc entries are dropped.

    Only ``https://www.tommy.hr`` entries are ever fetched (Luna finding
    1): off-host and plain-HTTP sitemap children are skipped, and only
    Tommy-host product URLs are returned as pages to crawl.

    Raises:
        LocatorError: the index itself is unreachable, is not valid XML,
            or has an unexpected root element.
    """
    urls = _collect_urls(http, SITEMAP_INDEX_URL, depth=0)
    seen: set[str] = set()
    ordered: list[str] = []
    for url in urls:
        url = url.strip()
        if url and url not in seen and _is_product_url(url):
            seen.add(url)
            ordered.append(url)
    return ordered


# ---------------------------------------------------------------------------
# Trusted SKU->EAN register (Luna fix round 2)
# ---------------------------------------------------------------------------


def _is_price_api_url(url: str) -> bool:
    """True when ``url`` is an HTTPS URL on the exact Tommy price-API
    host (``spiza.tommy.hr``). Same allowlist discipline as the sitemap
    host check: nothing off-host or plain-HTTP is ever fetched. Delegates
    to the shared :func:`_is_approved_url` (Luna fix round 3)."""
    return _is_approved_url(url, frozenset({PRICE_API_HOST}))


def _price_table_urls(listing: object) -> list[str]:
    """CSV URLs from a hydra list response (``hydra:member`` entries'
    ``@id``), built against :data:`PRICE_API_BASE_URL` and filtered by
    :func:`_is_price_api_url`. Malformed entries are skipped."""
    if not isinstance(listing, dict):
        return []
    members = listing.get("hydra:member")
    if not isinstance(members, list):
        return []
    base = PRICE_API_BASE_URL
    urls: list[str] = []
    for member in members:
        if not isinstance(member, dict):
            continue
        ref = member.get("@id")
        if not isinstance(ref, str) or not ref.strip():
            continue
        ref = ref.strip()
        if ref.startswith(base):
            url = ref
        elif ref.startswith("/api/v2"):
            url = base + ref[len("/api/v2") :]
        elif ref.startswith("/"):
            url = base + ref
        else:
            continue  # not a path under the API base: never fetched
        if _is_price_api_url(url):
            urls.append(url)
    return urls


def _barcodes_from_csv(text: str) -> list[str]:
    """``BARKOD_ARTIKLA`` values from one price-list CSV (delimiter
    auto-detected between ``;`` and ``,``, as the chain publishes both
    dialects). Blank values are dropped; no validation here — the
    ``canonical_ean`` gate runs at resolution time."""
    if not text.strip():
        return []
    first_line = text.splitlines()[0] if text.splitlines() else ""
    delimiter = ";" if ";" in first_line else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames or "BARKOD_ARTIKLA" not in reader.fieldnames:
        return []
    barcodes: list[str] = []
    for row in reader:
        value = (row.get("BARKOD_ARTIKLA") or "").strip()
        if value:
            barcodes.append(value)
    return barcodes


def _load_barcodes_fresh(http: LocatorHttp, day: dt.date) -> set[str]:
    """Fetch the price-table listing for ``day`` and every table's CSV,
    returning the union of ``BARKOD_ARTIKLA`` values. A table that fails
    is logged and skipped (soft); the listing itself failing raises
    LocatorError so the caller can fall back to a stale cache."""
    barcodes: set[str] = set()
    collected = 0
    total: int | None = None
    for page in range(1, MAX_PRICE_TABLE_PAGES + 1):
        url = (
            f"{PRICE_API_BASE_URL}{PRICE_TABLES_PATH}"
            f"?date={day:%Y-%m-%d}&page={page}&itemsPerPage=200&channelCode=general"
        )
        listing = http.get_json(url)
        if not isinstance(listing, dict):
            break
        if total is None:
            raw_total = listing.get("hydra:totalItems")
            total = raw_total if isinstance(raw_total, int) else None
        table_urls = _price_table_urls(listing)
        if not table_urls:
            break
        for table_url in table_urls:
            try:
                text = http.get_text(table_url)
            except LocatorError as exc:
                print(f"note: price table unavailable: {exc}", file=sys.stderr)
                continue
            barcodes.update(_barcodes_from_csv(text))
        collected += len(table_urls)
        if total is not None and collected >= total:
            break
    return barcodes


def load_trusted_barcodes(
    http: LocatorHttp,
    *,
    cache_path: Path | None = None,
    max_age_days: float = SKU_MAP_MAX_AGE_DAYS,
) -> set[str]:
    """Tommy's own barcode register (the trusted SKU->EAN source).

    Fetches the store price tables published at ``spiza.tommy.hr`` —
    the same chain API ``crawler/store/tommy.py`` consumes for prices —
    and returns the union of their ``BARKOD_ARTIKLA`` values. This is
    the chain's published product master: a page ``sku`` found here is
    corroborated by Tommy itself, which is what makes the sku a
    trusted identifier (Luna fix round 2; the guide's binding contract
    requires a verifiable trusted match before a sku becomes an EAN).

    When ``cache_path`` is given, a fresh cache file (younger than
    ``max_age_days``) is returned without any network access; a fresh
    fetch is written back to it. On a fetch failure a stale cache (if
    any) is used with a warning — still Tommy's data, just older; with
    no cache at all the result is the empty set, which conservatively
    disables sku resolution (explicit-GTIN pages are unaffected).

    Only ``https://spiza.tommy.hr`` URLs are ever fetched
    (:func:`_is_price_api_url`).
    """
    if cache_path is not None and cache_path.exists():
        try:
            snap = json.loads(cache_path.read_text(encoding="utf-8"))
            built_at = dt.datetime.fromisoformat(snap["built_at"])
            age_days = (
                dt.datetime.now(dt.timezone.utc) - built_at
            ).total_seconds() / 86400
            if age_days < max_age_days:
                return set(snap["barcodes"])
        except (json.JSONDecodeError, OSError, KeyError, TypeError, ValueError):
            pass  # corrupt/stale cache: re-fetch below

    day = dt.date.today()
    try:
        barcodes = _load_barcodes_fresh(http, day)
        if not barcodes:
            # Today's tables may not be published yet: try yesterday.
            barcodes = _load_barcodes_fresh(http, day - dt.timedelta(days=1))
    except LocatorError as exc:
        print(f"warning: trusted barcode register unavailable: {exc}", file=sys.stderr)
        if cache_path is not None and cache_path.exists():
            try:
                snap = json.loads(cache_path.read_text(encoding="utf-8"))
                stale = set(snap["barcodes"])
                print(
                    f"warning: using stale cached register ({len(stale)} barcodes)",
                    file=sys.stderr,
                )
                return stale
            except (json.JSONDecodeError, OSError, KeyError, TypeError, ValueError):
                pass
        print(
            "warning: sku resolution disabled (no register, no cache); "
            "only explicit GTIN fields will be stored",
            file=sys.stderr,
        )
        return set()

    if cache_path is not None:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps(
                    {
                        "built_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "barcodes": sorted(barcodes),
                    }
                ),
                encoding="utf-8",
            )
        except OSError as exc:
            print(f"note: could not write barcode cache: {exc}", file=sys.stderr)
    return barcodes


# ---------------------------------------------------------------------------
# Crawl
# ---------------------------------------------------------------------------


@dataclass
class CrawlCounters:
    """Run counters (issue #308 AC2).

    ``pages`` counts every successful page fetch, INCLUDING pages whose
    metadata is missing or malformed. ``with_gtin``/``with_image`` count
    pages whose JSON-LD published a GTIN / an image URL. ``sku_resolved``
    counts pages whose sku-only identifier was corroborated by Tommy's
    own barcode register AND passed ``canonical_ean`` (Luna fix round 2).
    ``eligible`` counts the pages the crawler could actually attach a
    photo to — a resolvable EAN AND an image URL, i.e. pages that
    reached ``store.fetch`` (Luna fix round 4 finding 2: the coverage
    gate's denominator is ``eligible``, NOT ``pages``, because a fetched
    page with no resolvable identifier can never hold a photo and must
    not count against the gate). ``stored`` counts only photos whose
    staging row was successfully indexed — verified cache hits included
    (issue #308 decision 2). The error counters keep a failed fetch, a
    failed download and a failed indexing write apart so a run summary
    can explain a low ratio.
    """

    pages: int = 0
    with_gtin: int = 0
    with_image: int = 0
    sku_resolved: int = 0
    eligible: int = 0
    stored: int = 0
    fetch_errors: int = 0
    store_errors: int = 0
    index_errors: int = 0


def crawl(
    http: LocatorHttp,
    store: PhotoStore,
    pages: list[str],
    *,
    index: Callable[[list[PhotoRecord]], int],
    trusted_barcodes: set[str] | None = None,
) -> CrawlCounters:
    """Fetch every page, store the photo of every page whose EAN and
    image both validate, then index the records through ``index``.

    ``index`` writes the staging rows and returns how many were written;
    when it raises, nothing counts as stored (issue #308 edge case 4).
    A page fetch failure (robots denial, HTTP error) skips the page and
    is never counted as stored. The EAN gate (``canonical_ean``) rejects
    invalid check digits, GS1 restricted-circulation codes and
    all-zero slots BEFORE ``store.fetch`` downloads anything.

    ``trusted_barcodes`` is Tommy's own barcode register (Luna fix
    round 2): a page whose only identifier is ``sku`` stores a photo
    only when the sku appears in that register AND passes
    ``canonical_ean``; otherwise the page is skipped before any
    download. ``None`` (the default) means no register is available,
    which conservatively disables the sku path entirely.

    Coverage accounting (Luna fix round 4 finding 2): ``pages`` counts
    every successful fetch, but ``eligible`` counts only the pages that
    could hold a photo (resolvable EAN + image URL). The coverage gate
    divides ``stored`` by ``eligible`` — a fetched page with no
    resolvable identifier can never store a photo, so counting it
    against the gate would fail honest runs (the recorded 8/30 staging
    smoke: the sitemap's fresh-produce block publishes internal article
    numbers, not GTINs).
    """
    counters = CrawlCounters()
    trusted = trusted_barcodes or frozenset()
    records: list[PhotoRecord] = []
    for url in pages:
        try:
            html = http.get_text(url)
        except LocatorError:
            counters.fetch_errors += 1
            continue
        # A successful fetch counts as a page even when the metadata is
        # missing or malformed (issue #308 decision 2).
        counters.pages += 1
        gtin, sku, image_url = _parse_node(html, base_url=url)
        if gtin is not None:
            counters.with_gtin += 1
        if image_url is not None:
            counters.with_image += 1
        ean = canonical_ean(gtin) if gtin is not None else None
        if ean is None and sku is not None and sku in trusted:
            # Luna fix round 2: the sku is corroborated by Tommy's own
            # barcode register — trust it, but still run the canonical
            # gate (a register entry could be malformed).
            ean = canonical_ean(sku)
            if ean is not None:
                counters.sku_resolved += 1
        if ean is None or image_url is None:
            continue  # ineligible: rejected before any download
        # Luna fix round 4 finding 2: this page COULD hold a photo (a
        # resolvable EAN and an image URL) — count it as eligible. The
        # coverage gate's denominator is eligible, not pages: fetched
        # pages with no resolvable identifier are site-data gaps, not
        # crawler failures, and must not count against the gate.
        counters.eligible += 1
        try:
            records.append(
                store.fetch(
                    ean,
                    TOMMY_SOURCE,
                    image_url,
                    licence=license_for(TOMMY_SOURCE),
                )
            )
        except (LocatorError, PhotoStoreError):
            # Robots denial, 404, corrupt bytes, write failure: never
            # counted as stored (issue #308 edge case 4).
            counters.store_errors += 1

    if records:
        try:
            counters.stored = index(records)
        except Exception:
            # A failed staging write leaves the run with stored=0; the
            # photos stay on disk and the next run re-indexes them.
            counters.index_errors += 1
    return counters


def meets_coverage_gate(*, eligible: int, stored: int) -> bool:
    """True when a run may call itself green: nonzero ELIGIBLE pages and
    ``stored / eligible >= 0.80`` (issue #308 decision 2 / AC3).

    Luna fix round 4 finding 2: the denominator is ``eligible`` (pages
    that could hold a photo — resolvable EAN + image URL), NOT ``pages``
    (every successful fetch). A fetched page with no resolvable
    identifier can never store a photo; counting it against the gate
    failed honest runs (the recorded 8/30 staging smoke)."""
    return eligible > 0 and stored / eligible >= MIN_COVERAGE


# ---------------------------------------------------------------------------
# Staging write + CLI
# ---------------------------------------------------------------------------


async def write_staging_rows(dsn: str, records: list[PhotoRecord]) -> int:
    """Create product_photo (idempotent) and upsert one row per record.

    Returns the number of rows written. Additive only — no prod DDL.
    The upsert's ON CONFLICT branch makes a resumed run idempotent:
    re-indexing an existing (ean, source) refreshes metadata, it never
    duplicates the row (issue #308 edge case 5).
    """
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute(PRODUCT_PHOTO_DDL)
        for rec in records:
            await conn.execute(
                PHOTO_UPSERT_SQL,
                rec.ean,
                rec.source,
                rec.source_url,
                rec.sha256,
                rec.width,
                rec.height,
                rec.licence,
            )
    finally:
        await conn.close()
    return len(records)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--root",
        default="/mnt/e/cjena/photos",
        help="photo store root (never the repo, never inside /tmp)",
    )
    ap.add_argument(
        "--staging-dsn",
        default="postgresql:///cjena_facts_konzum",
        help="family-gated staging DB DSN (default: our own staging DB)",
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
        help="cap on the number of pages crawled (smoke runs)",
    )
    ap.add_argument(
        "--no-sku-map-cache",
        action="store_true",
        help="re-fetch the trusted barcode register every run (no cache)",
    )
    args = ap.parse_args()

    # Same location guard as the dry run (issue #388 item 1): reject the
    # repo root AND any root inside /tmp (resolved prefix).
    try:
        root = validate_photo_root(args.root)
    except PhotoStoreError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    # One shared client for sitemap, product pages, the barcode register
    # and image downloads (issue #308 decision 1): robots + throttle +
    # retries in exactly one place. TommySafeHttp adds the SSRF gate
    # (Luna fix round 3): only HTTPS on an approved Tommy host with a
    # public address is ever fetched.
    http = TommySafeHttp(
        log_path=_REPO_ROOT / "evidence" / "tommy-308" / "fetch-log.txt"
    )
    store = PhotoStore(root=root, http=http)

    def index(records: list[PhotoRecord]) -> int:
        if args.dry_db:
            # No staging write: every fetched photo counts as stored so
            # the coverage gate still means something in a dry run.
            return len(records)
        return asyncio.run(write_staging_rows(args.staging_dsn, records))

    try:
        try:
            pages = discover_pages(http)
        except LocatorError as exc:
            print(f"ERROR: sitemap discovery failed: {exc}", file=sys.stderr)
            return 1
        if args.limit is not None:
            pages = pages[: args.limit]
        # Luna fix round 2: Tommy's own barcode register (price lists at
        # spiza.tommy.hr) — the trusted SKU->EAN cross-reference. Cached
        # under the photo root (outside the repo) with a 7-day TTL.
        sku_cache = None if args.no_sku_map_cache else root / "trusted_barcodes.json"
        trusted = load_trusted_barcodes(http, cache_path=sku_cache)
        print(f"trusted barcode register: {len(trusted)} barcodes")
        counters = crawl(http, store, pages, index=index, trusted_barcodes=trusted)
    finally:
        store.close()
        # The caller owns the shared client (PhotoStore.close() only
        # closes a client it created itself).
        http.close()

    print(
        f"pages={counters.pages} eligible={counters.eligible} "
        f"with_gtin={counters.with_gtin} "
        f"with_image={counters.with_image} sku_resolved={counters.sku_resolved} "
        f"stored={counters.stored}"
    )
    print(
        f"fetch_errors={counters.fetch_errors} "
        f"store_errors={counters.store_errors} "
        f"index_errors={counters.index_errors}"
    )
    print(f"Photos root: {root}")
    if args.dry_db:
        print("--dry-db: skipped staging DB write.")

    if not meets_coverage_gate(eligible=counters.eligible, stored=counters.stored):
        print(
            "ERROR: coverage gate failed: need nonzero eligible pages and "
            f"stored/eligible >= {MIN_COVERAGE:.2f}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
