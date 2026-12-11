"""Query-time lemma lookup for search (#314, RC2 recall).

Issue #314 requires inflected query forms ("jogurta", "piva", "kruha") to
find the base product, WITHOUT running a lemmatiser in the request path.
The offline CLASSLA batch (scripts/backfill_name_lemmas.py) stores two
artifacts, both built from the SAME run:

* ``public.product_name_lemmas`` — lemma list per chain_products listing
  (what the search SQL matches against, GIN-indexed);
* ``public.query_lemma_lookup`` — surface token -> lemma map (what query
  tokens resolve through at query time).

This module owns the query side only: it loads the lookup map ONCE per
process (cached), resolves query tokens to lemmas through it, and exposes
the per-word lemma lists the search SQL consumes. CLASSLA is never
imported here — the request path stays pure dictionary lookup.

Degradation contract (additive, never fails a request):

* lookup table missing/empty/unreadable -> ``lemma_arrays()`` returns
  ``None`` and the router skips the lemma branch entirely (pre-#314
  behaviour);
* a query word with no lookup entry resolves to itself (the pre-#314
  forms already cover it via _INFLECTIONS / substring match);
* the repo's reviewed ``_INFLECTIONS`` form groups are merged into the
  cached map at load time, so common inflections resolve even on a
  database whose lookup table was never populated.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from service.search_relevance import _FORMS

_log = logging.getLogger(__name__)

# surface -> lemma. None = never loaded; {} = loaded but empty/unavailable.
_lookup: dict[str, str] | None = None
# Whether public.product_name_lemmas exists and the listing-side lemma match
# (GIN @>) can run. False when the migration has not been applied.
_listings_ready = False
_lock = asyncio.Lock()


def reset() -> None:
    """Drop the cached lookup (tests; the next call reloads from the DB)."""
    global _lookup, _listings_ready
    _lookup = None
    _listings_ready = False


def listings_ready() -> bool:
    """True when the listing-side lemma table is available (cached)."""
    return _listings_ready


def _static_pairs() -> dict[str, str]:
    """Reviewed inflection groups: every known form resolves to its base.

    Each group in ``_FORMS`` lists its base (lemma) form first, so the
    first word is the canonical form the other inflections resolve to.
    These pairs ship with the repo, so query-time resolution works even
    when the DB lookup table is absent (the nightly batch has not run).
    """
    pairs: dict[str, str] = {}
    for group in _FORMS:
        words = group.split()
        if not words:
            continue
        base = words[0]
        for form in words:
            pairs.setdefault(form, base)
    return pairs


async def ensure_loaded(db: Any) -> dict[str, str]:
    """Load the surface->lemma map once per process; never raises.

    ``db`` is the ReadOnlyDatabase handle. Any failure (missing table,
    privilege, timeout) degrades to the static inflection pairs alone —
    the query-side expansion then only covers reviewed inflections, the
    honest pre-#314 behaviour plus the repo's own form table. The listing
    table (product_name_lemmas) availability is probed separately so the
    GIN branch activates only when the nightly batch has populated it.
    """
    global _lookup, _listings_ready
    if _lookup is not None:
        return _lookup
    async with _lock:
        if _lookup is not None:
            return _lookup
        pairs = _static_pairs()
        try:
            rows = await db.fetch(
                "SELECT surface, lemma FROM public.query_lemma_lookup"
            )
            for r in rows:
                # DB rows win over static pairs: they originate from the
                # actual product-name corpus of the nightly run.
                pairs[r["surface"]] = r["lemma"]
        except Exception as exc:  # noqa: BLE001 — degradation, not failure
            _log.warning("lemma lookup unavailable, using static pairs: %s", exc)
        try:
            present = await db.fetchval(
                "SELECT to_regclass('public.product_name_lemmas') IS NOT NULL"
            )
            _listings_ready = bool(present)
        except Exception as exc:  # noqa: BLE001 — degradation, not failure
            _log.warning("listing lemma table probe failed: %s", exc)
            _listings_ready = False
        _lookup = pairs
        return _lookup
