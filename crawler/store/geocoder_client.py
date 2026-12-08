"""Client for the self-hosted Nominatim geocoder (issue #177, lane 2).

Issue bureksirovic-web/cjena-crawler#177: 3,010 of 5,975 stores have no
lat/lon. This module is the "geocoder" source in the geo-177 contract:
``geocode(address) -> GeoResult | None``. It talks to the loopback-only
Nominatim instance hosted from the Geofabrik Croatia extract (see
docs/geocoder-177.md and ops/geocoder/ for how to start it).

Design rules (geo-177 contract):
- The service is self-hosted on 127.0.0.1:8220; the base URL is overridable
  via the ``GEOCODER_BASE_URL`` env var (tests point it at a mock).
- Service-down is normal: every failure mode (connection refused, timeout,
  HTTP error, malformed body, empty result) returns ``None`` — never raises —
  so the lane-3 backfill can fall through to the town centroid.
- Results outside the Croatia bbox (lat 42.4-46.6, lon 13.4-19.5, the
  contract's validation box) are rejected: a Croatian store address must not
  land in a neighbouring country. If no candidate is inside the bbox the
  call returns ``None`` (town fallback applies), rather than a wrong country.
- Quality hint maps Nominatim's ``addresstype``/``place_rank`` onto the
  contract's ``geo_quality`` vocabulary: house-number level -> ``exact``,
  street/building level -> ``street``, place/city level -> ``town``.
"""

from __future__ import annotations

import os
import unicodedata
from dataclasses import dataclass
from logging import getLogger
from typing import Any

import httpx

logger = getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:8220"

# Croatia bbox from the geo-177 shared contract (validated against the
# existing stores.coord range 42.518-46.525 / 13.522-19.378).
CROATIA_LAT_MIN, CROATIA_LON_MIN = 42.4, 13.4
CROATIA_LAT_MAX, CROATIA_LON_MAX = 46.6, 19.5

# Generic user agent (network etiquette rule: generic UA, timeout, retry once).
USER_AGENT = "cjena-crawler/geocoder-177 (self-hosted nominatim client)"

# Contract vocabulary for the quality hint.
QUALITY_EXACT = "exact"
QUALITY_STREET = "street"
QUALITY_TOWN = "town"


@dataclass(frozen=True)
class GeoResult:
    """One geocoding answer: coordinates plus a quality hint.

    ``quality`` uses the contract's ``geo_quality`` vocabulary
    (``exact`` | ``street`` | ``town``). Lane 3 maps it onto
    ``stores.geo_quality`` together with ``geo_source='geocoder'``.
    """

    lat: float
    lon: float
    quality: str
    display_name: str


def _quality(item: dict[str, Any]) -> str:
    """Map a Nominatim search result onto the contract quality vocabulary.

    ``addresstype`` is the authoritative signal when present (house vs
    street vs place); ``place_rank`` (0-30, higher = more specific) is the
    fallback for results that carry no addresstype. Thresholds chosen so
    that only house-number-level matches claim ``exact``.
    """
    addresstype = str(item.get("addresstype") or "").lower()
    if addresstype == "house":
        return QUALITY_EXACT
    rank = item.get("place_rank")
    # Nominatim emits "road" (not "street") as the addresstype for street
    # results; "building" covers building-level hits. Both mean street-level,
    # not house-number-level.
    if addresstype in ("road", "street", "building") or (
        isinstance(rank, (int, float)) and rank >= 15
    ):
        return QUALITY_STREET
    return QUALITY_TOWN


def _in_croatia(lat: float, lon: float) -> bool:
    return (
        CROATIA_LAT_MIN <= lat <= CROATIA_LAT_MAX
        and CROATIA_LON_MIN <= lon <= CROATIA_LON_MAX
    )


def _fold(text: str) -> str:
    """Case- and diacritic-folded text for substring checks.

    Croatian diacritics (ć/č/đ/š/ž) must not block a match: the DB stores
    both folded ("Pozega") and unfolded ("Požega") spellings.
    """
    decomposed = unicodedata.normalize("NFD", text.lower())
    stripped = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    return stripped.replace("đ", "d")


def _city_matches(display_name: str, city_folded: str) -> bool:
    """Token-level city check against a Nominatim display_name.

    Substring matching over the WHOLE display name is wrong: Croatian
    county names contain the county-seat name ("Zagrebačka županija"
    contains "zagreb", "Splitsko-dalmatinska županija" contains "split",
    "Zadarska županija" contains "zadar"), so a hit in Samobor or Velika
    Gorica would pass a city="Zagreb" check as a false positive.

    Instead the display name is split on "," and only comma-delimited
    tokens are matched (county tokens, which end in "županija", are
    excluded): a candidate counts only if an actual city/town token
    contains the folded city hint.
    """
    for token in display_name.split(","):
        token_folded = _fold(token.strip())
        if not token_folded or token_folded.endswith("zupanija"):
            continue
        if city_folded == token_folded or city_folded in token_folded:
            return True
    return False


