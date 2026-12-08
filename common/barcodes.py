"""
Canonical EAN/barcode normalization, shared by the crawler and the service.

Some chains prefix their EAN barcodes with leading zeros (``0000054490970``)
while others store the bare form (``54490970``). Since the same GTIN is the same
number regardless of zero padding, these are false duplicates that break
cross-chain product matching. This module strips the leading zeros so one product
maps to one barcode.

Only *real* EANs are touched: 8+ digit all-numeric strings. Synthetic
``<chain>:<product_id>`` codes (which contain ``:``) and short/non-numeric values
are left alone. GS1 Restricted Circulation Numbers (RCN — region/in-store codes
that are NOT globally unique GTINs) are also left as-is so they are never merged
across chains; these are detected on the canonical fixed-length form, not the
zero-stripped one (see :func:`_is_restricted`).
"""

from __future__ import annotations

import re
from logging import getLogger

# cjena-hr#719: the URL contract of the web product route. parseId accepts a
# chain-prefixed pseudo-EAN only as lowercase letters/digits joined by `_` or
# `.` (web/app/proizvod/[id]/page.tsx, regex `^[a-z0-9]+(?:[._][a-z0-9]+)*:`
# followed by a digit-or-slash product id). A CHAIN outside this charset —
# e.g. a hyphenated one — makes every one of its product URLs 404 silently,
# exactly like #217 before 8607aa7 (PR #223). The web grammar stays as it is;
# this is the crawler-side half of the contract.
WEB_CHAIN_CODE_RE = re.compile(r"^[a-z0-9]+(?:[._][a-z0-9]+)*$")

# Chains already known to violate the charset, warned about once per process
# instead of once per row (754 trgovina-krk stores would otherwise log the
# same warning thousands of times a day). Resettable for tests.
_chain_code_warned: set[str] = set()


def is_web_chain_code(chain: str) -> bool:
    """Whether ``chain`` matches the web parseId chain-code charset (#719).

    True for lowercase letters/digits joined by `_` or `.` (single segment or
    dotted), e.g. ``spar``, ``auto_hrvatska``, ``lesnina_xxxl``. False for
    anything parseId would not accept, e.g. ``trgovina-krk``.
    """
    if not chain:
        return False
    return bool(WEB_CHAIN_CODE_RE.match(chain))


def synthesize_chain_code(chain: str, product_id: str | None) -> str:
    """Build the synthetic ``<chain>:<product_id>`` barcode, validated (#719).

    The crawler synthesizes ``f"{chain}:{product_id}"`` for products whose
    published barcode is empty (BaseCrawler.fix_product_data and the
    product_row fallback in output.py; the importer's clean_barcode does the
    same for older archives). The web product route only accepts such codes
    when ``chain`` matches the parseId chain-code charset; anything else
    404s every product URL of the chain, silently. The checks here:

    * an empty ``product_id`` raises ValueError — a synthesized ``chain:``
      tail can never match the route's product-id pattern, so the row is
      garbage and better dropped (with the error logged by the row-level
      callers) than written under an unresolvable code;
    * a ``chain`` outside the charset is warned about once per process and
      the code is kept as-is — no row is lost for chains that already live
      outside the grammar (trgovina-krk since 2025-07-05); their URLs 404
      until the chain code is migrated (option (b) of #719) or the web side
      learns the charset. The enumeration test in
      tests/test_chain_code_charset.py pins the exception list, so a NEW
      violating chain fails CI instead of slipping through.

    Raises:
        ValueError: if ``product_id`` is empty after stripping.
    """
    product_id = (product_id or "").strip()
    if not product_id:
        raise ValueError(
            f"chain {chain!r}: cannot synthesize a barcode without a "
            f"product_id (cjena-hr#719)"
        )
    code = f"{chain}:{product_id}"
    if not is_web_chain_code(chain) and chain not in _chain_code_warned:
        _chain_code_warned.add(chain)
        getLogger(__name__).warning(
            "chain code %r does not match the web parseId charset "
            "(lowercase letters/digits joined by '_' or '.'): product URLs "
            "for synthesized codes of this chain 404 (cjena-hr#719); "
            "keep the code for now, migrate it or extend the web grammar",
            chain,
        )
    return code


