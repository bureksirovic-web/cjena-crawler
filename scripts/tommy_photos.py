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

from crawler.store.locator import LocatorError, LocatorHttp  # noqa: E402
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

#: Minimum stored/fetched ratio for a green run (issue #308 AC3).
MIN_COVERAGE = 0.80

#: JSON-LD keys a Tommy product node may carry the GTIN under, in
#: preference order — ONLY fields that explicitly identify a GTIN
#: (Luna review finding 2). ``sku`` is deliberately NOT a GTIN field:
#: Tommy's live pages publish internal article numbers there (e.g.
#: ``158``, ``2105602``), and a numeric internal SKU can coincidentally
#: pass the EAN check digit and attach a photo to the wrong EAN. The
#: sku-as-GTIN path is skipped (the guide's binding contract: a ``sku``
#: alone must not become a GTIN unless it verifiably matches a trusted
#: identifier, e.g. the page's own displayed EAN — Tommy publishes no
#: such identifier, so the match can never be established). Every
#: accepted candidate still passes the ``canonical_ean`` gate (check
#: digit, restricted, all-zero) BEFORE any download.
_GTIN_KEYS = ("gtin13", "gtin14", "gtin12", "gtin")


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


def parse_product(
    html: str, *, base_url: str | None = None
) -> tuple[str | None, str | None]:
    """Return ``(gtin, image_url)`` for the page's product JSON-LD.

    The pair ALWAYS comes from ONE product node — fields are never
    combined across different products (issue #308 edge case 2):

    * the first node carrying BOTH a GTIN and an image wins;
    * otherwise the FIRST node carrying EITHER field wins, and only its
      own fields are returned: a GTIN-only node yields ``(gtin, None)``
      and an image-only node yields ``(None, image)``. A GTIN from one
      node is never paired with an image from a different node.

    A relative image URL is resolved against ``base_url``. Malformed
    JSON-LD blocks are skipped individually and never hide later valid
    blocks. A page with no Product node yields ``(None, None)``.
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

    first_partial: tuple[str | None, str | None] | None = None
    for node in nodes:
        gtin = _gtin_of(node)
        image = _image_url_of(node.get("image"))
        if image is not None and base_url and not urlsplit(image).netloc:
            image = urljoin(base_url, image)
        if gtin is not None and image is not None:
            return gtin, image  # complete node: a same-product pair
        if first_partial is None and (gtin is not None or image is not None):
            # Remember ONE node's own fields; never mix nodes.
            first_partial = (gtin, image)
    return first_partial if first_partial is not None else (None, None)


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
    the scheme must be ``https``.
    """
    parts = urlsplit(url)
    return parts.scheme == "https" and (parts.hostname or "").lower() == TOMMY_HOST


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
# Crawl
# ---------------------------------------------------------------------------


@dataclass
class CrawlCounters:
    """Run counters (issue #308 AC2).

    ``pages`` counts every successful page fetch, INCLUDING pages whose
    metadata is missing or malformed. ``with_gtin``/``with_image`` count
    pages whose JSON-LD published a GTIN / an image URL. ``stored``
    counts only photos whose staging row was successfully indexed —
    verified cache hits included (issue #308 decision 2). The error
    counters keep a failed fetch, a failed download and a failed
    indexing write apart so a run summary can explain a low ratio.
    """

    pages: int = 0
    with_gtin: int = 0
    with_image: int = 0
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
) -> CrawlCounters:
    """Fetch every page, store the photo of every page whose EAN and
    image both validate, then index the records through ``index``.

    ``index`` writes the staging rows and returns how many were written;
    when it raises, nothing counts as stored (issue #308 edge case 4).
    A page fetch failure (robots denial, HTTP error) skips the page and
    is never counted as stored. The EAN gate (``canonical_ean``) rejects
    invalid check digits, GS1 restricted-circulation codes and
    all-zero slots BEFORE ``store.fetch`` downloads anything.
    """
    counters = CrawlCounters()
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
        gtin, image_url = parse_product(html, base_url=url)
        if gtin is not None:
            counters.with_gtin += 1
        if image_url is not None:
            counters.with_image += 1
        ean = canonical_ean(gtin) if gtin is not None else None
        if ean is None or image_url is None:
            continue  # rejected before any download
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


def meets_coverage_gate(*, pages: int, stored: int) -> bool:
    """True when a run may call itself green: nonzero pages and
    ``stored / pages >= 0.80`` (issue #308 decision 2 / AC3)."""
    return pages > 0 and stored / pages >= MIN_COVERAGE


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
    args = ap.parse_args()

    # Same location guard as the dry run (issue #388 item 1): reject the
    # repo root AND any root inside /tmp (resolved prefix).
    try:
        root = validate_photo_root(args.root)
    except PhotoStoreError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    # One shared LocatorHttp for sitemap, product pages and image
    # downloads (issue #308 decision 1): robots + throttle + retries in
    # exactly one place.
    http = LocatorHttp(log_path=_REPO_ROOT / "evidence" / "tommy-308" / "fetch-log.txt")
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
        counters = crawl(http, store, pages, index=index)
    finally:
        store.close()
        # The caller owns the shared client (PhotoStore.close() only
        # closes a client it created itself).
        http.close()

    print(
        f"pages={counters.pages} with_gtin={counters.with_gtin} "
        f"with_image={counters.with_image} stored={counters.stored}"
    )
    print(
        f"fetch_errors={counters.fetch_errors} "
        f"store_errors={counters.store_errors} "
        f"index_errors={counters.index_errors}"
    )
    print(f"Photos root: {root}")
    if args.dry_db:
        print("--dry-db: skipped staging DB write.")

    if not meets_coverage_gate(pages=counters.pages, stored=counters.stored):
        print(
            "ERROR: coverage gate failed: need nonzero pages and "
            f"stored/pages >= {MIN_COVERAGE:.2f}",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
