"""Pure pack-size / unit-price comparison — cjena-hr issue #106, Phase 2 P4.

"Bigger pack, better buy": the same product sold in different sizes is
compared by UNIT price (EUR per kg, per litre, per piece), and the
cheapest size is suggested with the saving against the dearest
alternative.

Inputs (pure data — no database, no network, no clock):

* ``offers`` — a sequence of :class:`ProductOffer` rows for the SAME
  product (same name; brand may vary in the crawl and is not checked),
  each carrying its total ``price`` in EUR plus its ``quantity`` and
  ``unit`` exactly as crawled. ``price`` accepts Decimal, str, int or
  float (coerced losslessly: floats via ``str()``); ``name`` may be
  None (treated as the empty string).
* ``family`` — optional: restrict the comparison to one
  :class:`QuantityFamily`. Without it, the family with the most
  comparable offers wins (ties to input order) and the other families
  keep their unit price but are marked ``compared=False`` — pass
  ``family`` explicitly when the caller already knows the dimension.

Why normalisation is unavoidable: the live ``chain_products`` table
(measured 2026-12-07, read-only on cjena) stores ``unit`` and
``quantity`` as free-form varchar. 232,237 rows exist; ``unit`` is
populated on all of them, ``quantity`` on 179,546 (89,251 of those
parse as numeric). The values are messy: casing varies (``kom``/``KOM``/
``ko``, ``KG``/``kg``, ``L``/``l``/``LT``), quantities use the Croatian
decimal comma (``"0,909"``, ``",2"``), some quantities embed the unit
(``"1.00 l"``), some units carry annotations (``"bez (1 kom.)"``,
``"g (1kg)"``, ``"ml (1 L)"``), and 52,691 rows carry no quantity at
all. Measured follow-up (2026-12-07): punctuated unit forms are
essentially absent (only ``"Br. pranja (1 pranje )"``, 12 rows, an
unknown unit anyway); ``dag``/``dl``/``mg``/``pak`` occur 0 times;
bare ``bez`` occurs 0 times while ``bez (1 kom.)`` occurs 7,164 times.
This module normalises what it can and degrades honestly on the rest:
every offer that cannot be priced per unit is reported with its reason
instead of being silently dropped or guessed at.

Decision rule (strict, so tests can falsify it; order matters):

0. Product identity must be confirmable: every offer carries the same
   non-null ``product_id``; or the offers carry DIFFERENT product_ids
   whose display names corroborate ONE product at different sizes —
   every name carries a size token and the name stems agree (a 1 l and
   a 2 l pack are different SKUs and carry different product_ids, so
   differing ids alone must not refuse real pack-size comparisons;
   issue #187 finding 1); or (when none carries an id) the same
   non-empty ``code`` from the SAME chain (``code`` is chain-local:
   service/db/import.py:172 maps each feed's chain-local product_id to
   ChainProduct.code); brands must agree. A display name alone never
   confirms identity — generic names are shared across products and
   size-less names carry no pack-size evidence. Without confirmed
   identity the module refuses to recommend.
1. An offer is comparable only if it has a positive price, a positive
   numeric quantity, and a unit that maps to a known family (mass,
   volume, piece). Anything else is excluded with a reason.
2. Unit resolution: the unit string must be a known alias, or resolve
   through a trailing ``"(1 <unit>)"`` annotation — the crawl's quantity
   is already expressed in the BASE unit named in the parentheses
   (service/routers/v2.py:204-207, verified on live ``"g (1kg)"`` rows),
   so the annotation wins over the head token and no prefix multiplier
   is misapplied — or contain a known alias as a token (punctuation like
   ``"kom."`` or ``"g/1kg"`` is split off). A bare unknown unit (e.g. the
   live ``PZ``, 560 rows, meaning undocumented in the crawl code) is
   excluded — never guessed.
3. If the quantity string embeds a unit token (``"1.00 l"``) that
   resolves to a DIFFERENT unit than the ``unit`` field, the offer is
   excluded (``quantity unit ... disagrees with unit ...``) — the two
   fields contradict each other and the module refuses to pick a side.
   An embedded token that disagrees only in family is caught by the
   same rule; an unknown embedded token is ignored (the ``unit`` field
   is authoritative).
4. Only offers in the SAME family are compared — a litre of milk and a
   kilogram of flour never cross-compare.
5. The cheapest unit price is the suggestion. The saving is measured
   against the dearest comparable offer in that family, per unit and in
   percent (half-up: unit prices 4 decimals, percent 2). Ties resolve
   to the first offer in input order. If ALL comparable offers have the
   same unit price there is no better buy: ``comparable=False``.
6. Fewer than two comparable offers means no comparison:
   ``comparable=False`` plus a human-readable ``reason``.
7. Product identity is confirmed by ``product_id`` — one shared id, or
   differing ids only when the names corroborate one product at
   different sizes (shared stem plus a size token per name, issue #187
   finding 1) — or by ``code`` only within one shared chain (``code``
   is chain-local: service/db/import.py:172), never by the display name
   alone: every chain spells the same product differently (measured:
   product_id=530 carries six display names), and generic names are
   shared across products. When identity is confirmed, differing names
   are tolerated; without confirmed identity the module refuses to
   recommend rather than guess.
8. Quantity consistency (issue #187 finding 2 replaced the arbitrary
   flat 10x ratio, which was too loose in one direction — it accepted
   the 4-vs-1 kom Duracell data error — and too strict in the other:
   it refused 100 g vs 5 kg (factor 50) and 1 vs 12 pieces (factor 12)).
   New rule: offers sharing ONE product_id are the same pack at
   different chains, so rows spelled differently whose normalised
   quantities (quantity x unit multiplier) differ recorded the quantity
   wrong — a data error, refused (``quantity inconsistency``). Measured:
   product_id=530 (Duracell) rows carry quantities 4, 1 and 0.096 kom;
   accepting them produced a 66.5625 EUR/piece outlier and a 97.64%
   "saving". Elsewhere (ids corroborated by the names, or the code
   fallback) the quantities are genuine pack sizes and are refused only
   when a normalised quantity falls outside the family's plausible
   retail range.

Module-first (Phase 2): no router wiring yet; endpoint wiring is a
follow-up PR after this merge (same pattern as history-module #19).
See pack-size-report.md and evidence/pack-size/ for the measured state.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal, DecimalException, InvalidOperation
from enum import Enum
from typing import Mapping, Sequence

from common.pivac_pack import is_pivac_piece_placeholder, pivac_egg_tray_count

__all__ = [
    "CanonicalPack",
    "OfferEvaluation",
    "PackComparison",
    "ProductOffer",
    "QuantityFamily",
    "canonicalise_pack",
    "compare_pack_sizes",
    "is_piece_goods",
]


class QuantityFamily(Enum):
    """The dimension a unit price is expressed in."""

    MASS = "mass"  # base unit: kilogram
    VOLUME = "volume"  # base unit: litre
    PIECE = "piece"  # base unit: one piece (kom)


# Maps a normalised (lower-case) unit token to its family and its
# multiplier to the family's base unit. Aliases cover the forms observed
# in the live crawl plus their obvious singular/plural and Croatian
# variants and the metric prefixes measured absent-but-standard (dag,
# dl, mg); anything not listed is treated as unknown, never guessed.
_UNIT_ALIASES: dict[str, tuple[QuantityFamily, Decimal]] = {
    # mass
    "kg": (QuantityFamily.MASS, Decimal(1)),
    "kilogram": (QuantityFamily.MASS, Decimal(1)),
    "kilograms": (QuantityFamily.MASS, Decimal(1)),
    "g": (QuantityFamily.MASS, Decimal("0.001")),
    "gram": (QuantityFamily.MASS, Decimal("0.001")),
    "grams": (QuantityFamily.MASS, Decimal("0.001")),
    "gr": (QuantityFamily.MASS, Decimal("0.001")),  # hrvatski skraćeni "gram"
    "dag": (QuantityFamily.MASS, Decimal("0.01")),
    "mg": (QuantityFamily.MASS, Decimal("0.000001")),
    # volume
    "l": (QuantityFamily.VOLUME, Decimal(1)),
    "lt": (QuantityFamily.VOLUME, Decimal(1)),
    "liter": (QuantityFamily.VOLUME, Decimal(1)),
    "liters": (QuantityFamily.VOLUME, Decimal(1)),
    "litre": (QuantityFamily.VOLUME, Decimal(1)),
    "litres": (QuantityFamily.VOLUME, Decimal(1)),
    "litar": (QuantityFamily.VOLUME, Decimal(1)),
    "litra": (QuantityFamily.VOLUME, Decimal(1)),
    "ml": (QuantityFamily.VOLUME, Decimal("0.001")),
    "dl": (QuantityFamily.VOLUME, Decimal("0.1")),
    "mililiter": (QuantityFamily.VOLUME, Decimal("0.001")),
    "mililitar": (QuantityFamily.VOLUME, Decimal("0.001")),
    # piece
    "kom": (QuantityFamily.PIECE, Decimal(1)),
    "ko": (QuantityFamily.PIECE, Decimal(1)),
    "kos": (QuantityFamily.PIECE, Decimal(1)),
    "komad": (QuantityFamily.PIECE, Decimal(1)),
    "komada": (QuantityFamily.PIECE, Decimal(1)),
    "komadi": (QuantityFamily.PIECE, Decimal(1)),
    "com": (QuantityFamily.PIECE, Decimal(1)),
    "pcs": (QuantityFamily.PIECE, Decimal(1)),
    "piece": (QuantityFamily.PIECE, Decimal(1)),
    "pieces": (QuantityFamily.PIECE, Decimal(1)),
    "rol": (QuantityFamily.PIECE, Decimal(1)),
    "rola": (QuantityFamily.PIECE, Decimal(1)),
    "role": (QuantityFamily.PIECE, Decimal(1)),
}

# Leading numeric token of a quantity string: digits with either a dot or
# a comma as decimal separator, optionally preceded by a sign, and with
# no leading digit required (the live data contains ",2").
_QTY_NUM = re.compile(r"^\s*([-+]?(?:[0-9]+(?:[.,][0-9]+)?|[.,][0-9]+))")

# Tokens that separate a unit string's head from annotations/suffixes:
# whitespace, brackets, dots, slashes and commas (live/observed forms
# include "bez (1 kom.)", "g (1kg)", "kom.", "g/1kg"). The same split is
# applied to display names when extracting size tokens and stems.
_UNIT_SPLIT = re.compile(r"[\s().,/]+")

# A size token inside a display name: a bare number, optionally with a
# decimal comma or dot ("0,5", "12", "420"). Pack-size evidence in a
# name is required before differing product_ids can be corroborated as
# one product at different sizes (issue #187 finding 1).
_SIZE_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)?")

# A trailing "(1 <unit>)" annotation names the BASE unit the crawl's
# quantity column is already expressed in (service/routers/v2.py:204-207,
# verified on live "g (1kg)" rows: unit_price = price / quantity). The
# annotation must win over the head token, or the gram/millilitre prefix
# multiplier is misapplied and unit prices inflate 1000x (Codex P2-1).
# The slash form "/1 <unit>" (observed spelling "g/1kg", 0 live rows) is
# the same annotation with different punctuation.
_UNIT_ANNOTATION_RE = re.compile(r"\(\s*1\s*([A-Za-z.,\s]+?)\s*\)\s*$")
_UNIT_SLASH_ANNOTATION_RE = re.compile(r"/\s*1\s*([A-Za-z.,\s]+?)\s*$")

_PERCENT_SCALE = Decimal("100")
_PERCENT_QUANT = Decimal("0.01")
_UNIT_PRICE_QUANT = Decimal("0.0001")
# Policy (issue #187 finding 2): the pre-fix flat 10x quantity ratio was
# arbitrary in both directions — it accepted the 4-vs-1 kom Duracell
# data error (product_id=530 rows carry 4, 1 and 0.096 kom; accepting
# them produced a 66.5625 EUR/piece outlier and a 97.64% "saving";
# Codex P2-2) and refused legitimate spreads (100 g vs 5 kg = factor 50,
# 1 vs 12 pieces = factor 12). It is replaced by a per-family
# plausibility range on NORMALISED quantities (in the family's base
# unit): inside the range a quantity is a plausible retail pack size,
# outside it the row was recorded in the wrong base.
_PLAUSIBLE_QUANTITY_RANGE: dict[QuantityFamily, tuple[Decimal, Decimal]] = {
    QuantityFamily.MASS: (Decimal("0.0005"), Decimal(200)),  # 0.5 g .. 200 kg
    QuantityFamily.VOLUME: (Decimal("0.0005"), Decimal(500)),  # 0.5 ml .. 500 l
    QuantityFamily.PIECE: (Decimal("0.1"), Decimal(10000)),  # fractions .. 10k
}


@dataclass(frozen=True, slots=True, kw_only=True)
class ProductOffer:
    """One crawl row: a product sold at a price, with its size fields.

    ``quantity`` and ``unit`` are kept verbatim from the crawl (varchar);
    the module normalises them internally. ``price`` is the total price
    in EUR for the stated quantity — not a unit price.

    ``product_id`` and ``code`` are the stable identity fields: in the
    live crawl ``product_id`` is populated on every row (measured
    254,871/254,871) and ``code`` is NOT NULL, so pack sizes of the same
    product can be confirmed rather than assumed from a display name.
    ``compare_pack_sizes`` refuses to recommend when identity cannot be
    confirmed (see its docstring).
    """

    name: str | None
    price: Decimal | str | int | float | None
    quantity: str | None = None
    unit: str | None = None
    brand: str | None = None
    chain: str | None = None
    product_id: int | None = None
    code: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class OfferEvaluation:
    """Per-offer outcome of the comparison.

    ``unit_price`` is EUR per base unit of the family (per kg / per l /
    per piece, 4 decimals half-up) and is ``None`` when the offer was
    excluded; ``excluded_reason`` names why. ``compared`` is True only
    for offers that entered the winning family's comparison.
    """

    offer: ProductOffer
    unit_price: Decimal | None
    family: QuantityFamily | None
    excluded_reason: str | None
    compared: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class PackComparison:
    """The result of comparing pack sizes.

    ``best``/``best_unit_price`` is the suggested cheaper size;
    ``dearest``/``dearest_unit_price`` is the most expensive comparable
    alternative; ``saving_per_unit`` and ``saving_percent`` are the
    saving of the best against the dearest. All of these are ``None``
    when ``comparable`` is False, and ``reason`` then says why.
    """

    comparable: bool
    family: QuantityFamily | None
    best: ProductOffer | None
    best_unit_price: Decimal | None
    dearest: ProductOffer | None
    dearest_unit_price: Decimal | None
    saving_per_unit: Decimal | None
    saving_percent: Decimal | None
    reason: str | None
    evaluations: tuple[OfferEvaluation, ...]


def _coerce_price(raw: Decimal | str | int | float | None) -> Decimal | None:
    """Coerce a price to Decimal without loss; None when not a price.

    Floats go through ``str()`` (lossless for the decimal literals that
    appear in crawl data); strings accept the Croatian decimal comma.
    ``bool`` is rejected (it is an ``int`` subclass; ``True`` as a price
    is garbage).
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw
    if isinstance(raw, int):
        return Decimal(raw)
    if isinstance(raw, float):
        return Decimal(str(raw))
    text = raw.strip().replace(",", ".")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _parse_quantity(raw: str) -> tuple[Decimal, str] | None:
    """Parse a crawled quantity string into (value, embedded-suffix).

    Handles the Croatian decimal comma; the suffix (e.g. ``" l"`` in
    ``"1.00 l"``) is returned alongside so the caller can check it
    against the authoritative ``unit`` field. None when the string has
    no numeric part.
    """
    match = _QTY_NUM.match(raw)
    if match is None:
        return None
    text = match.group(1).replace(",", ".")
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    suffix = raw[match.end() :].strip()
    return value, suffix