def _is_restricted(digits: str) -> bool:
    """Whether a zero-stripped numeric barcode is a GS1 Restricted Circulation
    Number (region/in-store code), which must not be merged across chains.

    RCN prefixes (GS1 General Specifications), checked on the canonical
    fixed-length GTIN form — NOT the stripped form, because stripping leading
    zeros can expose an internal digit and misclassify a normal GTIN:

    * RCN-8  (GTIN-8) : leading digit ``0`` or ``2`` (ranges 000-099, 200-299).
    * RCN-13 (GTIN-13): prefix ``02``, ``04`` or ``20``-``29``. A UPC-A (GTIN-12)
      is checked zero-extended to 13 digits, so a number-system-2 UPC-A surfaces
      as ``02`` (restricted) while a normal number-system-0 UPC-A surfaces as
      ``00`` (not restricted).

    So e.g. Del Monte ``024000011859`` / OGX ``022796976024`` (number-system 0)
    are NOT restricted and get merged, while a genuine in-store ``20...`` EAN-13
    or random-weight ``2...`` UPC-A is left intact.
    """
    n = len(digits)
    if n <= 8:
        return digits.zfill(8)[0] in ("0", "2")
    if n <= 13:
        prefix = digits.zfill(13)[:2]
    else:
        # GTIN-14: classify by its embedded GTIN-13 (skip the indicator digit).
        prefix = digits.zfill(14)[1:3]
    return prefix in ("02", "04") or "20" <= prefix <= "29"


def is_restricted(barcode: str | None) -> bool:
    """Whether ``barcode`` is a GS1 Restricted Circulation Number (issue #35).

    Public predicate mirroring EXACTLY the restricted-circulation branch of
    :func:`normalize_barcode`: the code is classified on its zero-stripped
    canonical form (see :func:`_is_restricted`), so a padded in-store code and
    its bare form get the same verdict, and synthetic ``chain:product_id``
    codes / short or non-numeric values are never restricted.

    ``normalize_barcode`` leaves restricted codes untouched (raw digits
    preserved); callers that resolve products globally (issue #35: the
    cross-chain product map in ``service.db.import``) use this predicate to
    keep restricted codes chain-scoped instead of merging them.

    Degenerate all-zero codes are NOT restricted here: they are not GTINs at
    all, and :func:`normalize_barcode` leaves them as-is; keeping them on the
    global map preserves the pre-#35 behaviour for that edge case.
    """
    if not barcode:
        return False
    bc = barcode.strip()
    if ":" in bc:
        return False
    if not (len(bc) >= 8 and bc.isdigit()):
        return False
    stripped = bc.lstrip("0")
    return bool(stripped) and _is_restricted(stripped)


def normalize_barcode(barcode: str | None) -> str | None:
    """Canonicalize a real EAN by stripping leading zeros.

    Returns the input unchanged if there is nothing to normalize.
    Leaves untouched: synthetic ``chain:product_id`` codes (contain ``:``),
    non-numeric or <8-digit values, and GS1 Restricted Circulation Numbers
    (see :func:`_is_restricted`).

    Idempotent: ``normalize_barcode(normalize_barcode(x)) == normalize_barcode(x)``.
    """
    if not barcode:
        return barcode

    bc = barcode.strip()

    # Synthetic chain-specific code, e.g. "konzum:12345" — never an EAN.
    if ":" in bc:
        return bc

    # Not a real EAN (too short to be a GTIN-8, or non-numeric) — leave as-is.
    if not (len(bc) >= 8 and bc.isdigit()):
        return bc

    stripped = bc.lstrip("0")

    # Degenerate all-zeros, or a restricted-circulation/in-store code that is not
    # a globally unique GTIN: don't strip.
    if not stripped or _is_restricted(stripped):
        return bc

    return stripped


def is_valid_ean(barcode: str | None) -> bool:
    """Whether ``barcode`` is a real GTIN whose GS1 check digit validates.

    Added for issue #178 (product facts): the owner ruling keys facts by the
    EXACT valid EAN — check digit included — never by product name. This is
    the check-digit gate the facts merge uses before it matches a source row
    to a product.

    Accepts the four GTIN lengths (GTIN-8, GTIN-12/UPC-A, GTIN-13/EAN-13,
    GTIN-14) and validates the GS1 mod-10 check digit on the zero-extended
    14-digit form, so every length shares one algorithm: pad the front to 14
    digits, weight the first 13 digits 3,1,3,1,... from the left, and compare
    ``(10 - sum % 10) % 10`` with the last digit. Leading-zero padding is
    therefore validation-safe (a padded UPC-A and its bare form get the same
    verdict), unlike the check digit of the STRIPPED form, which is not a
    standard GTIN length — callers validate the code as published and only
    then normalize it with :func:`normalize_barcode` for storage/matching.

    Synthetic ``chain:product_id`` codes, non-numeric values, values outside
    8-14 digits, and degenerate all-zero codes are never valid.

    Note: a valid check digit does NOT imply the code is globally unique —
    GS1 Restricted Circulation Numbers (in-store codes) carry a valid check
    digit but are chain-scoped. Callers that merge facts ACROSS chains should
    also exclude :func:`is_restricted` codes (issue #178 does; issue #35
    established the same policy for the product map).
    """
    if not barcode:
        return False
    bc = barcode.strip()
    if ":" in bc or not (8 <= len(bc) <= 14) or not bc.isdigit():
        return False
    if not bc.lstrip("0"):
        return False  # degenerate all-zero sample slot, not a GTIN
    digits = bc.zfill(14)
    total = sum(
        int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(digits[:13])
    )
    return (10 - total % 10) % 10 == int(digits[13])


