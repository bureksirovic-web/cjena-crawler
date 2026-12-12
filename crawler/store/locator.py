"""Chain store-locator fetchers (cjena-crawler #177, lane 1).

The chains publish an official store locator ("trgovine" / "prodajna
mjesta"): a map of every store with the coordinates the chain itself uses.
Those coordinates are authoritative, so a hit from here implies
``geo_source='chain'`` and ``geo_quality='exact'`` (the schema contract in
geo-177-contract.md). This module turns each locator into a list of
:class:`LocatorHit` records; the backfill job (lane 3) joins them to
``stores`` rows and never invents a coordinate.

Framework
---------
Adding a chain is one small function registered with
:func:`register_locator`::

    @register_locator("mychain")
    def fetch_mychain(http: LocatorHttp) -> list[LocatorHit]:
        payload = http.get_json("https://example.hr/api/stores/")
        return parse_mychain(payload)

The pure ``parse_*`` function is kept separate from the fetch so it can be
unit-tested against a saved fixture with no network. :func:`fetch_chain_locator`
dispatches on the chain code through the registry below; an unregistered chain
raises :class:`LocatorUnsupported` so the caller (lane 3) can fall through to
the geocoder.

Network etiquette (mandatory, geo-177-contract.md)
--------------------------------------------------
Every request goes through :class:`LocatorHttp`, which enforces, per host:

* at most one request per second (:attr:`LocatorHttp.MIN_INTERVAL`),
* ``robots.txt`` fetched and honoured before the first crawl request;
  redirects are followed manually, hop by hop, and every redirect target
  is re-checked against ``robots.txt`` and throttled before it is fetched,
* OPT-IN SSRF guard (``LocatorHttp(url_validator=...)``, Luna FIX PR
  #473): every URL about to be requested — the initial one and every
  redirect hop alike — is validated BEFORE any network request; a URL the
  validator rejects is refused (LocatorBlocked) and never fetched.
  STRICT mode (``strict_403=True``) routes through the ONE consolidated
  fetch guard BY DEFAULT (STOP-rule ruling, issue #310 / PR #473): the
  validator defaults to :func:`is_fetchable_public_url` and the transport
  to :class:`PinnedIPTransport` — there are no per-crawler ad-hoc URL
  checks; see the guard contract in the "consolidated fetch guard"
  section below.
* ``robots.txt`` failures fail closed (RFC 9309): 4xx except 429 is
  treated as "no rules" (allow all), while 429, 5xx and network errors
  disallow everything for that host,
* OPT-IN strict mode (``LocatorHttp(strict_403=True)``, issue #310): a
  robots.txt 403 fails closed instead of allowing all, and BOTH a robots
  403 and a content 403 mark the host as blocked for the rest of the
  run — every later request to that host is refused from the run-level
  memory without touching the network (:attr:`LocatorHttp.blocked_hosts`).
  The default (``strict_403=False``) behaviour is unchanged: existing
  callers and tests/test_locator.py expect the per-request semantics.
* a generic user agent,
* a timeout plus exactly one retry on a transient failure,
* a log line (timestamp, method, URL, status, bytes) for every fetch,
  appended to ``evidence/locator-177/fetch-log.txt``.

Unit tests inject ``httpx.MockTransport`` and a temp log path, so the suite
never touches a live site.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx
import idna

logger = logging.getLogger(__name__)

#: Value stored in ``stores.geo_source`` for coordinates from a chain locator.
GEO_SOURCE = "chain"
#: Value stored in ``stores.geo_quality``; locator coordinates are official.
GEO_QUALITY = "exact"

#: Croatia bounding box (lat_min, lon_min, lat_max, lon_max) from the issue
#: #177 contract. A locator point outside it is a data error, not a store.
CROATIA_BBOX = (42.4, 13.4, 46.6, 19.5)

#: Default append target for the fetch log, relative to the repository root.
DEFAULT_FETCH_LOG = (
    Path(__file__).resolve().parents[2] / "evidence" / "locator-177" / "fetch-log.txt"
)


class LocatorError(Exception):
    """A locator fetch or parse failed in a way the caller should report."""


class LocatorHttpStatus(LocatorError):
    """An HTTP error response; :attr:`status_code` carries the status."""

    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


class LocatorUnsupported(LocatorError):
    """No locator fetcher is registered for this chain code."""


class LocatorBlocked(LocatorError):
    """Upstream refuses us: robots.txt disallow, or an HTTP 403."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class UnapprovedHostError(LocatorError):
    """A URL's host is not an approved public host (fetch guard)."""