def _normalise_unit(raw: str | None) -> tuple[QuantityFamily, Decimal] | None:
    """Map a crawled unit string to (family, multiplier); None if unknown.

    Resolution order: the whole string as an alias; otherwise a trailing
    ``"(1 <unit>)"`` or ``"/1 <unit>"`` annotation — the crawl's quantity
    column is already expressed in the BASE unit named in the annotation
    (verified on live ``"g (1kg)"`` rows, service/routers/v2.py:204-207),
    so the annotation wins over the head token and no prefix multiplier
    is misapplied; otherwise the first known alias token inside it
    (punctuation like ``"kom."`` is split off). Bare unknown tokens
    (``"PZ"``, ``"bez"``) are unknown — never guessed.
    """
    if raw is None:
        return None
    token = raw.strip().lower()
    if not token:
        return None
    if token in _UNIT_ALIASES:
        return _UNIT_ALIASES[token]
    annotation = _UNIT_ANNOTATION_RE.search(token) or (
        _UNIT_SLASH_ANNOTATION_RE.search(token)
    )
    if annotation is not None:
        inner = annotation.group(1).strip().strip(".,/")
        if inner in _UNIT_ALIASES:
            return _UNIT_ALIASES[inner]
    for word in _UNIT_SPLIT.split(token):
        if word in _UNIT_ALIASES:
            return _UNIT_ALIASES[word]
    return None


