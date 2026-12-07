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
   non-null ``product_id``, or (when none carries one) the same
   non-empty ``code`` from the SAME chain (``code`` is chain-local:
   service/db/import.py:172 maps each feed's chain-local product_id to
   ChainProduct.code); brands must agree. A display name alone never
   confirms identity — generic names are shared across products.
   Without confirmed identity the module refuses to recommend.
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
7. Product identity is confirmed by ``product_id``, or by ``code`` only
   within one shared chain (``code`` is chain-local:
   service/db/import.py:172), never by the display name: every chain
   spells the same product differently (measured: product_id=530 carries
   six display names), and generic names are shared across products.
   When identity is confirmed, differing names are tolerated; without
   confirmed identity the module refuses to recommend rather than guess.
8. Quantity consistency: once identity is confirmed, comparable offers
   whose normalised quantities (quantity x unit multiplier) differ by
   more than a factor of 10 are treated as recorded in different bases —
   not different pack sizes — and the comparison is refused
   (``quantity inconsistency``). Measured: product_id=530 (Duracell)
   rows carry quantities 4, 1 and 0.096 kom; accepting them produced a
   66.5625 EUR/piece outlier and a 97.64% "saving".

Module-first (Phase 2): no router wiring yet; endpoint wiring is a
follow-up PR after this merge (same pattern as history-module #19).
See pack-size-report.md and evidence/pack-size/ for the measured state.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from enum import Enum
from typing import Sequence

__all__ = [
    "OfferEvaluation",
    "PackComparison",
    "ProductOffer",
    "QuantityFamily",
    "compare_pack_sizes",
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
    "komadi": (QuantityFamily.PIECE, Decimal(1)),
    "com": (QuantityFamily.PIECE, Decimal(1)),
    "pcs": (QuantityFamily.PIECE, Decimal(1)),
    "piece": (QuantityFamily.PIECE, Decimal(1)),
    "pieces": (QuantityFamily.PIECE, Decimal(1)),
}

# Leading numeric token of a quantity string: digits with either a dot or
# a comma as decimal separator, optionally preceded by a sign, and with
# no leading digit required (the live data contains ",2").
_QTY_NUM = re.compile(r"^\s*([-+]?(?:[0-9]+(?:[.,][0-9]+)?|[.,][0-9]+))")

# Tokens that separate a unit string's head from annotations/suffixes:
# whitespace, brackets, dots, slashes and commas (live/observed forms
# include "bez (1 kom.)", "g (1kg)", "kom.", "g/1kg").
_UNIT_SPLIT = re.compile(r"[\s().,/]+")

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
# Policy: pack sizes of one retail product rarely differ by more than an
# order of magnitude. Quantities that differ by more than this factor are
# almost certainly recorded in different bases rather than being genuinely
# different pack sizes (measured: Duracell rows of product_id=530 carry
# quantities 4, 1 and 0.096 kom — the 0.096 row alone produced a 66.5625
# EUR/piece outlier and a 97.64% "saving"; Codex P2-2).
_QUANTITY_CONSISTENCY_RATIO = Decimal(10)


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


def _identity_problem(offers: Sequence[ProductOffer]) -> str | None:
    """Why the offers cannot be confirmed as pack sizes of ONE product.

    Identity is confirmed when every offer carries the same non-null
    ``product_id`` (the stable FK), or — when no offer carries one —
    when every offer carries the same non-empty ``code`` from the SAME
    chain (``code`` is chain-local: service/db/import.py:172 maps each
    feed's chain-local product_id to ChainProduct.code, so two chains
    can reuse a code for different products). A display name alone is
    never enough: generic names are shared across products (the live
    demo's "Kuhinjsko pomagalo" spans 22 rows whose quantity semantics
    are ambiguous). Differing brands also refuse.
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
        return "different product ids: " + ", ".join(
            str(pid) for pid in sorted(pid for pid in ids if pid is not None)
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

    # Quantity consistency (Codex P2-2): confirmed identity does NOT mean
    # the quantities are trustworthy. Rows of one product whose NORMALISED
    # quantities (quantity x unit multiplier, in the family's base unit)
    # differ by more than _QUANTITY_CONSISTENCY_RATIO were recorded in
    # different bases, not sold in different pack sizes (measured:
    # product_id=530 Duracell rows carry 4, 1 and 0.096 kom). Refuse
    # instead of recommending an outlier-driven "saving".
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
    spread = max(quantities) / min(quantities)
    if spread > _QUANTITY_CONSISTENCY_RATIO:
        return _not_comparable(
            reason=(
                "quantity inconsistency: quantities of the confirmed "
                "product differ by a factor of "
                f"{spread.quantize(Decimal('0.01'))} "
                f"(> {_QUANTITY_CONSISTENCY_RATIO}) — the crawl recorded "
                "them in different bases, not different pack sizes"
            ),
            family=family if family is not None else evaluations[members[0]].family,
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