# ---------------------------------------------------------------------------
# Consolidated fetch guard (STOP-rule ruling, issue #310 / PR #473)
# ---------------------------------------------------------------------------
#
# ONE shared pinned-transport helper that ALL crawl fetch paths route
# through (scripts/photo_store_chains.py + LocatorHttp strict-403 mode).
# No per-crawler ad-hoc URL checks. The guard's complete contract, all
# enforced BEFORE any socket is opened:
#
# 1. Resolve ALL A/AAAA records; reject the URL if ANY resolved address is
#    non-global (private, loopback, link-local, CGNAT 100.64/16). Fail-
#    closed on ambiguity (some-public-some-private is rejected).
# 2. Pin the validated IP for the connection (connect to the pinned IP,
#    not a re-resolved hostname) so DNS cannot change between validation
#    and fetch (DNS rebinding).
# 3. Port: must parse as an integer in 1..65535; reject nonnumeric /
#    out-of-range ports in the guard — never let parts.port raise at
#    connect time.
# 4. Normalize the hostname for any blocking/caching key: lowercase,
#    IDN/punycode-normalized, default port stripped. The strict-403
#    blocked-host set uses the normalized form.
# 5. Re-run checks 1-3 on EVERY redirect hop; a redirect to a non-global
#    or unvalidated target is rejected.
#
# Ambiguous/partial DNS: reject (fail-closed); log the distinct token
# once, never retry-with-fallback.
# ---------------------------------------------------------------------------

#: Hostnames that look numeric but are not valid IP literals (e.g. 127.1).
_NUMERIC_HOST_RE = re.compile(r"\d+(?:\.\d+)*")

#: hostname -> the first validated GLOBAL address recorded at guard time.
#: A hostname is recorded only when ALL its resolved addresses are globally
#: routable; PinnedIPTransport then connects to the recorded IP instead of
#: re-resolving the hostname. Bounded by the number of distinct hosts in a
#: run; single-threaded script, no locking needed.
_VALIDATED_ADDRESSES: dict[str, str] = {}

#: Distinct rejection tokens already logged (log-once rule, contract 1).
_logged_rejection_tokens: set[str] = set()


def normalize_host(host: str | None) -> str | None:
    """Canonical hostname form for blocking/caching keys (contract 4).

    Lowercased, IDN/punycode-normalized, trailing dot removed; ``None``
    passes through as ``None`` and the empty string as ``""``.

    The IDNA encoding uses the ``idna`` package (IDNA 2008) — the SAME
    canonical implementation httpx uses to put a hostname on the wire
    (``httpx/_urlparse.py``: ``idna.encode(host.lower())``). Luna FIX
    round 1 (cr#522): Python's builtin ``str.encode("idna")`` is IDNA
    2003 and disagrees with httpx on hosts like ``faß.de`` (builtin →
    ``fass.de``; httpx → ``xn--fa-hia.de``). A guard cache key built with
    the builtin codec would miss the transport's lookup key, so the
    hostname would be re-resolved at connect time and the DNS-rebinding
    pin (contract 2) would silently not apply. Using one implementation
    for URL validation, cache keys AND transport lookup closes that gap.

    Hosts the codec rejects (e.g. underscores) fall back to the lowercased
    raw form — pinning degrades to pass-through for them, never to a wrong
    key. Default ports never reach this function: callers derive the host
    from ``urlsplit().hostname``, which strips the default port itself.
    """
    if host is None:
        return None
    host = host.strip().lower().rstrip(".")
    if not host:
        return ""
    try:
        encoded = idna.encode(host.lower()).decode("ascii")
    except idna.IDNAError:
        return host
    return encoded.lower().rstrip(".")


def _is_global_addr(addr: str) -> bool:
    """True when ``addr`` is a globally-routable IP literal (contract 1).

    Accepts the address strings ``socket.getaddrinfo`` returns (IPv4 and
    IPv6), stripping any IPv6 scope/zone suffix. Non-parseable values are
    treated as non-global (fail-closed). ``ipaddress.is_global`` covers
    loopback, RFC1918 private, link-local (incl. cloud metadata), CGNAT
    100.64/16, IPv6 unique-local, benchmarking, documentation, reserved
    and unspecified ranges, and IPv4-mapped addresses.
    """
    try:
        return ipaddress.ip_address(addr.split("%", 1)[0]).is_global
    except ValueError:
        return False