def _quantise_unit_price(value: Decimal) -> Decimal:
    """4 decimals half-up; falls back to the raw value when it cannot."""
    try:
        return value.quantize(_UNIT_PRICE_QUANT, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return value


def _evaluate_offer(
    offer: ProductOffer,
) -> tuple[Decimal | None, QuantityFamily | None, str | None]:
    """Unit price, family and exclusion reason for one offer.

    Exactly one of (unit_price, family) is None when excluded_reason is
    set; otherwise excluded_reason is None.
    """
    price = _coerce_price(offer.price)
    if price is None:
        if offer.price is None or (
            isinstance(offer.price, str) and not offer.price.strip()
        ):
            return None, None, "missing price"
        return None, None, f"unparseable price {offer.price!r}"
    if price <= 0:
        return None, None, "non-positive price"
    if offer.quantity is None or not offer.quantity.strip():
        return None, None, "missing quantity"
    parsed = _parse_quantity(offer.quantity)
    if parsed is None:
        return None, None, f"unparseable quantity {offer.quantity!r}"
    quantity, suffix = parsed
    if quantity == 0:
        return None, None, "zero quantity"
    if quantity < 0:
        return None, None, f"negative quantity {offer.quantity!r}"
    normalised = _normalise_unit(offer.unit)
    if normalised is None:
        if offer.unit is None or not offer.unit.strip():
            return None, None, "missing unit"
        return None, None, f"unknown unit {offer.unit!r}"
    if suffix:
        embedded = _normalise_unit(suffix)
        if embedded is not None and embedded != normalised:
            return (
                None,
                None,
                f"quantity unit {suffix!r} disagrees with unit {offer.unit!r}",
            )
    family, multiplier = normalised
    return _quantise_unit_price(price / (quantity * multiplier)), family, None


def _name_stem(name: str) -> frozenset[str]:
    """The product-word stem of a display name.

    Tokens that are size tokens ("1", "0,5", "420") or known unit
    aliases ("l", "g", "kom") are removed: they carry the pack size, not
    the product identity. "COCA COLA 0,5 L PET" and "COCA COLA 1,5 L
    PET" share the stem {coca, cola, pet}.
    """
    return frozenset(
        token
        for token in _UNIT_SPLIT.split(name.casefold())
        if token
        and token not in _UNIT_ALIASES
        and _SIZE_TOKEN_RE.fullmatch(token) is None
    )


def _names_corroborate_same_product(offers: Sequence[ProductOffer]) -> bool:
    """Whether differing product_ids are corroborated as ONE product at
    different pack sizes (issue #187 finding 1: a 1 l and a 2 l pack
    carry DIFFERENT product_ids because product_id identifies the SKU,
    so a global-id equality gate refuses real comparisons).

    Confirmation needs pack-size evidence in the names, never the name
    alone: every offer must carry a non-empty name with at least one
    size token, and the name stems must agree across all offers. A
    shared generic name without size tokens ("Kuhinjsko pomagalo")
    confirms nothing; unrelated names ("KESA ZA SMEĆE 60 l" vs
    "MLIJEKO CJELOVITO 1 l") have differing stems.
    """
    stems: list[frozenset[str]] = []
    for offer in offers:
        name = (offer.name or "").strip()
        if not name:
            return False
        tokens = _UNIT_SPLIT.split(name.casefold())
        if not any(token and _SIZE_TOKEN_RE.fullmatch(token) for token in tokens):
            return False
        stems.append(_name_stem(name))
    return len(set(stems)) == 1 and bool(stems[0])


def _identity_problem(offers: Sequence[ProductOffer]) -> str | None:
    """Why the offers cannot be confirmed as pack sizes of ONE product.

    Identity is confirmed when every offer carries the same non-null
    ``product_id``; or when the offers carry DIFFERENT non-null
    ``product_id``s whose display names corroborate one product at
    different sizes (shared stem plus a size token per name — issue
    #187 finding 1); or — when no offer carries an id — when every
    offer carries the same non-empty ``code`` from the SAME chain
    (``code`` is chain-local: service/db/import.py:172 maps each feed's
    chain-local product_id to ChainProduct.code, so two chains can
    reuse a code for different products). A display name alone is never
    enough: generic names are shared across products (the live demo's
    "Kuhinjsko pomagalo" spans 22 rows whose quantity semantics are
    ambiguous). Differing brands also refuse.
    Returns None when identity is confirmed, else the refusal reason.
    """
    brands = {
        (offer.brand or "").strip().casefold()
        for offer in offers
        if (offer.brand or "").strip()
    }
    if len(brands) > 1:
        return "different brands: " + ", ".join(sorted(brands))
    ids = {offer.product_id for offer in offers}
    if None not in ids:
        if len(ids) == 1:
            return None
        # Issue #187 finding 1: differing product_ids do NOT alone refuse
        # — a 1 l and a 2 l pack of one product are different SKUs. The
        # names corroborate one product at different sizes only with a
        # size token per name and agreeing stems; otherwise the ids
        # genuinely differ and the group is refused.
        if _names_corroborate_same_product(offers):
            return None
        return (
            "different product ids: "
            + ", ".join(
                str(pid) for pid in sorted(pid for pid in ids if pid is not None)
            )
            + " — and the display names do not corroborate one product "
            "at different sizes (each name needs a size token and the "
            "name stems must agree)"
        )
    if ids and len(ids) > 1:
        # contains None plus other ids -> partial coverage
        return "product identity not verifiable: product_id missing on some offers"
    codes = {
        (offer.code or "").strip().casefold()
        for offer in offers
        if (offer.code or "").strip()
    }
    if len(codes) == 1 and all((offer.code or "").strip() for offer in offers):
        # ``code`` is chain-local: service/db/import.py:172 maps each feed's
        # chain-local product_id column to ChainProduct.code, so two chains
        # can reuse the same code for different products. Equal codes only
        # confirm identity WITHIN one chain; across chains (or with no chain
        # recorded) the fallback must refuse (Codex P2-3).
        chains = {(offer.chain or "").strip() for offer in offers}
        if len(chains) == 1 and "" not in chains:
            return None
        return (
            "product identity not verifiable: code is chain-local "
            "(service/db/import.py:172), so the code fallback requires all "
            "offers from the same chain — got chains: "
            + ", ".join(sorted(chain or "(none)" for chain in chains))
        )
    if len(codes) > 1:
        return "different product codes: " + ", ".join(sorted(codes))
    return (
        "product identity not verifiable: no product_id or code on any "
        "offer — a display name alone cannot confirm pack sizes"
    )


def _not_comparable(
    reason: str,
    family: QuantityFamily | None = None,
    evaluations: tuple[OfferEvaluation, ...] = (),
) -> PackComparison:
    return PackComparison(
        comparable=False,
        family=family,
        best=None,
        best_unit_price=None,
        dearest=None,
        dearest_unit_price=None,
        saving_per_unit=None,
        saving_percent=None,
        reason=reason,
        evaluations=evaluations,
    )


def compare_pack_sizes(
    offers: Sequence[ProductOffer],
    family: QuantityFamily | None = None,
) -> PackComparison:
    """Compare unit prices across pack sizes of the same product.

    See the module docstring for the decision rule. When ``family`` is
    given, only offers in that family are compared; offers from other
    families are excluded with a ``different unit family`` reason.
    """
    if not offers:
        return _not_comparable(reason="no offers supplied", family=family)
    # Identity gate first: a display name alone never confirms that the
    # rows are pack sizes of ONE product (generic names are shared, and
    # every chain spells the same product differently — measured:
    # product_id=530 carries six different display names). When identity
    # IS confirmed (product_id or code), differing names are tolerated.
    identity_problem = _identity_problem(offers)
    if identity_problem is not None:
        return _not_comparable(reason=identity_problem, family=family)

    evaluations: list[OfferEvaluation] = []
    by_family: dict[QuantityFamily, list[int]] = {}
    for index, offer in enumerate(offers):
        unit_price, offer_family, reason = _evaluate_offer(offer)
        if reason is None and unit_price is not None and offer_family is not None:
            if family is not None and offer_family is not family:
                reason = (
                    f"different unit family (wanted {family.value!r}, "
                    f"got {offer_family.value!r})"
                )
                unit_price = _quantise_unit_price(unit_price)
                evaluations.append(
                    OfferEvaluation(
                        offer=offer,
                        unit_price=unit_price,
                        family=offer_family,
                        excluded_reason=reason,
                        compared=False,
                    )
                )
                continue
            evaluations.append(
                OfferEvaluation(
                    offer=offer,
                    unit_price=unit_price,
                    family=offer_family,
                    excluded_reason=None,
                    compared=False,
                )
            )
            by_family.setdefault(offer_family, []).append(index)
        else:
            evaluations.append(
                OfferEvaluation(
                    offer=offer,
                    unit_price=None,
                    family=None,
                    excluded_reason=reason,
                    compared=False,
                )
            )

    if family is not None:
        members = by_family.get(family, [])
        if len(members) < 2:
            return _not_comparable(
                reason=(
                    f"only {len(members)} comparable offer(s) in unit family "
                    f"{family.value!r} — nothing to compare against"
                ),
                family=family,
                evaluations=tuple(evaluations),
            )
    else:
        candidate_families = [fam for fam in by_family if len(by_family[fam]) >= 2]
        if not candidate_families:
            if not offers:
                return _not_comparable(reason="no offers supplied")
            if all(
                evaluation.excluded_reason is not None for evaluation in evaluations
            ):
                return _not_comparable(
                    reason="no offer has a usable price, quantity and unit"
                )
            return _not_comparable(
                reason=(
                    "only one comparable offer per unit family — "
                    "nothing to compare against"
                ),
                evaluations=tuple(evaluations),
            )
        # The family with the most comparable offers wins; dict order is
        # input order, so ties go to the family seen first.
        chosen = max(candidate_families, key=lambda fam: len(by_family[fam]))
        members = by_family[chosen]

    # Quantity consistency (issue #187 finding 2; the pre-fix flat 10x
    # ratio — Codex P2-2 — was arbitrary in both directions). Confirmed
    # identity does NOT mean the quantities are trustworthy:
    # * Offers sharing ONE product_id are the same pack at different
    #   chains, so rows spelled differently whose NORMALISED quantities
    #   (quantity x unit multiplier, in the family's base unit) differ
    #   recorded the quantity wrong — a data error, refused (measured:
    #   product_id=530 Duracell rows carry 4, 1 and 0.096 kom; accepting
    #   them produced a 66.5625 EUR/piece outlier and a 97.64% "saving").
    # * Elsewhere (differing ids corroborated by the names, or the code
    #   fallback) the quantities are genuine pack sizes — a 1 l and a
    #   2 l pack, 100 g vs 5 kg, 1 vs 12 pieces — and are refused only
    #   when a normalised quantity falls outside the family's plausible
    #   retail range, i.e. it was recorded in the wrong base.
    quantities: list[Decimal] = []
    for index in members:
        raw_quantity = offers[index].quantity
        raw_unit = offers[index].unit
        assert raw_quantity is not None  # members passed _evaluate_offer
        assert raw_unit is not None  # members passed _evaluate_offer
        parsed = _parse_quantity(raw_quantity)
        assert parsed is not None
        normalised = _normalise_unit(raw_unit)
        assert normalised is not None
        quantities.append(parsed[0] * normalised[1])
    member_family = evaluations[members[0]].family
    assert member_family is not None  # members passed _evaluate_offer
    ids = {offer.product_id for offer in offers}
    single_product_id = None not in ids and len(ids) == 1
    names_differ = len({(offer.name or "").strip().casefold() for offer in offers}) > 1
    if single_product_id and names_differ and len(set(quantities)) > 1:
        return _not_comparable(
            reason=(
                "quantity inconsistency: the offers share ONE product_id "
                "(the same pack at different chains) yet their recorded "
                "quantities differ ("
                + ", ".join(str(quantity) for quantity in quantities)
                + ") — a data error, not a pack size"
            ),
            family=family if family is not None else member_family,
            evaluations=tuple(evaluations),
        )
    low, high = _PLAUSIBLE_QUANTITY_RANGE[member_family]
    for quantity in quantities:
        if quantity < low or quantity > high:
            return _not_comparable(
                reason=(
                    "quantity inconsistency: a normalised quantity "
                    f"({quantity}) falls outside the plausible range for "
                    f"{member_family.value} quantities "
                    f"({low}–{high}) — recorded in the wrong base, not "
                    "a different pack size"
                ),
                family=family if family is not None else member_family,
                evaluations=tuple(evaluations),
            )

    member_set = set(members)
    # Best: lowest unit price, ties to the first offer in input order.
    best_index = min(members, key=lambda index: (evaluations[index].unit_price, index))
    # Dearest: highest unit price, ties also to the first offer.
    dearest_index = max(
        members, key=lambda index: (evaluations[index].unit_price, -index)
    )
    best_price = evaluations[best_index].unit_price
    dearest_price = evaluations[dearest_index].unit_price
    assert best_price is not None and dearest_price is not None

    chosen_family = family if family is not None else evaluations[best_index].family
    evaluated = tuple(
        replace(evaluation, compared=True) if index in member_set else evaluation
        for index, evaluation in enumerate(evaluations)
    )

    if best_price == dearest_price:
        # All comparable offers cost the same per unit: no better buy.
        return PackComparison(
            comparable=False,
            family=chosen_family,
            best=None,
            best_unit_price=None,
            dearest=None,
            dearest_unit_price=None,
            saving_per_unit=None,
            saving_percent=None,
            reason=("all comparable offers have the same unit price — no better buy"),
            evaluations=evaluated,
        )

    saving_per_unit = dearest_price - best_price
    saving_percent = (saving_per_unit / dearest_price * _PERCENT_SCALE).quantize(
        _PERCENT_QUANT, rounding=ROUND_HALF_UP
    )
    return PackComparison(
        comparable=True,
        family=chosen_family,
        best=offers[best_index],
        best_unit_price=best_price,
        dearest=offers[dearest_index],
        dearest_unit_price=dearest_price,
        saving_per_unit=saving_per_unit,
        saving_percent=saving_percent,
        reason=None,
        evaluations=evaluated,
    )


# ---------------------------------------------------------------------------
# Canonical pack normalisation (cjena-hr issue #482)
# ---------------------------------------------------------------------------
#
# The issue (owner phone screenshot, Đakovo, search "čokolino"): a 330 g
# pack published as "330 kg" with a "€/kom" label. Root cause: the row's
# sales unit ("kom") and the crawled quantity string are parsed without
# ever looking at the product NAME, which carries the pack size in every
# chain's own spelling ("330 G", "330G", "0,33 kg", ...).
#
# The fix is name-first: the name's own "<number> <unit>" size token is
# the canonical pack; the chain quantity is parsed second and only used
# to corroborate (or, when the name carries no size token, to fall back
# on an explicit name annotation of the quantity column). On disagreement
# the name wins and the disagreement is logged. When no source gives a
# plausible size the pack is untrusted: callers publish no unit-price
# label — never a wrong one.
#
# cjena-crawler #217 refined the disagreement rule: Metro chain rows
# carry the case size in the RETAILER QUANTITY STRING ("10 L", "15 L")
# while the product NAME describes ONE unit ("1L TENA SUNCOKRETOVO
# ULJE") — measured live 2026-12-09 on :8123, EAN 3850171710119
# published €15.75/L and EAN 3858882210034 €25.04/L (9.94x / 15.80x
# the Zagreb cohort median) because the name token won. When the
# retailer quantity string parses to a positive size whose OWN embedded
# unit is in the same family as the display ``unit`` field, that
# quantity is the authoritative source for the size sold and wins over
# a contradicting name token; the disagreement is logged either way.
# Failing closed stays the behaviour when no quantity evidence exists.
#
# cjena-hr #986 keeps piece counts with the name: a notebook "52 L"
# token counts sheets (sheet-count fallback), "N kom" multipacks and
# the "N/1" convention name the pack explicitly, and the retailer's
# litre quantity on such rows is a sheet / pack total, not a volume —
# the #482 piece-first precedence wins over the #217 override there.

logger = logging.getLogger("pack_size")

# A size token inside a display name: a number (Croatian decimal comma
# accepted) immediately followed — optionally after whitespace — by a
# unit alias ("330 G", "330G", "0,33 kg", "10 kom"). The alias check
# happens after the match, so runs of letters that are not aliases
# ("2.8%2", "1/5 VINDIJA") never produce a candidate.
_NAME_SIZE_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*([A-Za-z]+)")

# A case-format size token in a display name: "<cases> <separator> <size>
# <unit>" — "600*4 g" (a case of 600 sachets of 4 g), "12 x 0,5 L",
# "6×330 ml". The pack is cases × size, NOT the per-unit size: reading
# "600*4 g" with the plain size token below matches only "4 g" (4 g), so
# a €6.00 case published €1,500/kg instead of €2.50/kg over 2.4 kg
# (cjena-hr #1113, live family trial 2026-12-10). Separators: "*", "x",
# "X" and "×". The case count is capped at 5 digits; a run of letters
# that is not a unit alias still never produces a candidate.
_NAME_CASE_RE = re.compile(
    r"(?<![\d.,])(\d{1,5})\s*[*xX×]\s*(\d+(?:[.,]\d+)?)\s*([A-Za-z]+)"
)

# The crawl's "N/1" pack convention in names: the number before "/1"
# is the piece count unless the listing has stronger evidence. The
# router's #222 name-pack recovery has the same bounds (2..99) —
# "SVJETLO 230/1" is a model number, not a pack. Only tried when the
# name carries no "<number> <unit>" token. "1/5" never matches.
_NAME_SLASH_PACK_RE = re.compile(r"(?<![\d.,/])(\d{1,4})\s*/\s*1(?![\d/])")
_NAME_SINGLE_PACK_RE = re.compile(r"(?<![\w.,/])1\s*/\s*1(?![\d/])")
_NAME_OUTER_PACK_RE = re.compile(r"\b([1-9]\d{0,3})\s*pack\b", re.IGNORECASE)
_NAME_COUNT_PER_PACK_RE = re.compile(r"\ba\s+(\d{1,3})(?![\d.,/])", re.IGNORECASE)
_NAME_SLASH_PACK_MIN = Decimal(2)
_NAME_SLASH_PACK_MAX = Decimal(99)

_NOTEBOOK_RE = re.compile(
    r"\bbilj(?:\.(?![a-z])|e[žz]n(?:\.|ic[aeu]\b))", re.IGNORECASE
)
# Some imports join the package and sheet counts as "1,52 L". Only
# sheet-count-plausible values count: the crawl's notebook listings carry
# 40, 52, 60 and 100 sheets at most ("BILJEŽNICA A5 40L", "A5 52 L",
# "A4 100 L VK TU" in tests/fixtures/skolska_knjiga/, "60L" and "1,52L"
# in tests/test_mission_project_986.py). Larger "L" values — e.g. "120 L"
# on a multipack — are explicit multipack totals, not sheets in one
# notebook, and must not reduce the pack to a single notebook.
_NOTEBOOK_SHEETS_RE = re.compile(r"(?<![\w.,])(?:1[.,])?(\d{2,3})\s*l\b", re.IGNORECASE)
_NOTEBOOK_SHEETS_MAX = Decimal(100)

_GIFT_BAG_RE = re.compile(r"\bpoklon\s+vre[ćc]ic[ae]\b", re.IGNORECASE)
_CAPSULE_RE = re.compile(r"\bkapsul[ae]\b", re.IGNORECASE)
_PIECE_GOODS_RE = re.compile(
    r"\b(?:pampers|pel(?:en[ae])?|ga[ćc]ic[ae]|ga[ćc]e|maramic[ae]|"
    r"vl\.?\s*mar(?:am)?|tablet[ae]|tabl?|tbl)\b",
    re.IGNORECASE,
)
_EGGS_RE = re.compile(r"\bjaja\b", re.IGNORECASE)
_EGG_ACCESSORY_RE = re.compile(r"\b(?:za|bez)\s+(?:\w+\s+)?jaja\b", re.IGNORECASE)
_PIECE_MULTIPACK_RE = re.compile(
    r"(?<![\d.,])(\d{1,4})\s*[x×]\s*(\d{1,4})(?=$|\W|kom\b|pcs\b)",
    re.IGNORECASE,
)
_MEASURED_MULTIPACK_SUFFIX_RE = re.compile(
    r"\s*(?:[.,]\d|[x×]\s*\d|(?:mm|cm|m|mg|g|gr|dag|kg|ml|dl|l)\b)",
    re.IGNORECASE,
)

# Sizes that agree for the purposes of the disagreement check: same
# family and within 1 % of each other (relative), which covers the
# crawl's own rounding ("0,330" vs "0,33", "330 G" vs ",33").
_AGREE_REL_TOL = Decimal("0.01")

# RC3-T1 (#283) Astra amendment: a feed quantity contradicts the retail
# N/1 multiplier only when it is readable, in the same family, and
# matches neither the name size nor N × name size within ±2 %. The
# general agreement tolerance above stays at 1 % for the #482/#217
# disagreement rule.
_SLASH_CONFLICT_TOL = Decimal("0.02")
_QUOTED_MASS_TOL = Decimal("0.03")

# RC3-T2 (#284): the product-title fallback treats a title size within
# 10 % of the feed quantity as the same pack (fill-quantity drift such
# as "1.03 L" against a "Mlijeko 1 L" title); outside the tolerance the
# feed stands unchanged.
_TITLE_SIZE_TOL = Decimal("0.10")


_BASE_UNIT = {
    QuantityFamily.MASS: "kg",
    QuantityFamily.VOLUME: "l",
    QuantityFamily.PIECE: "kom",
}
_WHOLESALE_CHAINS = {"metro", "roto"}
_GASTRO_RE = re.compile(r"\bgastro\b", re.IGNORECASE)


_BASE_UNIT = {
    QuantityFamily.MASS: "kg",
    QuantityFamily.VOLUME: "l",
    QuantityFamily.PIECE: "kom",
}
_WHOLESALE_CHAINS = {"metro", "roto"}
_GASTRO_RE = re.compile(r"\bgastro\b", re.IGNORECASE)


@dataclass(frozen=True, slots=True, kw_only=True)
class CanonicalPack:
    """Sellable pack and its evidence. All quantities use the family's base."""

    family: QuantityFamily | None = None
    inner_quantity: Decimal | None = None
    pack_count: int = 1
    source: str | None = None
    disagreement: bool = False
    wholesale_case: bool = False

    @property
    def size(self) -> Decimal | None:
        if self.inner_quantity is not None:
            return self.pack_count * self.inner_quantity
        return None

    @property
    def trusted(self) -> bool:
        return self.size is not None

    @property
    def unit_base(self) -> str | None:
        return _BASE_UNIT.get(self.family) if self.family is not None else None


def _sizes_agree(a: Decimal, b: Decimal, tol: Decimal = _AGREE_REL_TOL) -> bool:
    """True when two normalised sizes are within the agreement tolerance."""
    biggest = max(abs(a), abs(b))
    return abs(a - b) <= biggest * tol


def is_notebook(name: str | None) -> bool:
    return bool(name and _NOTEBOOK_RE.search(name))


def is_piece_goods(name: str | None) -> bool:
    """Recognise names of products sold by count in retailer listings."""
    return bool(
        name
        and (
            is_notebook(name)
            or _PIECE_GOODS_RE.search(name)
            or _CAPSULE_RE.search(name)
            or _GIFT_BAG_RE.search(name)
            or (_EGGS_RE.search(name) and not _EGG_ACCESSORY_RE.search(name))
        )
    )


def _named_piece_multipack(name: str) -> tuple[int, Decimal] | None:
    _, max_count = _PLAUSIBLE_QUANTITY_RANGE[QuantityFamily.PIECE]
    for match in _PIECE_MULTIPACK_RE.finditer(name):
        count, inner = int(match.group(1)), Decimal(match.group(2))
        if (
            count > 0
            and 1 <= count * inner <= max_count
            and not _MEASURED_MULTIPACK_SUFFIX_RE.match(name, match.end())
        ):
            return count, inner
    return None


def _notebook_sheets(name: str) -> Decimal | None:
    """Sheet count implied by a "<n> L" token in a notebook name, or None.

    Only 2-3 digit values up to ``_NOTEBOOK_SHEETS_MAX`` are sheet counts
    in one notebook; larger values (e.g. "120 L" on a multipack) are
    explicit multipack totals and stay out of the fallback.
    """
    for match in _NOTEBOOK_SHEETS_RE.finditer(name):
        sheets = Decimal(match.group(1))
        if sheets <= _NOTEBOOK_SHEETS_MAX:
            return sheets
    return None


def is_missing_or_fallback_unit_price(row: Mapping[str, object]) -> bool:
    """Recognize the crawler's selling-price fallback in a stored price row."""
    return row.get("unit_price") in (
        None,
        0,
        row.get("regular_price"),
        row.get("special_price"),
        row.get("eff_price"),
    )


def _plausible_size(family: QuantityFamily, size: Decimal) -> bool:
    low, high = _PLAUSIBLE_QUANTITY_RANGE[family]
    return low <= size <= high and (family is not QuantityFamily.PIECE or size % 1 == 0)


def _name_pack(name: str, piece_goods: bool) -> CanonicalPack:
    if piece_goods:
        if pieces := _named_piece_multipack(name):
            count, inner = pieces
            return CanonicalPack(
                family=QuantityFamily.PIECE,
                pack_count=count,
                inner_quantity=inner,
                source="name",
            )
    else:
        for match in _NAME_CASE_RE.finditer(name):
            if measure := _UNIT_ALIASES.get(match.group(3).lower()):
                family, multiplier = measure
                count = int(match.group(1))
                inner = Decimal(match.group(2).replace(",", ".")) * multiplier
                if _plausible_size(family, count * inner) and _plausible_size(
                    family, inner
                ):
                    return CanonicalPack(
                        family=family,
                        pack_count=count,
                        inner_quantity=inner,
                        source="name",
                    )
                return CanonicalPack()

    for match in _NAME_SIZE_RE.finditer(name):
        measure = _UNIT_ALIASES.get(match.group(2).lower())
        if measure is None:
            continue
        family, multiplier = measure
        if piece_goods and family is not QuantityFamily.PIECE:
            continue
        size = Decimal(match.group(1).replace(",", ".")) * multiplier
        if _plausible_size(family, size):
            return CanonicalPack(family=family, inner_quantity=size, source="name")
    if piece_goods and (match := _NAME_COUNT_PER_PACK_RE.search(name)):
        count = Decimal(match.group(1))
        if count >= 2:
            return CanonicalPack(
                family=QuantityFamily.PIECE, inner_quantity=count, source="name"
            )
    if is_notebook(name) and _notebook_sheets(name) is not None:
        return CanonicalPack(
            family=QuantityFamily.PIECE, inner_quantity=Decimal(1), source="name"
        )
    return CanonicalPack()


def _slash_count(name: str, maximum: Decimal) -> int | None:
    for match in _NAME_SLASH_PACK_RE.finditer(name):
        count = int(match.group(1))
        if _NAME_SLASH_PACK_MIN <= count <= maximum:
            return count
    return None


def _case_count(total: Decimal, inner: Decimal) -> int | None:
    count = total / inner
    if count >= 2 and count == count.to_integral_value():
        return int(count)
    return None


def _implied_quantity(
    family: QuantityFamily,
    price_row: Mapping[str, object] | None,
) -> Decimal | None:
    """A distinct retailer quote can establish size for a reference-unit row."""
    if price_row is None or is_missing_or_fallback_unit_price(price_row):
        return None
    price = price_row.get("regular_price") or price_row.get("eff_price")
    rate = price_row.get("unit_price")
    if price is None or rate is None:
        return None
    price, rate = Decimal(str(price)), Decimal(str(rate))
    if not price.is_finite() or not rate.is_finite() or price <= 0 or rate <= 0:
        return None
    size = price / rate
    return size if _plausible_size(family, size) else None


def _quote_confirms_multipack_mass(
    name: str, price_row: Mapping[str, object] | None, mass: Decimal
) -> bool:
    if price_row is None:
        return False
    try:
        price = Decimal(str(price_row.get("eff_price")))
        rate = Decimal(str(price_row.get("unit_price")))
        # public.prices uses DECIMAL(10, 2). The bound also rejects exponent
        # values outside the supported source amounts before any arithmetic.
        if (
            not price.is_finite()
            or not rate.is_finite()
            or not Decimal("0.01") <= price <= Decimal("99999999.99")
            or not Decimal("0.01") <= rate <= Decimal("99999999.99")
            or abs(rate * mass - price) > price * _QUOTED_MASS_TOL
        ):
            return False

        measurements = [
            (match[1], unit)
            for match in _NAME_SIZE_RE.finditer(name)
            if (unit := _normalise_unit(match[2])) is not None
            and unit[0] in {QuantityFamily.MASS, QuantityFamily.VOLUME}
        ]
        if not measurements:
            return True
        if len(measurements) != 1 or any(
            _normalise_unit(match[3]) is not None
            for match in _NAME_CASE_RE.finditer(name)
        ):
            return False
        amount, (family, multiplier) = measurements[0]
        title_mass = Decimal(amount.replace(",", ".")) * multiplier
        return (
            family is QuantityFamily.MASS
            and abs(title_mass - mass) <= mass * _QUOTED_MASS_TOL
            and abs(rate * title_mass - price) <= price * _QUOTED_MASS_TOL
        )
    except DecimalException:
        return False


def canonicalise_pack(
    name: str | None,
    quantity: str | None,
    unit: str | None,
    *,
    context: str | None = None,
    chain_code: str | None = None,
    unit_price_missing_or_fallback: bool = False,
    price_row: Mapping[str, object] | None = None,
    product_name: str | None = None,
) -> CanonicalPack:
    """Resolve the sellable pack for one retailer listing (#266).

    A compatible explicit sold quantity is strongest evidence. A measured
    name size beats a reference quantity in a conflicting dimension, a
    numeric fallback, or a differently sized single retail pack. A measured
    multipack supplies exact arithmetic even when the feed rounds the total.
    Then try the N/1 count convention. A wholesale marker only supports
    case treatment when a measured or counted outer pack corroborates it.
    """
    name = name or ""
    scan = name
    annotation = _UNIT_ANNOTATION_RE.search(name) or _UNIT_SLASH_ANNOTATION_RE.search(
        name
    )
    annotated = _normalise_unit(annotation.group(1)) if annotation else None
    if annotation and annotated:
        scan = name[: annotation.start()]

    piece_goods = is_piece_goods(name)
    named = _name_pack(scan, piece_goods)
    name_size = named.size
    declared = _normalise_unit(unit)
    unit_token = (unit or "").strip().casefold()
    if unit_token == "pak" or (chain_code == "bipa" and unit_token in {"rl", "st"}):
        declared = (QuantityFamily.PIECE, Decimal(1))
    if (
        name_size is None
        and piece_goods
        and declared
        and declared[0] is not QuantityFamily.PIECE
        and (_EGGS_RE.search(name) or _CAPSULE_RE.search(name))
        and not _PIECE_GOODS_RE.search(name)
    ):
        # Eggs and capsules can be sold by declared net mass. Their explicit
        # measured title is still evidence when it gives no piece count.
        measured = _name_pack(scan, piece_goods=False)
        if measured.family is declared[0]:
            named = measured
            name_size = named.size
    parsed = _parse_quantity(quantity or "")
    value, suffix = parsed if parsed is not None else (Decimal(0), "")
    measure = _normalise_unit(suffix) if suffix else declared or annotated
    family, multiplier = measure if measure else (None, Decimal(1))
    feed_size = value * multiplier
    valid_feed = family is not None and _plausible_size(family, feed_size)
    # RC3-T1 (#283): a quantity that is present but unparseable, zero or
    # implausible is UNREADABLE evidence (Astra amendment): it never
    # contradicts the name, and it flags the disagreement instead of
    # being silently dropped (G2: the Konzum "0,2" placeholder rows).
    unreadable_quantity = bool((quantity or "").strip()) and not valid_feed
    wholesale_channel = (chain_code or context) in _WHOLESALE_CHAINS or bool(
        _GASTRO_RE.search(name)
    )
    _, max_piece_count = _PLAUSIBLE_QUANTITY_RANGE[QuantityFamily.PIECE]
    slash_count = _slash_count(
        scan, max_piece_count if piece_goods else _NAME_SLASH_PACK_MAX
    )
    fallback = unit_price_missing_or_fallback or (
        price_row is not None and is_missing_or_fallback_unit_price(price_row)
    )
    has_distinct_price = price_row is not None and not fallback

    pivac_tray = (
        chain_code == "pivac" and unit_token == "kom" and pivac_egg_tray_count(name)
    )
    legacy_pivac_piece = (
        chain_code == "pivac"
        and unit_token == "kom"
        and fallback
        and is_pivac_piece_placeholder(name, quantity or "")
    )
    if legacy_pivac_piece or (
        family is QuantityFamily.PIECE
        and feed_size == 1
        and unit_token != "pak"
        and (pivac_tray or (slash_count is not None and (piece_goods or suffix)))
        and (name_size is None or named.family is QuantityFamily.PIECE)
        and not has_distinct_price
        and (price_row is not None or fallback)
    ):
        return CanonicalPack(
            family=QuantityFamily.PIECE,
            inner_quantity=Decimal(1),
            source="quantity",
            disagreement=(name_size or slash_count or 1) != 1,
        )

    # Metro's bulk egg records carry a measured outer mass but no reliable
    # egg count (#258). Compare the published case mass without inventing
    # an inner count. Retail trays in the same feed weigh less than 10 kg.
    if (
        (chain_code or context) == "metro"
        and _EGGS_RE.search(name)
        and not _EGG_ACCESSORY_RE.search(name)
        and suffix
        and family is QuantityFamily.MASS
        and valid_feed
        and feed_size >= 10
    ):
        return CanonicalPack(
            family=family,
            inner_quantity=feed_size,
            source="quantity",
            wholesale_case=True,
            disagreement=True,
        )

    # Roto uses "2 g 1000/1" to specify a case. In non-wholesale titles
    # "N/1" remains a count-only fallback and cannot scale measured sizes.
    if (
        wholesale_channel
        and name_size is not None
        and named.family in {QuantityFamily.MASS, QuantityFamily.VOLUME}
        and named.pack_count == 1
    ):
        count = _slash_count(scan, Decimal(9999))
        if count is not None and _plausible_size(named.family, count * name_size):
            return replace(
                named,
                pack_count=count,
                source="case-marker",
                wholesale_case=True,
                disagreement=unreadable_quantity,
            )

    # #506: PACK signals retail multipack syntax. Neither count sets the mass.
    # An explicit net mass may supersede this count when the payable
    # quote from the same listing independently confirms it. If the title
    # supplies a mass, confirm it too before skipping the N/1 multiplier.
    if (
        slash_count is not None
        and not wholesale_channel
        and named.pack_count == 1
        and named.family in {None, QuantityFamily.MASS}
        and declared is not None
        and declared[0] is QuantityFamily.PIECE
        and suffix
        and family is QuantityFamily.MASS
        and valid_feed
        and (outer_pack := _NAME_OUTER_PACK_RE.search(scan)) is not None
        and int(outer_pack[1]) > 1
        and not fallback
        and _quote_confirms_multipack_mass(scan, price_row, feed_size)
    ):
        return CanonicalPack(
            family=family,
            inner_quantity=feed_size,
            source="quantity",
        )

    if name_size is not None:
        if (
            family is named.family is QuantityFamily.PIECE
            and valid_feed
            and feed_size > 1
            and suffix
            and named.pack_count == 1
            and feed_size != name_size
        ):
            return CanonicalPack(
                family=family,
                inner_quantity=feed_size,
                source="quantity",
                disagreement=True,
            )
        disagreement = (
            family is not None
            and value > 0
            and (family is not named.family or not _sizes_agree(feed_size, name_size))
        )
        if (
            disagreement
            and named.pack_count == 1
            and family is named.family
            and family is not QuantityFamily.PIECE
            and suffix
            and declared is not None
            and declared[0] is family
            and (wholesale_channel or (chain_code is None and context is None))
            and (count := _case_count(feed_size, name_size)) is not None
        ):
            logger.warning(
                "pack size disagreement (%s): %r, %r, %r; using the retailer quantity",
                context or chain_code,
                name,
                quantity,
                unit,
            )
            return replace(
                named,
                pack_count=count,
                source="quantity",
                disagreement=True,
                wholesale_case=True,
            )
        # RC3-T1 (#283) G1: the retail "N/1" convention multiplies a
        # measured name size — "PIVO OŽUJSKO 0,5 L 6/1" is a 6-pack of
        # 0.5 L, not 0.5 L; before this branch only wholesale channels
        # multiplied (the case-marker above). "1/1" stays 1 (the lower
        # bound inside _slash_count). The multiplier applies when no
        # readable feed quantity in the same family contradicts both the
        # name size and N × name size (±2 %, Astra amendment); an
        # unreadable quantity never contradicts but flags the
        # disagreement.
        if (
            slash_count is not None
            and slash_count <= _NAME_SLASH_PACK_MAX
            and named.pack_count == 1
            and named.family in {QuantityFamily.MASS, QuantityFamily.VOLUME}
            and _plausible_size(named.family, slash_count * name_size)
        ):
            readable = parsed is not None and value > 0
            conflict = (
                readable
                and family is named.family
                and not _sizes_agree(feed_size, name_size, _SLASH_CONFLICT_TOL)
                and not _sizes_agree(
                    feed_size, slash_count * name_size, _SLASH_CONFLICT_TOL
                )
            )
            if not conflict:
                if unreadable_quantity:
                    logger.warning(
                        "pack size disagreement (%s): %r, %r, %r; "
                        "quantity unreadable, using the name-slash",
                        context or chain_code,
                        name,
                        quantity,
                        unit,
                    )
                return replace(
                    named,
                    pack_count=slash_count,
                    source="name-slash",
                    wholesale_case=False,
                    disagreement=unreadable_quantity,
                )
        if disagreement or unreadable_quantity:
            logger.warning(
                "pack size disagreement (%s): %r, %r, %r; using the name",
                context or chain_code,
                name,
                quantity,
                unit,
            )
        return replace(
            named,
            source="name+quantity" if valid_feed and not disagreement else named.source,
            disagreement=disagreement or unreadable_quantity,
            wholesale_case=wholesale_channel and named.pack_count > 1,
        )

    # RC3-T2 (#284): when the chain name carries no measured size, the
    # canonical product title (the product table's name, never another
    # chain's listing) may supply the measured size: same quantity
    # family and within 10 % of the feed quantity it wins (fill-quantity
    # drift, e.g. "1.03 L" against "Mlijeko 1 L"), flagged as a
    # disagreement; outside the tolerance the feed stands unchanged.
    if (
        valid_feed
        and family is not None
        and family in {QuantityFamily.MASS, QuantityFamily.VOLUME}
        and product_name
        and product_name != name
    ):
        title_pack = _name_pack(product_name, is_piece_goods(product_name))
        title_size = title_pack.size
        if (
            title_pack.family is family
            and title_size is not None
            and _sizes_agree(feed_size, title_size, _TITLE_SIZE_TOL)
        ):
            return replace(
                title_pack,
                source="product-name",
                disagreement=True,
                wholesale_case=False,
            )

    if (
        valid_feed
        and family is not None
        and (
            (not piece_goods or family is QuantityFamily.PIECE)
            and (
                declared is None
                or declared[0] is family
                or (
                    suffix
                    and family is not QuantityFamily.PIECE
                    and _NAME_SINGLE_PACK_RE.search(scan)
                )
            )
            and (
                slash_count is None
                or family is not QuantityFamily.PIECE
                or feed_size != 1
            )
        )
    ):
        # A base annotation can specify the inner pack separately (#222).
        unit_annotation = _UNIT_ANNOTATION_RE.search(unit.lower()) if unit else None
        inner_measure = (
            _normalise_unit(unit_annotation.group(1)) if unit_annotation else None
        )
        if inner_measure and inner_measure[0] is family:
            inner = inner_measure[1]
            if count := _case_count(feed_size, inner):
                return CanonicalPack(
                    family=family,
                    inner_quantity=inner,
                    pack_count=count,
                    source="quantity",
                    wholesale_case=wholesale_channel,
                )
        return CanonicalPack(
            family=family,
            inner_quantity=feed_size,
            source="name+quantity"
            if annotated and not declared and not suffix
            else "quantity",
            disagreement=slash_count is not None
            and (family is not QuantityFamily.PIECE or feed_size != slash_count),
        )

    if slash_count is not None:
        # RC3-T1 (#283): the slash convention establishes the piece count,
        # but a feed quantity that is present yet unreadable (unparseable,
        # zero, or a placeholder such as the Konzum "0,2" on piece goods)
        # cannot corroborate it and flags the disagreement instead.
        return CanonicalPack(
            family=QuantityFamily.PIECE,
            inner_quantity=Decimal(slash_count),
            source="name-slash",
            disagreement=unreadable_quantity,
        )

    if family is not None and (suffix or parsed is None) and not piece_goods:
        if size := _implied_quantity(family, price_row):
            return CanonicalPack(
                family=family, inner_quantity=size, source="published-unit-price"
            )

    # A size-less listing may use a measured count on the matched EAN's
    # product title, provided this listing declares pieces and no quantity.
    if (
        product_name
        and product_name != name
        and parsed is None
        and declared
        and (declared[0] is QuantityFamily.PIECE)
    ):
        product_pack = _name_pack(product_name, is_piece_goods(product_name))
        if product_pack.family is QuantityFamily.PIECE:
            return replace(product_pack, source="product-name")

    # A declared base sales unit describes the price of one sale unit when
    # no measured pack is available, e.g. loose bananas sold by the kilogram.
    # An explicit contradictory suffix and sub-unit labels such as grams
    # still require evidence of the amount sold.
    if (
        not suffix
        and declared
        and declared[1] == 1
        and (
            (
                declared[0] is QuantityFamily.PIECE
                and (
                    not piece_goods
                    or (parsed is None and not _GIFT_BAG_RE.search(name))
                )
            )
            or (
                declared[0] is not QuantityFamily.PIECE
                and parsed is None
                and (
                    unit_token == _BASE_UNIT[declared[0]]
                    or _UNIT_ANNOTATION_RE.search(unit_token)
                )
            )
        )
    ):
        return CanonicalPack(
            family=declared[0],
            inner_quantity=Decimal(1),
            source="sales-unit",
        )
    return CanonicalPack()