# ---------------------------------------------------------------------------
# cjena-hr#845 (S2, data): chain-internal test/sample article slots.
# ---------------------------------------------------------------------------

#: EANs that are known chain sample slots, not real barcodes (issue #845).
#: ``8999999999971`` is a formally valid GTIN-13, but every row carrying it
#: measured in the live catalog is a cellophane SAMPLE ("PAPIR CELOFAN-UZORAK",
#: ntl 087324; studenac 129660 "PAPIR", 0,05-0,10 EUR). The EAN — not the name —
#: identifies it: the studenac row is named just "PAPIR", so a name filter would
#: miss it. A one-code blocklist is deliberately narrow; sibling sample slots
#: need chain evidence before they join this set (the issue's own audit warns
#: that a wider list would leave gaps while covering nothing new).
KNOWN_SAMPLE_EANS: frozenset[str] = frozenset({"8999999999971"})

# Zero-stripped comparison set, computed once (is_known_sample_ean is called
# per imported row).
_KNOWN_SAMPLE_EANS_STRIPPED = frozenset(
    c.lstrip("0") for c in KNOWN_SAMPLE_EANS if c.lstrip("0")
)


def is_all_zero_barcode(barcode: str | None) -> bool:
    """Whether ``barcode`` is a degenerate all-zero code (issue #845).

    An all-zero string (any length, e.g. ``00000000``, ``000000000000``,
    ``0000000000000``) is a chain sample slot, not a real barcode: no GS1
    company prefix is ever assigned all-zeros. Measured in the live catalog
    (2026-12-08): trgocentar 3201830 "BOCA ŽABA 0,20" and djelo_vodice 016258
    "KNJIGA RAZNA" both carry ``0000000000000``.

    Scope note — this predicate is per-adapter, NOT global. lesnina_xxxl
    publishes ``0000000000000`` for REAL products (its own fixture pins this as
    intended: "all-zeros kept as published; degenerate code, not restricted"),
    so the lesnina adapter must not adopt this predicate. Only chains whose
    own evidence marks all-zero rows as sample slots use it (trgocentar,
    djelo_vodice, per issue #845).

    Synthetic ``chain:product_id`` codes and non-numeric values are never
    all-zero. Returns False for empty/None (an absent barcode is not a slot).
    """
    if not barcode:
        return False
    bc = barcode.strip()
    if ":" in bc:
        return False
    return bool(bc) and bc.isdigit() and not bc.lstrip("0")


def is_known_sample_ean(barcode: str | None) -> bool:
    """Whether ``barcode`` is a known chain sample-slot EAN (issue #845).

    True only for the exact codes in :data:`KNOWN_SAMPLE_EANS` (compared on
    the stripped value, so zero-padded variants of a listed code match).
    Conservative by design: a name-based test-article filter is unsafe
    (real products are legitimately named "TEST TRAKE ONE TOUCH", "TEST ZA
    DOKAZIVANJE TRUDNOĆE", "... uzorak" = pattern/print on clothing), so the
    EAN-level filter stays on codes with direct chain evidence.
    """
    if not barcode:
        return False
    bc = barcode.strip()
    if ":" in bc:
        return False
    stripped = bc.lstrip("0")
    return bool(stripped) and stripped in _KNOWN_SAMPLE_EANS_STRIPPED


def global_ean_key(ean: str | None) -> str | None:
    """Return a shared key only for a numeric, globally scoped barcode."""
    ean = (ean or "").strip()
    if len(ean) < 8 or not ean.isascii() or not ean.isdigit():
        return None
    if is_restricted(ean) or is_all_zero_barcode(ean):
        return None
    return normalize_barcode(ean)