def _log_rejection_once(token: str, reason: str) -> None:
    """Log a guard rejection for ``token`` at most once per run (contract
    1: log the distinct token once, never retry-with-fallback)."""
    if token in _logged_rejection_tokens:
        return
    _logged_rejection_tokens.add(token)
    logger.warning("fetch-guard: rejected %s (%s)", token, reason)


def resolve_addresses(host: str) -> list[str]:
    """Resolve ALL A/AAAA records for ``host`` (fail-closed: ``[]`` on failure).

    A DNS failure is a REJECTION (logged once per distinct token), never a
    crash: the guard is fail-closed, so an unresolvable host cannot be
    approved. Tests stub ``socket.getaddrinfo`` for determinism; live runs
    use real DNS.
    """
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        _log_rejection_once(host, "DNS resolution failed")
        return []
    addrs: list[str] = []
    seen: set[str] = set()
    for info in infos:
        addr = info[4][0]
        if isinstance(addr, str) and addr not in seen:
            seen.add(addr)
            addrs.append(addr)
    return addrs


def is_fetchable_public_url(
    url: str, *, resolver: Callable[[str], list[str]] | None = None
) -> bool:
    """True only when ``url`` is safe for this crawler to fetch.

    The consolidated fetch guard (STOP-rule ruling, issue #310 / PR #473):
    every crawl fetch path routes through this predicate — there are NO
    per-crawler ad-hoc URL checks. All contract points are enforced here,
    BEFORE any socket is opened:

    * scheme must be ``https`` (the #310 minimum bar; cleartext http, ftp,
      file, data and scheme-less URLs are rejected);
    * host must be present and not ``localhost`` / ``*.localhost``;
    * PORT (contract 3): must parse as an integer in 1..65535 —
      nonnumeric, zero and out-of-range ports are rejected HERE, so
      ``parts.port`` never raises at connect time;
    * IP literals must be globally routable (contract 1): loopback, RFC1918
      private, link-local incl. cloud metadata, CGNAT 100.64/16, IPv6
      unique-local and the other non-global ranges are rejected;
    * numeric-only hostnames that are not valid IP literals (``127.1``):
      resolver shortcuts can point at internal targets — rejected;
    * plain hostnames (contract 1): ALL resolved addresses must be globally
      routable. A mixed public+private response is REJECTED (fail-closed on
      ambiguity): the client could connect to any address in the response.
      DNS failure rejects too (logged once per distinct token, never
      retry-with-fallback).

    DNS-rebinding mitigation (contract 2): when a hostname is approved, its
    first resolved (global) address is recorded in
    :data:`_VALIDATED_ADDRESSES` under the NORMALIZED host key
    (:func:`normalize_host`), and :class:`PinnedIPTransport` makes the
    fetch connect to that validated IP instead of re-resolving the
    hostname. ``resolver`` is injectable for tests
    (``Callable[[str], list[str]] | None``); ``None`` uses real DNS
    (:func:`resolve_addresses`).
    """
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").rstrip(".")
        port = parts.port  # may raise ValueError: bad port (contract 3)
    except ValueError:
        return False
    if scheme != "https":
        return False
    if not host:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        if _NUMERIC_HOST_RE.fullmatch(host):
            return False
        resolve = resolver if resolver is not None else resolve_addresses
        addresses = resolve(host)
        if not addresses:
            return False  # DNS failure: resolve_addresses logged it once
        if not all(_is_global_addr(a) for a in addresses):
            _log_rejection_once(host, "ambiguous DNS: not all addresses global")
            return False
        key = normalize_host(host)
        _VALIDATED_ADDRESSES[key if key else host] = addresses[0]
        return True
    return addr.is_global


