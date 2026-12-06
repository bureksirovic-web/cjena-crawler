"""Pure pack-size / unit-price comparison — cjena-hr issue #106, Phase 2 P4.

"Bigger pack, better buy": the same product sold in different sizes is
compared by UNIT price (EUR per kg, per litre, per piece), and the
cheapest size is suggested with the saving against the dearest
alternative.

Inputs (pure data — no database, no network, no clock):

* ``offers`` — a sequence of :class:`ProductOffer` rows for the SAME
  product (same name; brand may vary in the crawl and is not checked),
  each carrying its total ``price`` in EUR plus its ``quantity`` and
  ``unit`` exactly as crawled.

Why normalisation is unavoidable: the live ``chain_products`` table
(measured 2026-12-07 00:20 CET, read-only on cjena) stores ``unit`` and
``quantity`` as free-form varchar. 232,237 rows exist; ``unit`` is
populated on all of them, ``quantity`` on 179,546 (89,251 of those
parse as numeric). The values are messy: casing varies (``kom``/``KOM``/
``ko``, ``KG``/``kg``, ``L``/``l``/``LT``), quantities use the Croatian
decimal comma (``"0,909"``, ``",2"``), some quantities embed the unit
(``"1.00 l"``), some units carry annotations (``"bez (1 kom.)"``,
``"g (1kg)"``, ``"ml (1 L)"``), and 52,691 rows carry no quantity at
all. This module normalises what it can and degrades honestly on the
rest: every offer that cannot be priced per unit is reported with its
reason instead of being silently dropped or guessed at.

Decision rule (strict, so tests can falsify it; order matters):

1. An offer is comparable only if it has a positive price, a positive
   numeric quantity, and a unit that maps to a known family (mass,
   volume, piece). Anything else is excluded with a reason.
2. Only offers in the SAME family are compared — a litre of milk and a
   kilogram of flour never cross-compare. The family with the most
   comparable offers wins; ties go to the family seen first in the
   input. Offers from the other families keep their unit price but are
   marked ``compared=False``.
3. The cheapest unit price is the suggestion. The saving is measured
   against the dearest comparable offer in that family, per unit and in
   percent (half-up, 2 decimals). Ties resolve to the first offer in
   input order.
4. Fewer than two comparable offers in one family means no comparison:
   ``comparable=False`` plus a human-readable ``reason``.
5. Offers with different product names are a caller bug: ValueError.

Unknown units (e.g. the live ``PZ``, whose meaning the crawl code does
not document) are excluded with ``unknown unit`` — never guessed.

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


# Maps a normalised (lower-case, annotation-stripped) unit string to its
# family and its multiplier to the family's base unit. Aliases cover the
# forms observed in the live crawl plus their obvious singular/plural and
# Croatian variants; anything not listed is treated as unknown.
_UNIT_ALIASES: dict[str, tuple[QuantityFamily, Decimal]] = {
    # mass
    "kg": (QuantityFamily.MASS, Decimal(1)),
    "kilogram": (QuantityFamily.MASS, Decimal(1)),
    "kilograms": (QuantityFamily.MASS, Decimal(1)),
    "g": (QuantityFamily.MASS, Decimal("0.001")),
    "gram": (QuantityFamily.MASS, Decimal("0.001")),
    "grams": (QuantityFamily.MASS, Decimal("0.001")),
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
    "bez": (QuantityFamily.PIECE, Decimal(1)),
}

# Leading numeric token of a quantity string: digits with either a dot or
# a comma as decimal separator, optionally preceded by a sign, and with
# no leading digit required (the live data contains ",2").
_QTY_NUM = re.compile(r"^\s*([-+]?(?:[0-9]+(?:[.,][0-9]+)?|[.,][0-9]+))")

_PERCENT_SCALE = Decimal("100")
_PERCENT_QUANT = Decimal("0.01")


@dataclass(frozen=True, slots=True, kw_only=True)
class ProductOffer:
    """One crawl row: a product sold at a price, with its size fields.

    ``quantity`` and ``unit`` are kept verbatim from the crawl (varchar);
    the module normalises them internally. ``price`` is the total price
    in EUR for the stated quantity — not a unit price.
    """

    name: str
    price: Decimal | None
    quantity: str | None = None
    unit: str | None = None
    brand: str | None = None
    chain: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class OfferEvaluation:
    """Per-offer outcome of the comparison.

    ``unit_price`` is EUR per base unit of the family (per kg / per l /
    per piece) and is ``None`` when the offer was excluded;
    ``excluded_reason`` names why. ``compared`` is True only for offers
    that entered the winning family's comparison.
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


