"""
Chain-internal test-article detection, shared by the crawler and the service
(issue cjena-hr#845, S2 data).

Bipa publishes internal point-of-sale test articles into its price lists. They
are not products for sale: they occupy search top slots and resolve as real
product pages. Measured in the live catalog (2026-12-08/09): ``q=TEST``
returns 99/100 TEST-named rows, and the offender families are

* ``VVA TEST 1/1``, ``VVA TEST 10/1``, ``VVA TEST DETERDŽENT`` (bipa:447185),
* ``VJVA TEST ART``,
* ``TEST ARTIKL 1`` .. ``TEST ARTIKL 4``,
* ``TEST 59 PROMO_`` (and ``TEST <digit>`` generally),
* ``SKUP TEST 3 PROMO_``.

All 254 matching products measure ``available = nedostupno`` (116,586 price
rows across the three stored dates, zero available), so they are unambiguous
POS artifacts.

The pattern is deliberately ANCHORED on these prefixes, not a substring match:
Bipa also sells real products whose names contain ``TEST`` ("TEST BOSON RAPID
SARS COV-2 SAMOTEST.1/1" and "TEST FLUORECARE ..." antigen tests, "TEST TRAKE
ONE TOUCH", "... uzorak" = pattern/print on clothing). Measured across every
chain in the live catalog, this exact anchored regex matches ONLY bipa rows —
the other chains' TEST-named rows (antigen/ovulation/aquarium tests, dm,
mueller, petcentar, zoocity) do not start with these prefixes, so an anchored
filter has zero false positives while a substring filter would drop real
products.

This module is the single source of truth for the pattern. ``crawler.store.
bipa`` uses it in ``keep_row`` (fresh crawls); ``service.db.import`` uses it
at the product chokepoint (so archives crawled before the crawler-side filter
existed are also cleaned on re-import). The availability condition is a
caller-specific safety signal and stays with each caller: ``keep_row`` has the
raw row and additionally requires ``available = False``, the importer has only
the product row and relies on the anchored pattern alone (measured safe).
"""

from __future__ import annotations

import re

#: Anchored families of Bipa-internal POS test articles (issue #845). See the
#: module docstring for the measured evidence and the false-positive analysis.
BIPA_TEST_ARTICLE_RE = re.compile(
    r"^(?:VVA|VJVA) TEST\b|^TEST ARTIKL\b|^TEST \d|^SKUP TEST\b",
    re.IGNORECASE,
)


def is_bipa_test_article(name: str | None) -> bool:
    """Whether ``name`` is an anchored Bipa-internal test-article family.

    True only for the measured prefixes (``VVA/VJVA TEST``, ``TEST ARTIKL``,
    ``TEST <digit>``, ``SKUP TEST``) at the START of the name, case-insensitive.
    Real products whose names merely CONTAIN ``TEST`` are not matched.
    """
    if not name:
        return False
    return bool(BIPA_TEST_ARTICLE_RE.match(name.strip()))