class PinnedIPTransport(httpx.BaseTransport):
    """httpx transport that pins validated hostnames to their IP
    (contract 2, DNS rebinding; STOP-rule ruling, issue #310 / PR #473).

    The fetch guard (:func:`is_fetchable_public_url`) approves a hostname
    only when ALL its resolved addresses are globally routable and records
    one of them in :data:`_VALIDATED_ADDRESSES` under the normalized host
    key. This transport rewrites such requests to connect to the validated
    IP directly, so a hostile resolver cannot swap in an internal address
    between guard time and connect time (TOCTOU). The original ``Host``
    header and TLS SNI stay on the original hostname, so the server still
    sees the right virtual host and the certificate is verified against
    the hostname, not the IP. Hostnames without a recorded validation
    (IP literals, unvalidated hosts) pass through unchanged.
    """

    def __init__(self, inner: httpx.BaseTransport | None = None) -> None:
        self._inner = inner if inner is not None else httpx.HTTPTransport()

    def close(self) -> None:
        self._inner.close()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        parts = urlsplit(str(request.url))
        host = (parts.hostname or "").rstrip(".")
        key = normalize_host(host) if host else None
        pinned_ip = _VALIDATED_ADDRESSES.get(key) if key else None
        if pinned_ip is None:
            return self._inner.handle_request(request)
        try:
            port = parts.port
        except ValueError:
            # A port httpx accepts but urlsplit rejects: fall back to
            # pass-through rather than crash the run.
            return self._inner.handle_request(request)
        host_literal = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
        netloc = f"{host_literal}:{port}" if port else host_literal
        request.url = httpx.URL(
            urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
        )
        original_host = parts.netloc.rsplit("@", 1)[-1]
        request.headers["Host"] = original_host
        request.extensions["sni_hostname"] = parts.hostname or host
        return self._inner.handle_request(request)


@dataclass(frozen=True)
class LocatorHit:
    """One store as published by a chain's official locator.

    The store identifier is either ``store_code`` (the chain's own store
    number, when the locator publishes one) or ``address`` (the normalized
    address the locator gives). Lane 3 joins on ``store_code`` when present
    and falls back to a normalized-address match otherwise. ``lat``/``lon``
    are exactly what the chain publishes; they are never interpolated.
    """

    chain_code: str
    lat: float
    lon: float
    store_code: str | None = None
    address: str | None = None
    name: str | None = None
    geo_source: str = GEO_SOURCE
    geo_quality: str = GEO_QUALITY

    @property
    def normalized_address(self) -> str | None:
        """Address folded for matching: case-, diacritic- and punctuation-insensitive.

        Returns ``None`` when the locator published no address. This is a
        matching aid for lane 3, not a rewrite of the stored address.
        """
        if self.address is None:
            return None
        text = unicodedata.normalize("NFKD", self.address)
        text = "".join(c for c in text if not unicodedata.combining(c))
        text = text.lower()
        text = re.sub(r"[^a-z0-9]+", " ", text)
        return re.sub(r"\s+", " ", text).strip()


def _in_croatia_bbox(lat: float, lon: float) -> bool:
    lat_min, lon_min, lat_max, lon_max = CROATIA_BBOX
    return lat_min <= lat <= lat_max and lon_min <= lon <= lon_max