def _parse_quantity(raw: str) -> Decimal | None:
    """Parse a crawled quantity string; None when it has no numeric part.

    Handles the Croatian decimal comma and unit suffixes embedded in the
    quantity (``"1.00 l"``, ``"2,5 kg"``); the suffix is ignored because
    the ``unit`` field is the authoritative one.
    """
    match = _QTY_NUM.match(raw)
    if match is None:
        return None
    text = match.group(1).replace(",", ".")
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _normalise_unit(raw: str | None) -> tuple[QuantityFamily, Decimal] | None:
    """Map a crawled unit string to (family, multiplier); None if unknown.

    Live units carry annotations (``"bez (1 kom.)"``, ``"g (1kg)"``):
    the alias is the first token before whitespace or a bracket.
    """
    if raw is None:
        return None
    token = raw.strip().lower()
    if not token:
        return None
    if token in _UNIT_ALIASES:
        return _UNIT_ALIASES[token]
    head = re.split(r"[\s(]", token, maxsplit=1)[0]
    return _UNIT_ALIASES.get(head)


def _evaluate_offer(
    offer: ProductOffer,
) -> tuple[Decimal | None, QuantityFamily | None, str | None]:
    """Unit price, family and exclusion reason for one offer.

    Exactly one of (unit_price, family) is None when excluded_reason is
    set; otherwise excluded_reason is None.
    """
    if offer.price is None:
        return None, None, "missing price"
    if offer.price <= 0:
        return None, None, "non-positive price"
    if offer.quantity is None or not offer.quantity.strip():
        return None, None, "missing quantity"
    quantity = _parse_quantity(offer.quantity)
    if quantity is None:
        return None, None, f"unparseable quantity {offer.quantity!r}"
    if quantity == 0:
        return None, None, "zero quantity"
    if quantity < 0:
        return None, None, f"negative quantity {offer.quantity!r}"
    normalised = _normalise_unit(offer.unit)
    if normalised is None:
        if offer.unit is None or not offer.unit.strip():
            return None, None, "missing unit"
        return None, None, f"unknown unit {offer.unit!r}"
    family, multiplier = normalised
    return offer.price / (quantity * multiplier), family, None


def compare_pack_sizes(offers: Sequence[ProductOffer]) -> PackComparison:
    """Compare unit prices across pack sizes of the same product.

    See the module docstring for the decision rule. Raises ValueError
    when the offers do not all carry the same product name.
    """
    names = {offer.name.strip().casefold() for offer in offers}
    if len(names) > 1:
        raise ValueError(
            "offers must be the same product (different names: "
            + ", ".join(sorted(offer.name for offer in offers))
            + ")"
        )

    evaluations: list[OfferEvaluation] = []
    by_family: dict[QuantityFamily, list[int]] = {}
    for index, offer in enumerate(offers):
        unit_price, family, reason = _evaluate_offer(offer)
        if reason is None and unit_price is not None and family is not None:
            evaluations.append(
                OfferEvaluation(
                    offer=offer,
                    unit_price=unit_price,
                    family=family,
                    excluded_reason=None,
                    compared=False,
                )
            )
            by_family.setdefault(family, []).append(index)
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

    candidate_families = [family for family in by_family if len(by_family[family]) >= 2]
    if not candidate_families:
        if not offers:
            reason = "no offers supplied"
        elif all(evaluation.excluded_reason is not None for evaluation in evaluations):
            reason = "no offer has a usable price, quantity and unit"
        else:
            reason = (
                "only one comparable offer per unit family — nothing to compare against"
            )
        return PackComparison(
            comparable=False,
            family=None,
            best=None,
            best_unit_price=None,
            dearest=None,
            dearest_unit_price=None,
            saving_per_unit=None,
            saving_percent=None,
            reason=reason,
            evaluations=tuple(evaluations),
        )

    # The family with the most comparable offers wins; dict order is
    # input order, so ties go to the family seen first.
    chosen = max(candidate_families, key=lambda family: len(by_family[family]))
    members = by_family[chosen]
    member_set = set(members)

    # Best: lowest unit price, ties to the first offer in input order.
    best_index = min(members, key=lambda index: (evaluations[index].unit_price, index))
    # Dearest: highest unit price, ties also to the first offer.
    dearest_index = max(
        members,
        key=lambda index: (evaluations[index].unit_price, -index),
    )
    best_price = evaluations[best_index].unit_price
    dearest_price = evaluations[dearest_index].unit_price
    assert best_price is not None and dearest_price is not None
    saving_per_unit = dearest_price - best_price
    saving_percent = (saving_per_unit / dearest_price * _PERCENT_SCALE).quantize(
        _PERCENT_QUANT, rounding=ROUND_HALF_UP
    )

    evaluated = tuple(
        replace(evaluation, compared=True) if index in member_set else evaluation
        for index, evaluation in enumerate(evaluations)
    )
    return PackComparison(
        comparable=True,
        family=chosen,
        best=offers[best_index],
        best_unit_price=best_price,
        dearest=offers[dearest_index],
        dearest_unit_price=dearest_price,
        saving_per_unit=saving_per_unit,
        saving_percent=saving_percent,
        reason=None,
        evaluations=evaluated,
    )
