"""Pure fake-discount ("akcija") classification — cjena-hr issue #104, Phase 2 P1.

A chain labels a price "akcija" (sale). This module decides — with the
numbers shown — whether the labelled price is a genuine discount, not
genuine (fake — only with positive evidence), a neutral "no discount /
cannot verify" state, or whether the available data is insufficient to
decide.

Inputs (all pure data — no database, no network, no clock):

* a :class:`PriceRow` — the akcija claim: its date, regular price and
  special (sale) price, optionally the chain-published 30-day lowest;
* ``best_price_30`` — the chain's published 30-day lowest price, passed
  explicitly when it comes from chain stats (an explicit argument wins
  over the row's own snapshot);
* ``history`` — our own observed price rows for the same chain product.

Decision rule (strict, so tests can falsify it; order matters):

1. The current price is the row's ``special_price``. If it is missing or
   non-positive there is nothing to check: INSUFFICIENT_HISTORY.
2. If the special price is ABOVE the row's own regular price (both valid),
   the row itself proves the discount fake: NOT_GENUINE. This is positive
   evidence and needs no history. If the special price EQUALS the regular
   price, the row carries no evidence of a discount at all — that is the
   neutral "no discount / cannot verify" state NO_DISCOUNT, not a fake
   (issue #37: chains publish the current price in the regular-price
   field, so special == regular is the normal shape of a sale row, not
   proof of a fake). A special == regular row is called NOT_GENUINE only
   when a reference (best_price_30 or own history) contradicts the claim:
   it shows a day lower than the claimed price, or that the price never
   dropped below it.
3. If ``best_price_30`` is missing (or non-positive) AND fewer than
   ``min_history_dates`` distinct days within the 30-day window
   (HISTORY_WINDOW_DAYS) before the checked row have a usable price, the
   data cannot prove the claim either way: INSUFFICIENT_HISTORY. Rows
   dated the same day as the checked row are excluded (same observation —
   comparing them would compare the price with itself), future-dated rows
   cannot prove anything about the checked day, and rows older than the
   window fall outside the 30-day floor semantics best_price_30 expresses.
   A single observed day proves nothing (it may be one store's outlier),
   hence the default of 2 distinct days.
4. Otherwise the verdict compares the current price against the lowest
   usable reference (``best_price_30`` and ``history_min``): strictly
   below every reference is GENUINE; a tie or anything higher is
   NOT_GENUINE — a "sale" that only equals the lowest known price adds
   no discount.

Non-positive or missing prices are treated as missing everywhere (a
published ``best_price_30`` of 0 is garbage, not a discount). Ties between
references are resolved in favour of the first: ``best_price_30``, then
``history_min`` — the chain's own published figure names the reason first.

Module-first (Phase 2): no router wiring yet; endpoint wiring follows the
Phase 1 merge. The live database held a single price_date (2026-12-06)
when this module was written, so live own-history depth is 1 day and
today-only comparisons come out INSUFFICIENT_HISTORY — see
price-flags-report.md and evidence/price-flags/ for the measured state.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from enum import Enum
from typing import Sequence

__all__ = [
    "FlagResult",
    "HISTORY_WINDOW_DAYS",
    "HistoryRow",
    "MIN_HISTORY_DATES",
    "PriceRow",
    "Verdict",
    "classify_akcija",
]

MIN_HISTORY_DATES = 2
"""Distinct earlier days with a usable price needed when best_price_30 is missing."""

HISTORY_WINDOW_DAYS = 30
"""Own-history reference window: only rows dated within the HISTORY_WINDOW_DAYS
days immediately BEFORE the checked row count as history. The fallback
reference (history_min / history_days) mirrors the 30-day floor semantics of
best_price_30: a cheap price from months ago is not the product's current
floor, and letting it decide would mark a genuine sale not-genuine. Callers
passing a prefiltered window are safe either way — the filter is idempotent."""


class Verdict(Enum):
    """Outcome of the discount check.

    NOT_GENUINE is reserved for positive evidence that the discount is
    fake; NO_DISCOUNT is the neutral "no discount / cannot verify" state
    for rows that merely carry no discount evidence (issue #37).
    """

    GENUINE = "genuine"
    NOT_GENUINE = "not-genuine"
    NO_DISCOUNT = "no-discount"
    INSUFFICIENT_HISTORY = "insufficient-history"


@dataclass(frozen=True, slots=True, kw_only=True)
class PriceRow:
    """The price row carrying the akcija claim.

    Args:
        price_date: The date the price was observed/published.
        regular_price: The chain's regular (non-sale) price, if published.
        special_price: The claimed akcija (sale) price.
        best_price_30: The chain's published 30-day lowest, if on the row;
            an explicit argument to :func:`classify_akcija` overrides it.
    """

    price_date: date
    regular_price: Decimal | None = None
    special_price: Decimal | None = None
    best_price_30: Decimal | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class HistoryRow:
    """One of our own observed prices for the same chain product.

    Args:
        price_date: The date of the observation.
        price: The observed (effective) price, if any.
    """

    price_date: date
    price: Decimal | None


@dataclass(frozen=True, slots=True, kw_only=True)
class FlagResult:
    """The verdict plus every number that produced it.

    Args:
        verdict: One of :class:`Verdict`.
        reason: Human-readable explanation naming the deciding numbers.
        current_price: The checked akcija price (row's special_price).
        best_price_30: The chain 30-day lowest used (None if missing/invalid).
        regular_price: The row's regular price used (None if missing/invalid).
        history_min: Lowest usable own-history price within the
            HISTORY_WINDOW_DAYS-day window (None if none).
        history_days: Distinct days within that window with a usable price.
        reference_min: The lowest usable reference the verdict compared against.
        reference: Which reference that was ("regular_price" /
            "best_price_30" / "history_min").
    """

    verdict: Verdict
    reason: str
    current_price: Decimal | None
    best_price_30: Decimal | None
    regular_price: Decimal | None
    history_min: Decimal | None
    history_days: int
    reference_min: Decimal | None
    reference: str | None

    def numbers(self) -> dict[str, object]:
        """The numbers shown with the verdict, for display and logging."""
        return {
            "verdict": self.verdict.value,
            "current_price": self.current_price,
            "best_price_30": self.best_price_30,
            "regular_price": self.regular_price,
            "history_min": self.history_min,
            "history_days": self.history_days,
            "reference_min": self.reference_min,
            "reference": self.reference,
            "reason": self.reason,
        }

    def explain(self) -> str:
        """One human-readable line: the verdict and the deciding numbers."""
        return f"{self.verdict.value}: {self.reason}"


def _positive(value: Decimal | None) -> Decimal | None:
    """Return the value if it is a usable (present, > 0) price, else None."""
    if value is not None and value > 0:
        return value
    return None


def classify_akcija(
    row: PriceRow,
    history: Sequence[HistoryRow] = (),
    *,
    best_price_30: Decimal | None = None,
    min_history_dates: int = MIN_HISTORY_DATES,
) -> FlagResult:
    """Classify the row's akcija price as genuine / not-genuine / no-discount
    / insufficient.

    Pure function: same inputs always give the same result; nothing is
    read from a database, the network or the clock, and the inputs are not
    modified (all dataclasses are frozen).

    Args:
        row: The price row carrying the akcija claim.
        history: Our own observed prices for the same chain product. Only
            rows dated within the HISTORY_WINDOW_DAYS-day window
            immediately BEFORE ``row.price_date`` count as history:
            same-day rows are the same observation, future-dated rows
            cannot prove anything about the checked day, and older rows
            fall outside the 30-day floor semantics best_price_30
            expresses. The filter is idempotent, so callers passing a
            prefiltered window are safe.
        best_price_30: The chain's published 30-day lowest; overrides the
            row's own ``best_price_30`` when given (a chain-level figure
            from chain stats wins over a per-row snapshot).
        min_history_dates: Distinct earlier days with a usable price needed
            when ``best_price_30`` is missing (default 2). 0 disables the
            depth gate.

    Returns:
        A :class:`FlagResult` with the verdict, the reason and the numbers.
    """
    current = _positive(row.special_price)
    regular = _positive(row.regular_price)
    chain_best = _positive(
        best_price_30 if best_price_30 is not None else row.best_price_30
    )

    # History usable as a reference: valid prices, dated STRICTLY BEFORE the
    # checked row AND within the HISTORY_WINDOW_DAYS-day window immediately
    # before it. Same-day rows are the same observation (comparing them would
    # compare the price with itself); future-dated rows are later observations
    # that cannot prove anything about the checked day; and older rows are
    # outside the 30-day floor semantics best_price_30 expresses — a cheap
    # price from months ago is not the product's current floor. The window is
    # inclusive of its first day: [price_date - 30 days, price_date).
    window_start = row.price_date - timedelta(days=HISTORY_WINDOW_DAYS)
    usable_history: list[Decimal] = []
    earlier_days: set[date] = set()
    for h in history:
        if not (window_start <= h.price_date < row.price_date):
            continue
        p = _positive(h.price)
        if p is not None:
            usable_history.append(p)
            earlier_days.add(h.price_date)
    history_days = len(earlier_days)
    history_min: Decimal | None = min(usable_history, default=None)

    def insufficient(reason: str) -> FlagResult:
        return FlagResult(
            verdict=Verdict.INSUFFICIENT_HISTORY,
            reason=reason,
            current_price=current,
            best_price_30=chain_best,
            regular_price=regular,
            history_min=history_min,
            history_days=history_days,
            reference_min=None,
            reference=None,
        )

    if current is None:
        return insufficient(
            "no usable special (akcija) price on the row (missing or non-positive)"
        )

    # In-row fact: a sale price strictly ABOVE the regular price is positive
    # evidence the discount is fake. A sale price EQUAL to the regular price
    # carries no in-row evidence either way — the normal shape of a sale row
    # (issue #37: chains publish the current price in the regular-price
    # field) — so it is only called not-genuine when a reference contradicts
    # the claim; otherwise it is the neutral NO_DISCOUNT state.
    in_row_no_discount = regular is not None and current == regular
    if regular is not None and current > regular:
        return FlagResult(
            verdict=Verdict.NOT_GENUINE,
            reason=(
                f"akcija price {current} is at or above the row's own regular "
                f"price {regular} — the label adds no discount"
            ),
            current_price=current,
            best_price_30=chain_best,
            regular_price=regular,
            history_min=history_min,
            history_days=history_days,
            reference_min=regular,
            reference="regular_price",
        )

    # Depth gate: without the chain's 30-day lowest we need enough distinct
    # earlier days of our own history to have a reference at all.
    if chain_best is None and history_days < min_history_dates:
        if in_row_no_discount:
            return FlagResult(
                verdict=Verdict.NO_DISCOUNT,
                reason=(
                    f"akcija price {current} equals the row's own regular "
                    f"price {regular} and no lower reference is available — "
                    "no discount evidence either way"
                ),
                current_price=current,
                best_price_30=chain_best,
                regular_price=regular,
                history_min=history_min,
                history_days=history_days,
                reference_min=None,
                reference=None,
            )
        return insufficient(
            f"best_price_30 missing and only {history_days} day(s) of own "
            f"history (< {min_history_dates}) — no reference to check against"
        )

    references: list[tuple[str, Decimal]] = []
    if chain_best is not None:
        references.append(("best_price_30", chain_best))
    if history_min is not None:
        references.append(("history_min", history_min))

    reference: str | None = None
    reference_min: Decimal | None = None
    for name, value in references:
        if reference_min is None or value < reference_min:
            reference = name
            reference_min = value

    if reference_min is None or reference is None:  # defensive: refs non-empty
        return insufficient("no usable reference among best_price_30 and history")

    if in_row_no_discount:
        # special == regular: the claim needs a reference to be judged fake.
        if reference_min <= current:
            # Positive evidence: the lowest known reference is at or below the
            # claimed price, so the price never dropped below it — the "sale"
            # adds no discount and the claim is not genuine.
            return FlagResult(
                verdict=Verdict.NOT_GENUINE,
                reason=(
                    f"akcija price {current} equals the row's own regular "
                    f"price {regular}, but the lowest known reference "
                    f"{reference_min} ({reference}) shows the price never "
                    "dropped below it — the discount claim is not genuine"
                ),
                current_price=current,
                best_price_30=chain_best,
                regular_price=regular,
                history_min=history_min,
                history_days=history_days,
                reference_min=reference_min,
                reference=reference,
            )
        # No reference shows a lower day: neutral, no accusation.
        return FlagResult(
            verdict=Verdict.NO_DISCOUNT,
            reason=(
                f"akcija price {current} equals the row's own regular price "
                f"{regular}; the lowest known reference {reference_min} "
                f"({reference}) is not below it — no discount evidence either way"
            ),
            current_price=current,
            best_price_30=chain_best,
            regular_price=regular,
            history_min=history_min,
            history_days=history_days,
            reference_min=reference_min,
            reference=reference,
        )

    if current >= reference_min:
        return FlagResult(
            verdict=Verdict.NOT_GENUINE,
            reason=(
                f"akcija price {current} is not below the lowest known "
                f"reference {reference_min} ({reference})"
            ),
            current_price=current,
            best_price_30=chain_best,
            regular_price=regular,
            history_min=history_min,
            history_days=history_days,
            reference_min=reference_min,
            reference=reference,
        )
    return FlagResult(
        verdict=Verdict.GENUINE,
        reason=(
            f"akcija price {current} is below the lowest known reference "
            f"{reference_min} ({reference})"
        ),
        current_price=current,
        best_price_30=chain_best,
        regular_price=regular,
        history_min=history_min,
        history_days=history_days,
        reference_min=reference_min,
        reference=reference,
    )
