"""Shared product-photo fetch helper (issue #388, epic #306 items 1–5).

The source tickets #307 (Konzum), #308 (Tommy), #310 (Zoocity/dm/Spar/
Kaufland) and #312 (Open Food Facts) all say "download via the shared
helper" — this module IS that helper, so the etiquette rules are enforced
in exactly one place:

* every request goes through :class:`~crawler.store.locator.LocatorHttp`,
  which enforces robots.txt per host (fail closed on robots outage, RFC
  9309), at most one request per second per host, a generic User-Agent,
  one retry on transient failures and manual per-hop redirect handling;
* images are stored under ``<root>/<source>/<ean>.<ext>`` — never in the
  repository, never in /tmp (issue #388 item 1);
* a WebP thumbnail (max 320 px, quality 75) is stored under
  ``<root>/thumb/<ean>.webp``;
* every fetch appends one line to ``<root>/progress.jsonl`` so a run is
  resumable: a photo already on disk with the same content is never
  re-downloaded and never rewritten;
* when an EAN has candidates from several sources the priority is
  Open Food Facts (CC-BY-SA, attribution kept via the ``licence`` column)
  over chain page photos (issue #388 item 4).

The ``product_photo`` table (issue #388 item 2) is documented by
:data:`PRODUCT_PHOTO_DDL`, which is kept in sync with
``service/db/psql.sql`` and ``service/db/migrations/`` (a test asserts
the agreement). Lanes never apply DDL to prod: the migration ships with
the normal release; staging writes go to the operator's staging DB only.

Unit tests inject ``httpx.MockTransport`` and a temp root, so the suite
never touches a live site (same pattern as ``crawler.store.locator``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit, urlparse

from PIL import Image

from crawler.store.locator import LocatorError, LocatorHttp

logger = logging.getLogger(__name__)

#: Source label for Open Food Facts photos (the ``source`` column value).
OFF_SOURCE = "off"

#: Versionless base licence string for OFF photos. Product images on Open
#: Food Facts are CC-BY-SA; attribution must travel with the file (issue
#: #388 item 4). The VERSION is deliberately NOT baked in here: each image's
#: actual licence version lives in the OFF product-page metadata
#: (``<meta itemprop="license">``), and :func:`off_licence_from_metadata`
#: derives the precise string from it. Hardcoding a version (e.g. "3.0")
#: would mislabel images licensed under a different version (Luna FIX round
#: 5, PR #395 finding 1).
OFF_IMAGE_LICENSE = (
    "CC-BY-SA (Open Food Facts); see https://world.openfoodfacts.org/data"
)

#: Fallback licence string for an OFF image whose OWN metadata does not
#: CONFIRM the licence: missing, unparsable, or naming a different licence.
#: Luna FIX round 9 (PR #395): the old fallback labelled every such image
#: CC-BY-SA (via :data:`OFF_IMAGE_LICENSE` / :func:`license_for`), which can
#: expose incorrect attribution in ``X-Photo-Licence``. Unconfirmed
#: attribution is now marked as such here; the ACTUAL licence string is
#: used only when the metadata names it (:func:`off_licence_from_metadata`).
OFF_IMAGE_LICENSE_UNCONFIRMED = (
    "unknown (Open Food Facts image; attribution unconfirmed - "
    "see https://world.openfoodfacts.org/data)"
)

#: The ONLY host a CC licence URL may come from (Luna FIX round 10, PR
#: #395). The old parser substring-matched "creativecommons.org/licenses/
#: ..." ANYWHERE in the metadata string, so an attacker-controlled host
#: (e.g. ``https://evil.example/creativecommons.org/licenses/by-sa/4.0/``)
#: was accepted as a genuine CC licence. :func:`off_licence_from_metadata`
#: now parses the URL and checks scheme + hostname BEFORE this path match.
_CC_LICENSE_HOST = "creativecommons.org"

#: Matches the PATH of a genuine Creative Commons licence URL, e.g.
#: ``/licenses/by-sa/4.0/`` -> ("by-sa", "4.0"). Anchored: the whole path
#: must be ``/licenses/<code>/<version>`` (one optional trailing slash).
#: Case-insensitive like the old regex; the code is lower-cased by the
#: caller. The scheme/host are NOT matched here (see :data:`_CC_LICENSE_HOST`).
_CC_LICENSE_PATH_RE = re.compile(
    r"^/licenses/([a-z0-9-]+)/(\d+(?:\.\d+)?)/?$", re.IGNORECASE
)


def off_licence_from_metadata(license_url: str | None) -> str:
    """Licence string for an OFF image from its ACTUAL metadata URL.

    ``license_url`` is the ``content`` of the OFF product page's
    ``<meta itemprop="license">`` (a creativecommons.org/licenses/<code>/
    <version>/ URL). The URL is PARSED and must be genuine: scheme
    ``https``, hostname exactly ``creativecommons.org`` (case-insensitive)
    and path ``licenses/<code>/<version>`` (Luna FIX round 10, PR #395 —
    the old substring regex accepted ANY host embedding the CC path, e.g.
    ``https://evil.example/creativecommons.org/licenses/by-sa/4.0/``, and
    any scheme). When it names CC-BY-SA, the returned string carries the
    real version. When it names a DIFFERENT Creative Commons licence, the
    returned string carries that ACTUAL licence (code + version from the
    URL), never a CC-BY-SA relabel. When it is missing, unparsable, or not
    a genuine CC URL, the returned string is the unconfirmed base — an
    "unknown" value, never a fabricated CC-BY-SA claim (Luna FIX rounds 5,
    9 and 10, PR #395).
    """
    if not license_url:
        return OFF_IMAGE_LICENSE_UNCONFIRMED
    # Luna FIX round 10 (PR #395): parse the URL; require HTTPS with the
    # hostname EXACTLY creativecommons.org (urlparse lower-cases the
    # hostname, so the comparison is case-insensitive) before the path is
    # matched. Everything else — attacker hosts, http://, hostless paths —
    # falls through to the unconfirmed base.
    parsed = urlparse(license_url)
    if parsed.scheme != "https" or parsed.hostname != _CC_LICENSE_HOST:
        return OFF_IMAGE_LICENSE_UNCONFIRMED
    match = _CC_LICENSE_PATH_RE.match(parsed.path)
    if match is None:
        return OFF_IMAGE_LICENSE_UNCONFIRMED
    code, version = match.group(1).lower(), match.group(2)
    if code != "by-sa":
        # A different CC licence: carry the ACTUAL code and version from
        # the metadata URL, never relabel it CC-BY-SA (Luna round 9).
        return f"CC-{code.upper()} {version} (Open Food Facts); see {license_url}"
    return f"CC-BY-SA {version} (Open Food Facts); see {license_url}"


#: License string for chain page photos. Chain imagery stays the chain's
#: property; we store it for display inside the family-gated app only
#: (epic #306; owner ruling #178 is overridden for this gated scope).
CHAIN_IMAGE_LICENSE = "proprietary (chain website; display only)"

#: Source priority when an EAN has several candidates (issue #388 item 4):
#: OFF first, then any other source in the caller's order.
SOURCE_PRIORITY: tuple[str, ...] = (OFF_SOURCE,)

#: Thumbnail constraints (issue #388 item 1): max 320 px on the longest
#: side, WebP, quality 75.
THUMB_MAX_PX = 320
THUMB_QUALITY = 75
THUMB_FORMAT = "WEBP"

#: Hard cap on decoded image size (Luna FIX round 3, PR #395 finding 2):
#: 100 megapixels. Stricter than Pillow's own default (178_956_970) and
#: enforced EVEN when Pillow's global limit is disabled; oversized images
#: raise PhotoStoreError (including Pillow's DecompressionBombError, which
#: is not an OSError subclass and used to crash fetch_best).
MAX_DECODE_PIXELS = 100_000_000

#: Resumability log (issue #388 item 3): one JSON line per fetch attempt,
#: appended under the store root.
PROGRESS_FILENAME = "progress.jsonl"

#: Extensions accepted for stored originals.
_VALID_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif"})

#: EAN shape guard, same rule as product_info (8–14 digits).
_EAN_RE = re.compile(r"^[0-9]{8,14}$")

#: Safe source-identifier guard (Luna FIX round 4, PR #395 finding). ``source``
#: is interpolated into filesystem paths (``<root>/<source>/...`` and
#: ``<root>/thumb/<source>/...``), so an unsafe value such as ``../../etc`` or
#: ``a/b`` would ESCAPE PHOTO_ROOT and write fetched files outside the store.
#: A valid source must START with a letter/digit and then contain only
#: ``[a-z0-9_-]`` — no path separators, no dots, no leading punctuation, no
#: spaces. This rejects every traversal shape while allowing real source ids
#: (``off``, ``konzum``, ``konzum-dpd_2``).
_SAFE_SOURCE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def is_valid_ean(ean: str | None) -> bool:
    """True when ``ean`` is a real EAN (8–14 digits), the same shape guard
    product_info / product_photo enforce. Callers filter their input lists
    with this before fetching."""
    return bool(ean) and bool(_EAN_RE.match(ean))


def is_valid_source(source: str | None) -> bool:
    """True when ``source`` is a safe single path segment (see
    :data:`_SAFE_SOURCE_RE`). Callers validate with this BEFORE any path is
    built so a traversal-shaped source can never escape PHOTO_ROOT."""
    return bool(source) and bool(_SAFE_SOURCE_RE.match(source.strip()))


class PhotoStoreError(Exception):
    """A photo fetch or parse failed in a way the caller should report."""


_TMP_ROOT = Path("/tmp")
_REPO_ROOT = Path(__file__).resolve().parents[2]


def validate_photo_root(root: str | Path, *, allow_tmp_root: bool = False) -> Path:
    """Return ``root`` resolved, rejecting roots inside the repo or /tmp.

    Single source of truth for the issue #388 item-1 location rule: photo
    files may only be written under a root that is OUTSIDE the repository
    and OUTSIDE /tmp. The check compares RESOLVED paths (symlinks followed,
    relative paths anchored at cwd), so ``/tmp/photos``, ``/tmp`` itself
    and symlinked aliases are all rejected — not just the literal string
    ``/tmp`` (Luna FIX round 6, PR #395: the old dry-run guard used string
    equality and let ``--root /tmp/photos`` through).

    ``allow_tmp_root`` is an explicit opt-in for test suites whose tmp_path
    fixture lives under /tmp on CI; production callers (the dry run, the
    service) must not set it.
    """
    resolved = Path(root).resolve()
    if resolved.is_relative_to(_REPO_ROOT):
        raise PhotoStoreError(
            f"photo root {root} resolves inside the repository ({_REPO_ROOT}); "
            "images must live outside the repo (issue #388 item 1)"
        )
    if not allow_tmp_root and resolved.is_relative_to(_TMP_ROOT):
        raise PhotoStoreError(
            f"photo root {root} resolves inside {_TMP_ROOT}; "
            "images must live outside /tmp (issue #388 item 1)"
        )
    return resolved


def license_for(source: str) -> str:
    """License string that must travel with a photo from ``source``.

    For OFF this is the fallback used when no per-image metadata licence is
    available: the unconfirmed base (Luna FIX round 9, PR #395), never a
    CC-BY-SA claim. Chain photos keep their proprietary/display-only label.
    """
    if source == OFF_SOURCE:
        return OFF_IMAGE_LICENSE_UNCONFIRMED
    return CHAIN_IMAGE_LICENSE


# -- layout ------------------------------------------------------------------


def original_path(root: Path, source: str, ean: str, ext: str) -> Path:
    """``<root>/<source>/<ean>.<ext>`` — never in a repo, never /tmp."""
    return Path(root) / source / f"{ean}{ext}"


def thumb_path(root: Path, ean: str, source: str) -> Path:
    """``<root>/thumb/<source>/<ean>.webp`` — per source (Luna FIX round 3,
    PR #395 finding 1). Every source used to write the SAME
    ``thumb/<ean>.webp``, so a later chain fetch REPLACED the OFF thumbnail
    while the full-size lookup still preferred OFF — users saw different
    product photos depending on size. Per-source thumbs keep each source's
    thumbnail intact; :func:`find_stored_thumb` selects the OFF one when
    present, matching the full-size lookup's preference."""
    return Path(root) / "thumb" / source / f"{ean}.webp"


def _is_valid_image(path: Path) -> bool:
    """True iff ``path`` exists and Pillow can fully decode it.

    Broad ``except Exception`` on purpose: Pillow raises many error types
    for unreadable files — UnidentifiedImageError, OSError AND
    DecompressionBombError (which subclasses Exception directly, not
    OSError; Luna FIX round 3, PR #395 finding 2)."""
    if not path.is_file():
        return False
    try:
        with Image.open(path) as img:
            img.load()
        return True
    except Exception:
        return False


def find_stored_thumb(root: Path, ean: str) -> Path | None:
    """Thumbnail for ``ean``, OFF preferred (Luna FIX round 3, PR #395
    finding 1) — mirrors :func:`find_stored_photo`'s preference so
    ``size=thumb`` and ``size=full`` never show different product photos.

    Returns the OFF thumb when present and valid, else any stored VALID
    thumb, else None. The EAN is validated before any glob (wildcards are
    no match, never a crash — same contract as :func:`find_stored_photo`).
    """
    if not is_valid_ean(ean):
        return None
    root = Path(root)
    off = root / "thumb" / OFF_SOURCE / f"{ean}.webp"
    if _is_valid_image(off):
        return off
    thumb_root = root / "thumb"
    if not thumb_root.is_dir():
        return None
    for p in sorted(thumb_root.glob(f"*/{ean}.webp")):
        if _is_valid_image(p):
            return p
    return None


def find_stored_photo(root: Path, ean: str) -> Path | None:
    """Full-size original for ``ean``, OFF preferred (issue #388 item 4).

    Scans ``<root>/<source>/<ean>.*`` excluding the thumb directory and
    non-image files; returns the OFF file when present, else any stored
    original, else None. The API route (service/routers/v2.py) and the
    source tickets share this one lookup.

    The EAN is validated BEFORE the glob: ``ean`` is interpolated into the
    pattern, so a wildcard (``*``, ``?``, ``[...]``) would otherwise match
    OTHER products' files and the public full-size route could return a
    different product's photo (Luna FIX, PR #395 finding 1). Invalid input
    is no match, never a crash.
    """
    if not is_valid_ean(ean):
        return None
    root = Path(root)
    candidates = [
        p
        for p in root.glob(f"*/{ean}.*")
        if p.is_file()
        and p.parent.name != "thumb"
        and p.suffix.lower() in _VALID_EXTENSIONS
    ]
    for p in candidates:
        if p.parent.name == OFF_SOURCE:
            return p
    return candidates[0] if candidates else None


# -- schema ------------------------------------------------------------------

#: Canonical DDL for the ``product_photo`` table (issue #388 item 2). Kept
#: byte-identical in column set with service/db/psql.sql and
#: service/db/migrations/2026-12-11_product_photo.sql (test asserts).
PRODUCT_PHOTO_DDL = """
CREATE TABLE IF NOT EXISTS product_photo (
    ean        TEXT NOT NULL,
    source     TEXT NOT NULL,
    source_url TEXT,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    sha256     TEXT NOT NULL,
    width      INTEGER,
    height     INTEGER,
    licence    TEXT,
    CONSTRAINT product_photo_pk PRIMARY KEY (ean, source),
    CONSTRAINT product_photo_ean_shape CHECK (ean ~ '^[0-9]{8,14}$')
);
"""

#: Upsert for one photo row (asyncpg placeholders). Re-storing the same
#: (ean, source) refreshes the metadata; it never duplicates.
PHOTO_UPSERT_SQL = """
INSERT INTO product_photo
    (ean, source, source_url, fetched_at, sha256, width, height, licence)
VALUES ($1, $2, $3, CURRENT_TIMESTAMP, $4, $5, $6, $7)
ON CONFLICT (ean, source) DO UPDATE SET
    source_url = EXCLUDED.source_url,
    fetched_at = CURRENT_TIMESTAMP,
    sha256     = EXCLUDED.sha256,
    width      = EXCLUDED.width,
    height     = EXCLUDED.height,
    licence    = EXCLUDED.licence
"""


# -- record ------------------------------------------------------------------


@dataclass(frozen=True)
class PhotoRecord:
    """One stored photo and its provenance (mirrors the product_photo row).

    ``cached`` is True when no bytes were written on this call: either the
    download was skipped (the store already had this photo) or the fetched
    bytes had the same sha256 as the stored file (issue #388 item 3:
    "skip if sha256 unchanged" — identical bytes never rewrite the file).
    """

    ean: str
    source: str
    source_url: str
    sha256: str
    width: int
    height: int
    licence: str
    path: Path
    thumb_path: Path
    fetched_at: datetime
    cached: bool


# -- store -------------------------------------------------------------------


class PhotoStore:
    """Fetches product photos into the store layout and tracks progress.

    Etiquette (robots.txt, <= 1 req/s per host, generic UA, retries) is
    enforced by the injected :class:`LocatorHttp`; by default one is
    created for this store and closed with it. Pass ``http`` to share a
    client (the caller then owns it). ``root`` must be outside the
    repo and outside /tmp (issue #388 item 1; enforced by
    :func:`validate_photo_root`, so a caller cannot bypass the rule by
    constructing the store directly); /mnt/e/cjena/photos in prod.
    ``allow_tmp_root=True`` is an explicit opt-in for test suites whose
    tmp_path fixture lives under /tmp on CI — production callers keep the
    default (Luna FIX round 6, PR #395).
    """

    def __init__(
        self,
        root: str | Path,
        http: LocatorHttp | None = None,
        *,
        allow_tmp_root: bool = False,
    ):
        self.root = validate_photo_root(root, allow_tmp_root=allow_tmp_root)
        self._owns_http = http is None
        self._http = http if http is not None else LocatorHttp(log_path=None)

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> PhotoStore:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- paths ---------------------------------------------------------------

    def original_path(self, source: str, ean: str, ext: str) -> Path:
        return original_path(self.root, source, ean, ext)

    def thumb_path(self, ean: str, source: str) -> Path:
        return thumb_path(self.root, ean, source)

    # -- fetching ------------------------------------------------------------

    def fetch(
        self,
        ean: str,
        source: str,
        url: str,
        *,
        force: bool = False,
        licence: str | None = None,
    ) -> PhotoRecord:
        """Store the photo at ``url`` for ``ean`` from ``source``.

        ``licence`` is the attribution string resolved from the source's
        ACTUAL metadata (for OFF, :func:`off_licence_from_metadata`); when
        omitted the record falls back to :func:`license_for` — the
        unconfirmed base for OFF, never a CC-BY-SA claim. The version is
        never hardcoded (Luna FIX rounds 5 and 9, PR #395).

        Raises:
            PhotoStoreError: bad EAN/source, unparsable image bytes, or a
                write failure.
            LocatorBlocked: robots.txt disallows the host (including a
                fail-closed host) or upstream returned 403 — the caller
                should skip this host.
            LocatorError: any other fetch failure (HTTP status, network).
        """
        if not _EAN_RE.match(ean or ""):
            raise PhotoStoreError(f"invalid EAN {ean!r}: expected 8-14 digits")
        if not source or not source.strip():
            raise PhotoStoreError("source must be a non-empty string")
        source = source.strip()
        # Luna FIX round 4 (PR #395): validate the source BEFORE constructing
        # either path. ``source`` is interpolated into ``<root>/<source>/...``
        # and ``<root>/thumb/<source>/...``, so an unsafe value (``../../etc``,
        # ``a/b``, ``so urce``) would escape PHOTO_ROOT.
        if not is_valid_source(source):
            raise PhotoStoreError(
                f"invalid source {source!r}: expected a safe identifier "
                "matching [a-z0-9][a-z0-9_-]* (no path separators, dots, "
                "spaces or leading punctuation)"
            )

        ext = _extension_for(url)
        path = self.original_path(source, ean, ext)
        thumb = self.thumb_path(ean, source)
        existing_sha = _file_sha256(path) if path.is_file() else None
        # The caller-supplied licence (resolved from the source's actual
        # metadata) wins; otherwise fall back to license_for — the
        # unconfirmed base for OFF. A fabricated CC-BY-SA claim is never
        # stored (Luna FIX rounds 5 and 9, PR #395).
        resolved_licence = licence if licence else license_for(source)

        if existing_sha is not None and not force:
            # Cache hit: never re-download a photo already on disk. But an
            # interrupted prior write can leave the ORIGINAL stored and the
            # THUMB missing OR CORRUPT — regenerate the thumb from the
            # cached original so the API never 404s size=thumb forever
            # (Luna FIX, PR #395 finding 2; corrupt case: Luna FIX round 2).
            # Still no network request.
            if not self._thumb_is_valid(thumb):
                self._write_thumb_from_file(path, thumb)
            self._prune_stale_originals(ean, source, path)
            self._append_progress(
                ean, source, url, existing_sha, path, thumb, cached=True
            )
            return self._record_from_file(
                ean, source, url, path, thumb, cached=True, licence=resolved_licence
            )

        resp = self._http.get(url)  # robots + throttle + retry; raises above
        data = resp.content
        sha = hashlib.sha256(data).hexdigest()

        if existing_sha == sha:
            # Same bytes: do NOT rewrite the original (issue #388 item 3);
            # regenerate the thumb only if it is missing or corrupt.
            if not self._thumb_is_valid(thumb):
                self._write_thumb_from_file(path, thumb)
            self._prune_stale_originals(ean, source, path)
            self._append_progress(ean, source, url, sha, path, thumb, cached=True)
            return self._record_from_file(
                ean, source, url, path, thumb, cached=True, licence=resolved_licence
            )

        # Luna FIX (PR #395 round 2): generate + validate the thumbnail
        # BEFORE committing the original. If thumb generation fails, the
        # original must NOT be left behind as a cache hit for the next
        # fetch (which would serve a record without a usable thumb).
        width, height = self._write_thumb(data, thumb)
        self._write_original(path, data)
        # Luna FIX round 7 (PR #395): the URL extension may have changed
        # since the previous fetch; remove the stale same-(ean, source)
        # original so find_stored_photo's glob (<root>/<source>/<ean>.*)
        # can no longer return either file. Only after the new original is
        # committed, so a failed write never loses the old photo.
        self._prune_stale_originals(ean, source, path)
        self._append_progress(ean, source, url, sha, path, thumb, cached=False)
        return PhotoRecord(
            ean=ean,
            source=source,
            source_url=url,
            sha256=sha,
            width=width,
            height=height,
            licence=resolved_licence,
            path=path,
            thumb_path=thumb,
            fetched_at=datetime.now().astimezone(),
            cached=False,
        )

    def fetch_best(
        self,
        ean: str,
        candidates: dict[str, str],
        *,
        licences: dict[str, str] | None = None,
    ) -> PhotoRecord | None:
        """Store the best available photo for ``ean`` (issue #388 item 4).

        ``candidates`` maps source -> image URL. Sources are tried in
        :data:`SOURCE_PRIORITY` order (OFF first), then in the caller's
        order; the first source that yields a photo wins. A source that is
        robots-blocked, 404s or serves unparsable bytes falls through to
        the next candidate. Returns None when no candidate yields a photo.

        ``licences`` (optional) maps source -> the attribution string
        resolved from that source's ACTUAL metadata (for OFF,
        :func:`off_licence_from_metadata`); it is forwarded to
        :meth:`fetch` so the stored row carries the real licence version
        (Luna FIX round 5, PR #395 finding 1).
        """
        ordered = [s for s in SOURCE_PRIORITY if s in candidates]
        ordered += [s for s in candidates if s not in SOURCE_PRIORITY]
        for source in ordered:
            url = candidates[source]
            lic = licences.get(source) if licences else None
            try:
                return self.fetch(ean, source, url, licence=lic)
            except (LocatorError, PhotoStoreError) as exc:
                logger.info(
                    "photo: %s source %s unavailable (%s); trying next candidate",
                    ean,
                    source,
                    exc,
                )
                continue
        return None

    # -- internals -----------------------------------------------------------

    def _write_original(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)  # atomic: no partial file under a concurrent read

    def _prune_stale_originals(self, ean: str, source: str, keep: Path) -> None:
        """Remove other stored originals for the SAME (ean, source).

        Luna FIX round 7 (PR #395): when the photo URL's extension changes
        (``photo.jpg`` -> ``photo.png``), the new original is written under
        the new extension while the old file stayed behind; find_stored_photo
        globs ``<root>/<source>/<ean>.*`` and could return EITHER file, so
        the API could serve a stale photo. Deleting the stale file (only
        after the replacement is committed) keeps the lookup deterministic.

        Scope: only files under ``<root>/<source>/`` matching ``<ean>.*``
        with a valid image extension are removed — other EANs, other
        sources, non-image files and in-flight ``.tmp`` writes are left
        alone. ``ean``/``source`` are validated by fetch() before this runs,
        so the glob pattern cannot escape the source directory. An unlink
        failure is logged, not raised: the photo itself is already stored.
        """
        keep_resolved = keep.resolve()
        for stale in self.root.glob(f"{source}/{ean}.*"):
            if (
                not stale.is_file()
                or stale.suffix.lower() not in _VALID_EXTENSIONS
                or stale.resolve() == keep_resolved
            ):
                continue
            try:
                stale.unlink()
            except OSError as exc:
                logger.warning(
                    "photo: could not remove stale original %s (%s); "
                    "the lookup may still see it until the next fetch",
                    stale,
                    exc,
                )

    def _write_thumb(self, data: bytes, thumb: Path) -> tuple[int, int]:
        # Broad except on purpose (Luna FIX round 3, PR #395 finding 2):
        # Pillow raises DecompressionBombError for oversized images, which
        # subclasses Exception DIRECTLY (not OSError/UnidentifiedImageError)
        # and used to crash fetch instead of falling through. Every decode
        # failure must become a PhotoStoreError.
        try:
            img = Image.open(BytesIO(data))
        except Exception as exc:
            raise PhotoStoreError(f"not a valid image: {exc}") from exc
        width, height = img.size
        # Explicit cap enforced even when Pillow's own global limit is
        # disabled (Image.MAX_IMAGE_PIXELS = None).
        if width * height > MAX_DECODE_PIXELS:
            raise PhotoStoreError(
                f"image too large: {width}x{height} = {width * height} px "
                f"> {MAX_DECODE_PIXELS} px"
            )
        try:
            img.load()
        except Exception as exc:
            raise PhotoStoreError(f"not a valid image: {exc}") from exc
        if img.mode not in ("RGB", "RGBA", "L"):
            img = img.convert("RGB")
        img.thumbnail((THUMB_MAX_PX, THUMB_MAX_PX))
        thumb.parent.mkdir(parents=True, exist_ok=True)
        img.save(thumb, format=THUMB_FORMAT, quality=THUMB_QUALITY)
        return width, height

    def _write_thumb_from_file(self, path: Path, thumb: Path) -> None:
        self._write_thumb(path.read_bytes(), thumb)

    def _thumb_is_valid(self, thumb: Path) -> bool:
        """True iff ``thumb`` exists AND loads as a real image.

        Covers both the missing case (Luna FIX round 1) and the CORRUPT
        case (present but unreadable — an interrupted or partial write):
        a corrupt thumb must be regenerated from the cached original, not
        served as-is (Luna FIX, PR #395 round 2). Delegates to the shared
        :func:`_is_valid_image`, which also treats Pillow's
        DecompressionBombError as "invalid" (round 3)."""
        return _is_valid_image(thumb)

    def _record_from_file(
        self,
        ean: str,
        source: str,
        url: str,
        path: Path,
        thumb: Path,
        *,
        cached: bool,
        licence: str | None = None,
    ) -> PhotoRecord:
        sha = _file_sha256(path)
        assert sha is not None
        try:
            with Image.open(path) as img:
                width, height = img.size
        except Exception as exc:  # incl. DecompressionBombError (round 3)
            raise PhotoStoreError(f"stored file is not a valid image: {path}") from exc
        return PhotoRecord(
            ean=ean,
            source=source,
            source_url=url,
            sha256=sha,
            width=width,
            height=height,
            licence=licence if licence else license_for(source),
            path=path,
            thumb_path=thumb,
            fetched_at=datetime.now().astimezone(),
            cached=cached,
        )

    def _append_progress(
        self,
        ean: str,
        source: str,
        url: str,
        sha: str,
        path: Path,
        thumb: Path,
        *,
        cached: bool,
    ) -> None:
        record = {
            "ean": ean,
            "source": source,
            "url": url,
            "sha256": sha,
            "path": str(path),
            "thumb": str(thumb),
            "cached": cached,
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        line = json.dumps(record, ensure_ascii=False)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            with open(self.root / PROGRESS_FILENAME, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:  # progress logging must never break a fetch
            logger.warning("photo: could not append progress log: %s", exc)


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _extension_for(url: str) -> str:
    """File extension for the stored original; .jpg when the URL has none
    or an unknown one."""
    ext = Path(urlsplit(url).path).suffix.lower()
    return ext if ext in _VALID_EXTENSIONS else ".jpg"