class LocatorHttp:
    """A polite HTTP client for locator fetches.

    Enforces the network etiquette in the module docstring. Pass a
    ``transport`` (e.g. ``httpx.MockTransport``) and ``min_interval=0`` in
    tests to avoid live network access and sleeps.

    Owns an ``httpx.Client`` connection pool: close it with :meth:`close`
    (or ``with LocatorHttp() as http:``) when you are done. Callers that
    pass a client into :func:`fetch_chain_locator` keep ownership and must
    close it themselves.

    ``strict_403=True`` opts into strict refusal handling (issue #310):
    robots.txt 403 fails closed, and robots/content 403 mark the host in
    :attr:`blocked_hosts` so the rest of the run stops requesting it. The
    default ``strict_403=False`` keeps the original per-request semantics.
    """

    USER_AGENT = (
        "razbojnice-crawler/1.0 (store-locator; "
        "+https://github.com/bureksirovic-web/necesrazbojnice-crawler)"
    )
    TIMEOUT = 30.0
    MIN_INTERVAL = 1.0
    """Minimum seconds between two requests to the same host (<= 1 req/s)."""
    MAX_ATTEMPTS = 2
    """One attempt plus a single retry."""
    RETRY_BACKOFF = 2.0
    """Seconds to wait before the retry attempt."""
    RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
    MAX_REDIRECTS = 10
    """Maximum redirects followed per request before giving up."""

    def __init__(
        self,
        log_path: str | Path | None = DEFAULT_FETCH_LOG,
        transport: httpx.BaseTransport | None = None,
        min_interval: float | None = None,
        retry_backoff: float | None = None,
        strict_403: bool = False,
        url_validator: Callable[[str], bool] | None = None,
    ):
        self._log_path = Path(log_path) if log_path is not None else None
        self.min_interval = self.MIN_INTERVAL if min_interval is None else min_interval
        self.retry_backoff = (
            self.RETRY_BACKOFF if retry_backoff is None else retry_backoff
        )
        self.strict_403 = strict_403
        # OPT-IN SSRF guard (Luna FIX, PR #473): when set, every URL this
        # client is about to request — the initial one AND every redirect
        # hop — is checked with ``url_validator(url)`` BEFORE any network
        # request (including the robots.txt fetch of that host). A URL the
        # validator rejects is refused with LocatorBlocked and never
        # fetched. Default None keeps the pre-guard behaviour byte-for-byte.
        #
        # Consolidated fetch guard (STOP-rule ruling, issue #310 / PR #473):
        # strict-403 mode routes through the ONE shared guard BY DEFAULT —
        # the validator defaults to is_fetchable_public_url and the
        # transport to PinnedIPTransport. No per-crawler ad-hoc URL checks.
        if strict_403 and url_validator is None:
            url_validator = is_fetchable_public_url
        if strict_403 and transport is None:
            transport = PinnedIPTransport()
        self._url_validator = url_validator
        self._last_request: dict[str, float] = {}
        self._robots: dict[str, RobotFileParser | None] = {}
        self._blocked_hosts: set[str] = set()
        self._client = httpx.Client(
            timeout=self.TIMEOUT,
            # Redirects are followed manually in get()/_ensure_robots() so
            # every hop can be re-checked against robots.txt and throttled;
            # httpx's internal following would bypass both (S2 finding #2).
            follow_redirects=False,
            transport=transport,
            headers={
                "User-Agent": self.USER_AGENT,
                "Accept": "application/json, text/html, */*",
            },
        )

    def close(self) -> None:
        """Close the underlying connection pool."""
        self._client.close()

    def __enter__(self) -> LocatorHttp:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- run-level blocking (strict mode, issue #310) ------------------------

    @property
    def blocked_hosts(self) -> frozenset[str]:
        """Hosts this instance has blocked earlier in the run.

        Only populated in strict mode (``strict_403=True``): a robots.txt
        403 or a content 403 marks the host, and every later request to it
        is refused from this memory without touching the network. Empty in
        the default mode (per-request semantics, unchanged). Keys are
        normalised hostnames: lowercased with any port stripped."""
        return frozenset(self._blocked_hosts)

    def _mark_host_blocked(self, url: str) -> None:
        """Record ``url``'s host as blocked for the rest of this run.

        No-op outside strict mode: default-mode callers keep per-request
        behaviour (tests/test_locator.py compatibility).

        The key is the NORMALISED hostname (:func:`normalize_host` —
        lowercased, IDN/punycode-normalized, default port stripped;
        ``urlsplit().hostname``, Luna fix round 9): the block is about the
        HOST that refused, so any port or casing variant of it inherits
        the refusal."""
        if self.strict_403:
            host = normalize_host(urlsplit(url).hostname)
            if host:  # hostnameless / empty URLs are not blocks
                self._blocked_hosts.add(host)

    # -- etiquette primitives ------------------------------------------------

    def _throttle(self, url: str) -> None:
        host = urlsplit(url).netloc
        now = time.monotonic()
        last = self._last_request.get(host)
        if last is not None:
            wait = last + self.min_interval - now
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
        self._last_request[host] = now

    def _log(self, method: str, url: str, status: int | str, nbytes: int) -> None:
        if self._log_path is None:
            return
        ts = datetime.now().astimezone().isoformat(timespec="seconds")
        line = f"{ts} {method} {url} {status} {nbytes}\n"
        try:
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._log_path, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError as exc:  # logging must never break a fetch
            logger.warning("locator: could not write fetch log: %s", exc)

    def _ensure_robots(self, url: str) -> None:
        """Fetch and parse robots.txt for this host once; cache the result.

        Failure modes are handled asymmetrically, per RFC 9309:

        * 2xx: the file is parsed; unparsable content degrades to "no
          rules", i.e. allow all (what :class:`RobotFileParser` does with
          an empty rule set).
        * 4xx except 429 (e.g. 403/404/410): MAY be treated as empty,
          i.e. allow all.
        * 429, 5xx and network failures: FAIL CLOSED — every path on the
          host is disallowed for the lifetime of this client, so a
          transient outage never silently turns into allow-all scraping.

        Strict mode (issue #310) overrides the 403 case: a robots.txt 403
        FAILS CLOSED (allow-all would ignore an explicit refusal) and the
        host is marked blocked for the run, so no content request is made
        against it at all.
        """
        parts = urlsplit(url)
        host = parts.netloc
        if host in self._robots:
            return
        robots_url = f"{parts.scheme}://{host}/robots.txt"
        parser: RobotFileParser | None
        try:
            resp = self._fetch(robots_url)
            # robots.txt itself may redirect (e.g. www -> apex); follow
            # those hops manually — the redirect target IS the robots
            # file, so no rules re-check applies to it.
            hops = 0
            while (
                300 <= resp.status_code < 400
                and resp.headers.get("location") is not None
                and hops < self.MAX_REDIRECTS
            ):
                resp = self._fetch(urljoin(robots_url, resp.headers["location"]))
                hops += 1
            parser = RobotFileParser()
            parser.parse(resp.text.splitlines())
        except LocatorError as exc:
            status = getattr(exc, "status_code", None)
            strict_robots_refused = self.strict_403 and status == 403
            if (
                status is not None
                and status < 500
                and status != 429
                and not strict_robots_refused
            ):
                logger.info(
                    "locator: robots.txt for %s returned HTTP %s; allowing all",
                    host,
                    status,
                )
                parser = None
            else:
                logger.info(
                    "locator: robots.txt for %s unavailable (%s); "
                    "failing closed (disallow all)",
                    host,
                    exc,
                )
                parser = RobotFileParser()
                parser.parse(["User-agent: *", "Disallow: /"])
                # Strict mode: also remember the host so later requests
                # short-circuit. (In default mode the fail-closed parser
                # above already blocks the host; no run-level memory.)
                self._mark_host_blocked(url)
        self._robots[host] = parser

    def _allowed(self, url: str) -> bool:
        parser = self._robots.get(urlsplit(url).netloc)
        if parser is None:
            return True
        return parser.can_fetch(self.USER_AGENT, url)

    # -- request ------------------------------------------------------------

    def _fetch(self, url: str, method: str = "GET") -> httpx.Response:
        """Fetch one URL with pacing, one retry and logging. No robots check.

        SSRF guard (Luna FIX, PR #473): when an ``url_validator`` is set,
        ``url`` is checked BEFORE the first request (and before any retry
        or throttle slot is spent); a rejected URL raises LocatorBlocked
        and the network is never touched. ``_fetch`` is the single
        chokepoint for every request this client makes — content fetches,
        robots.txt fetches and every redirect hop alike."""
        if self._url_validator is not None and not self._url_validator(url):
            raise LocatorBlocked(f"{url}: unapproved host (url_validator)")
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            self._throttle(url)
            try:
                resp = self._client.request(method, url)
            except httpx.HTTPError as exc:
                self._log(method, url, "ERR", 0)
                if attempt < self.MAX_ATTEMPTS:
                    time.sleep(self.retry_backoff)
                    continue
                raise LocatorError(f"{url}: {exc}") from exc

            self._log(method, url, resp.status_code, len(resp.content))
            if resp.status_code == 403:
                # Strict mode (issue #310): a 403 refusal — content or
                # robots.txt — blocks the host for the rest of the run.
                self._mark_host_blocked(url)
                raise LocatorBlocked(
                    f"{url}: HTTP 403, upstream refused", status_code=403
                )
            if resp.status_code < 400:
                return resp
            if resp.status_code in self.RETRY_STATUS and attempt < self.MAX_ATTEMPTS:
                time.sleep(self.retry_backoff)
                continue
            raise LocatorHttpStatus(f"{url}: HTTP {resp.status_code}", resp.status_code)

        raise LocatorError(f"{url}: exhausted {self.MAX_ATTEMPTS} attempts")

    def get(self, url: str) -> httpx.Response:
        """GET a URL after honouring robots.txt for its host.

        Redirects are followed manually, hop by hop: every redirect target
        gets its own ``robots.txt`` check (fetching and caching that host's
        robots.txt if the hop crosses hosts) and its own throttle slot
        before it is fetched, so a redirect to a disallowed path or another
        host cannot bypass the etiquette rules (S2 finding #2).

        SSRF guard (Luna FIX, PR #473): when an ``url_validator`` is set,
        every hop — the initial URL included — is validated BEFORE its
        robots.txt fetch, so a redirect to an internal target (localhost,
        private range, link-local/cloud metadata) is refused and the
        internal host is never requested at all.

        In strict mode (issue #310), a host blocked earlier in this run
        (robots 403 or content 403) is refused immediately, before any
        robots fetch or request — the run-level memory stops further host
        requests.
        """
        current = url
        for _ in range(self.MAX_REDIRECTS + 1):
            # Same normalisation as _mark_host_blocked (:func:`normalize_host`):
            # a refusal of host:443 or HOST blocks every port and casing
            # variant of that host (Luna fix round 9).
            if normalize_host(urlsplit(current).hostname) in self._blocked_hosts:
                raise LocatorBlocked(
                    f"{current}: host blocked earlier in this run (strict mode)"
                )
            # SSRF guard (Luna FIX, PR #473): check BEFORE the robots.txt
            # fetch of this host, so a redirect hop to an internal target
            # is refused cleanly (and the internal host's robots.txt is
            # never fetched either). _fetch holds the same check as a
            # backstop for every request path.
            if self._url_validator is not None and not self._url_validator(current):
                raise LocatorBlocked(f"{current}: unapproved host (url_validator)")
            self._ensure_robots(current)
            if not self._allowed(current):
                raise LocatorBlocked(f"{current}: disallowed by robots.txt")
            resp = self._fetch(current)
            if resp.status_code < 300 or resp.status_code >= 400:
                return resp
            location = resp.headers.get("location")
            if location is None:
                # 3xx without a Location header: nothing to follow.
                return resp
            current = urljoin(current, location)
        raise LocatorError(f"{url}: more than {self.MAX_REDIRECTS} redirects")

    def get_json(self, url: str) -> object:
        resp = self.get(url)
        try:
            return resp.json()
        except ValueError as exc:
            raise LocatorError(f"{url}: response is not valid JSON") from exc

    def get_text(self, url: str) -> str:
        return self.get(url).text


# -- registry ---------------------------------------------------------------

_FETCHERS: dict[str, Callable[[LocatorHttp], list[LocatorHit]]] = {}


def register_locator(
    chain_code: str,
) -> Callable[
    [Callable[[LocatorHttp], list[LocatorHit]]],
    Callable[[LocatorHttp], list[LocatorHit]],
]:
    """Register a chain's locator fetcher under its chain code."""

    def deco(
        fn: Callable[[LocatorHttp], list[LocatorHit]],
    ) -> Callable[[LocatorHttp], list[LocatorHit]]:
        _FETCHERS[chain_code] = fn
        return fn

    return deco


def supported_chains() -> list[str]:
    """Chain codes that have a locator fetcher registered."""
    return sorted(_FETCHERS)


def fetch_chain_locator(
    chain_code: str, http: LocatorHttp | None = None
) -> list[LocatorHit]:
    """Return every store the named chain's official locator publishes.

    When ``http`` is None, a :class:`LocatorHttp` is created for this call
    and closed again before returning — its connection pool would otherwise
    leak sockets/file descriptors on repeated calls (S2 finding #1). When
    ``http`` is passed, the caller owns it and is responsible for closing
    it (or use it as a context manager: ``with LocatorHttp() as http:``).

    Raises:
        LocatorUnsupported: no fetcher is registered for ``chain_code``; the
            caller should fall through to the geocoder.
        LocatorBlocked: robots.txt disallows (including fail-closed hosts),
            or the upstream returns 403.
        LocatorError: the fetch or parse failed.
    """
    fn = _FETCHERS.get(chain_code)
    if fn is None:
        raise LocatorUnsupported(
            f"no store locator registered for chain {chain_code!r}; "
            f"supported: {supported_chains()}"
        )
    if http is not None:
        return fn(http)
    owned = LocatorHttp()
    try:
        return fn(owned)
    finally:
        owned.close()


# -- Konzum -----------------------------------------------------------------

#: The JSON endpoint the Konzum "trgovine" map itself loads (observed via the
#: browser network panel on https://www.konzum.hr/trgovine, 2026-12-08). It
#: lives on the trgovine.konzum.hr host, whose robots.txt allows everything.
KONZUM_LOCATOR_API = "https://trgovine.konzum.hr/api/locations/"


def parse_konzum(payload: object) -> list[LocatorHit]:
    """Parse the Konzum locator JSON into LocatorHits.

    Each location carries ``id`` (the chain store number, which is the join
    key against ``stores.code``), ``coordinates.lat``/``lng``, ``address``
    ("street, zipcode city") and ``name``. Points outside the Croatia bbox
    are dropped and counted.
    """
    if not isinstance(payload, dict):
        raise LocatorError("Konzum locator: expected a JSON object")
    locations = payload.get("locations")
    if not isinstance(locations, list):
        raise LocatorError("Konzum locator: 'locations' missing or not a list")

    hits: list[LocatorHit] = []
    dropped = 0
    for loc in locations:
        if not isinstance(loc, dict):
            dropped += 1
            continue
        coords = loc.get("coordinates")
        if not isinstance(coords, dict):
            dropped += 1
            continue
        lat, lon = coords.get("lat"), coords.get("lng")
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            dropped += 1
            continue
        lat, lon = float(lat), float(lon)
        if not _in_croatia_bbox(lat, lon):
            dropped += 1
            continue
        raw_id = loc.get("id")
        store_code = str(raw_id).zfill(4) if raw_id is not None else None
        address = loc.get("address")
        hits.append(
            LocatorHit(
                chain_code="konzum",
                lat=lat,
                lon=lon,
                store_code=store_code,
                address=address if isinstance(address, str) else None,
                name=loc.get("name") if isinstance(loc.get("name"), str) else None,
            )
        )
    if dropped:
        logger.info("Konzum locator: dropped %s malformed/out-of-bbox points", dropped)
    return hits


@register_locator("konzum")
def fetch_konzum(http: LocatorHttp) -> list[LocatorHit]:
    return parse_konzum(http.get_json(KONZUM_LOCATOR_API))


# -- NTL --------------------------------------------------------------------

#: NTL publishes its locator as a JSON array embedded in the page source of
#: its "prodajna mjesta" map (variable ``locations``), not a separate API.
#: Observed 2026-12-08. The page's robots.txt allows this path.
NTL_LOCATOR_PAGE = "https://ntl.hr/prodajna-mjesta/"
NTL_LOCATIONS_ANCHOR = re.compile(r"var\s+locations\s*=\s*\[")


def parse_ntl(html: str) -> list[LocatorHit]:
    """Parse the ``var locations = [...]`` array embedded in the NTL page.

    The array is decoded with :meth:`json.JSONDecoder.raw_decode` so nested
    arrays (working hours) cannot truncate it. Each entry carries
    ``position.lat``/``lng``, ``address`` and ``title``; NTL publishes no
    store number, so ``store_code`` is None and the address is the identifier.
    Points outside the Croatia bbox are dropped and counted.
    """
    match = NTL_LOCATIONS_ANCHOR.search(html)
    if match is None:
        raise LocatorError("NTL locator: no 'var locations = [' array in the page")
    try:
        data, _ = json.JSONDecoder().raw_decode(html, match.end() - 1)
    except ValueError as exc:
        raise LocatorError(
            f"NTL locator: embedded array is not valid JSON: {exc}"
        ) from exc
    if not isinstance(data, list):
        raise LocatorError("NTL locator: embedded value is not a list")

    hits: list[LocatorHit] = []
    dropped = 0
    for loc in data:
        if not isinstance(loc, dict):
            dropped += 1
            continue
        position = loc.get("position")
        if not isinstance(position, dict):
            dropped += 1
            continue
        lat, lon = position.get("lat"), position.get("lng")
        if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            dropped += 1
            continue
        lat, lon = float(lat), float(lon)
        if not _in_croatia_bbox(lat, lon):
            dropped += 1
            continue
        address = loc.get("address")
        title = loc.get("title")
        hits.append(
            LocatorHit(
                chain_code="ntl",
                lat=lat,
                lon=lon,
                store_code=None,
                address=address if isinstance(address, str) else None,
                name=title if isinstance(title, str) else None,
            )
        )
    if dropped:
        logger.info("NTL locator: dropped %s malformed/out-of-bbox points", dropped)
    return hits


@register_locator("ntl")
def fetch_ntl(http: LocatorHttp) -> list[LocatorHit]:
    return parse_ntl(http.get_text(NTL_LOCATOR_PAGE))