class GeocoderClient:
    """Thin synchronous client for the hosted Nominatim /search endpoint.

    Not a crawler adapter: no throttling needed against our own loopback
    service, but every call is timeout-bounded and retried once on
    transport failures or 5xx (network-etiquette rule), and every failure
    degrades to ``None``.
    """

    def __init__(
        self,
        base_url: str | None = None,
        timeout: float = 5.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = (
            base_url or os.environ.get("GEOCODER_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self._client = httpx.Client(
            timeout=timeout,
            headers={"User-Agent": USER_AGENT},
            transport=transport,
        )

    def geocode(self, address: str, city: str | None = None) -> GeoResult | None:
        """Geocode one store address; ``None`` when nothing usable is found.

        Requests a small candidate list (limit=5) and returns the first
        candidate inside the Croatia bbox. ``None`` means "the geocoder
        cannot place this address" — callers must fall back (town centroid),
        not retry forever.

        ``city`` is an optional hint (the store's ``city`` column). When
        given, a candidate only counts if one of its comma-delimited
        display-name tokens (folded, county tokens excluded — see
        ``_city_matches``) contains that city: a street match in the wrong
        town (measured: "Bartola Kašića 70, Osijek" otherwise lands in
        Đakovo, ~40 km away) is worse than no answer, because the town
        fallback is then at least in the right place.
        """
        query = (address or "").strip()
        if not query:
            return None
        items = self._search(query)
        if items is None:
            return None
        city_folded = _fold(city) if city else ""
        for item in items:
            result = self._to_result(item)
            if result is None:
                continue
            if city_folded and not _city_matches(result.display_name, city_folded):
                logger.info(
                    "geocoder: rejecting %r (city %r not in display name)",
                    result.display_name,
                    city,
                )
                continue
            return result
        logger.warning("geocoder: no candidate in Croatia bbox for %r", query)
        return None

    def _search(self, query: str) -> list[dict[str, Any]] | None:
        """Call /search once (retrying once on transient failure).

        Retry policy: transport failures and 5xx are transient and retried
        once. 4xx is permanent ("bad request / no such query" — a permanent
        no-result, not a transient failure) and returns ``None`` immediately
        without a second attempt.
        """
        params = {"q": query, "format": "jsonv2", "limit": 5}
        for attempt in (1, 2):
            try:
                response = self._client.get(f"{self.base_url}/search", params=params)
                if 400 <= response.status_code < 500:
                    # Permanent client error: do not retry.
                    logger.info(
                        "geocoder: %d for %r (permanent, no retry)",
                        response.status_code,
                        query,
                    )
                    return None
                if response.status_code >= 500:
                    raise httpx.HTTPStatusError(
                        f"server error {response.status_code}",
                        request=response.request,
                        response=response,
                    )
                response.raise_for_status()
                data = response.json()
                if not isinstance(data, list):
                    logger.warning("geocoder: unexpected body for %r", query)
                    return None
                return data
            except (httpx.HTTPError, ValueError) as err:
                # httpx.HTTPError covers ConnectError/TimeoutException/
                # HTTPStatusError; ValueError covers malformed JSON.
                if attempt == 1:
                    logger.info(
                        "geocoder: attempt 1 failed (%s); retrying %r",
                        err.__class__.__name__,
                        query,
                    )
                    continue
                logger.warning(
                    "geocoder: service unavailable for %r (%s)",
                    query,
                    err.__class__.__name__,
                )
                return None
        return None  # pragma: no cover — loop always returns or raises

    def _to_result(self, item: dict[str, Any]) -> GeoResult | None:
        try:
            lat = float(item["lat"])
            lon = float(item["lon"])
        except (KeyError, TypeError, ValueError):
            return None
        if not _in_croatia(lat, lon):
            return None
        return GeoResult(
            lat=lat,
            lon=lon,
            quality=_quality(item),
            display_name=str(item.get("display_name") or ""),
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> GeocoderClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


_default_client: GeocoderClient | None = None


def geocode(address: str, city: str | None = None) -> GeoResult | None:
    """Module-level entry point required by the geo-177 contract.

    Uses a lazily-created default client against ``DEFAULT_BASE_URL``
    (or ``GEOCODER_BASE_URL``). Never raises: service-down -> ``None``.
    """
    global _default_client
    if _default_client is None:
        _default_client = GeocoderClient()
    return _default_client.geocode(address, city=city)


def reset_default_client() -> None:
    """Drop the lazily-created default client (used by tests)."""
    global _default_client
    if _default_client is not None:
        _default_client.close()
    _default_client = None
