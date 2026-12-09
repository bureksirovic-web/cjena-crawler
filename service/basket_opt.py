# VENDORED — do not edit here. Source of truth: the job repo.
#
# Vendored verbatim (pure-function half) from:
#     bureksirovic-web/cjena-hr  ->  cjena_etl/basket_opt.py
#     (job dir /home/tomi/Research/jobs/2026-12-06-cjena-hr, branch master)
#     issue: bureksirovic-web/cjena-hr#89 — "Two-store visit optimisation
#     (owner ask) not exposed by the live API"; vendored 2026-12-06 by lane
#     basket-endpoint (branch lane/basket-endpoint, this repo).
#
# Upstream provenance: owner lane **basket-engine**; 36 tests in the job repo
# (tests/test_basket_opt.py), mutation-tested. The algorithm is NOT rebuilt
# here: changes go to the job repo and are re-vendored (keep this header).
#
# Deltas vs upstream (comment/whitespace only — logic and error messages
# unchanged; verified by running the upstream test suite against this copy,
# see tests/test_basket_opt_vendored.py):
#   1. this comment block;
#   2. whitespace re-wrapping by `ruff format` (this repo: ruff default
#      line-length 88; upstream job repo: 100);
#   3. mypy-style `type: ignore[rule]` comments rewritten to blanket
#      `type: ignore` form (honoured by both pyright upstream and ty here),
#      plus 2 added / 1 removed where ty's narrowing differs from pyright's.
#   4. LOGIC CHANGE (f8-threshold lane, issue bureksirovic-web/cjena-hr#147,
#      2026-12-07): familiarity threshold (pair recommended only when the
#      saving is >= max(2.00 EUR, 5 % of the best single-store total), both
#      settable) and a three-store evaluation ("three_store" recommendation,
#      additive to the existing contract). Mirror these changes to the job
#      repo (cjena_etl/basket_opt.py + tests/test_basket_opt.py) and re-vendored.
"""cjena_etl/basket_opt.py — cross-store basket optimisation (pure function).

Owner: **basket-engine** (job 2026-12-06-cjena-hr). New file; no existing
module in this package is touched.

The owner's requirement, verbatim:

    "User should be able to register, setup his town and then enter his cart
    for the day, it should then get calculation where is the whole cart
    cheapest or offer a two store visit for more savings"

This module implements the optimisation half of that sentence. It is a pure
function: it takes store prices and a basket, returns a result. No database,
no network, no I/O — callers (the API lane) prepare the inputs.

Semantics preserved from ``web/lib/api.ts`` ``getBasketPrices`` (do not
regress — verified review finding, see that file's RANKING RULE comment):

* A store missing ANY basket item never competes for "cheapest". A basket
  that is 90 % available and cheap is a trap: the user drives there and
  cannot finish the shop. ``SingleOption`` therefore only ever contains a
  store whose price vector covers every basket item.
* Incomplete stores are reported (via ``CoverageReport``) but never ranked
  as a total.

The two-store rule, stated precisely:

1. **Best single store** — the store minimising the total over items it can
   supply *in full*. Stores missing any item do not compete.
2. **Best two-store visit** — for each unordered pair of stores (A, B) the
   total is the sum over items of ``min(price_A, price_B) * qty`` — but a
   pair is eligible only if the two stores *together* cover every item. No
   item is ever silently dropped: an item neither store carries makes the
   pair ineligible, not cheaper.
3. **The saving is reported explicitly.** If the best pair is not strictly
   cheaper than the best single store, the single store is returned and the
   note says so — a second visit is never invented to look useful.

The familiarity threshold (issue #147 — a live case recommended a two-store
visit saving €0.15): a two-store visit is RECOMMENDED only when its saving
is meaningful, i.e. at least ``max(DEFAULT_MIN_PAIR_SAVING_EUR,
DEFAULT_MIN_PAIR_SAVING_FRACTION * best single-store total)`` — default
€2.00 and 5 %, both settable per call (``min_pair_saving_eur`` /
``min_pair_saving_fraction``). Below that the recommendation stays
"single" and the note says how much a stranger store would have saved.
The threshold gates SAVING claims only; a COMPLETION claim (no single
store can finish the basket) is still recommended — there is no single
total to take 5 % of, and the claim rests on exact arithmetic.

The three-store option (issue #147; crawler #9): the optimiser also
evaluates the best three-store visit. It is recommended only when it beats
the best two-store visit by at least the same threshold and (when a single
store exists) clears the threshold against that store; otherwise the
two-store or single recommendation stands. ``recommendation`` may
therefore also be "three_store" — an ADDITIVE value next to the existing
"single" | "pair" | "none" contract.

Cross-store comparison requires the same product identified across chains
(``products.ean`` is the join key). Measured coverage on live ``cjena``
(2026-12-06, see ``basket-engine-report.md``): only ~16 % of catalog
products appear in 2+ chains, so coverage per basket is reported alongside
every total, and a pair whose saving rests on too thin a coverage is marked
``trustworthy=False`` rather than presented as a finding.

Money: prices arrive as int/float/Decimal and are converted to integer
cents (ROUND_HALF_UP) once, at the boundary; all comparison and summation
is exact integer arithmetic; results are returned as ``Decimal`` EUR
quantised to cents. Quantities are positive ints. Everything is
deterministic: ties break by ``(total, store ids)`` in scan order, and the
scan order is fixed (input order after deduplication).

Complexity: the pair scan is O(S²·I) in the worst case, with three
practical reductions measured in the report: identical price vectors are
deduplicated (sound — identical vectors give identical eligibility and
totals), item-availability bitmasks make the eligibility test O(1), and a
global lower bound (sum of per-item minima across all stores) allows early
exit once the best pair found is at or below it (no remaining pair can
strictly improve). The three-store scan is O(S³·I) over the same
deduplicated vectors, capped at ``TRIPLE_SCAN_MAX_STORES`` distinct stores
(public-endpoint latency budget; measured towns carry 13–17 mapped stores)
and uses the same global-lower-bound early exit.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

__all__ = [
    "DEFAULT_MIN_PAIR_SAVING_EUR",
    "DEFAULT_MIN_PAIR_SAVING_FRACTION",
    "BasketOptimization",
    "CoverageReport",
    "ItemCoverage",
    "PairOption",
    "PairSplitLine",
    "SingleOption",
    "SplitLine",
    "StorePrices",
    "ThreeStoreOption",
    "TRIPLE_SCAN_MAX_STORES",
    "optimize_basket",
]

_CENTS_PER_EUR = Decimal(100)

# ---------------------------------------------------------------------------
# Familiarity threshold (issue #147): a two-store visit is recommended only
# when its saving is meaningful. Both defaults are owner-set and overridable
# per call (see optimize_basket).
# ---------------------------------------------------------------------------

#: Absolute floor: a stranger store must save at least this much EUR.
DEFAULT_MIN_PAIR_SAVING_EUR = Decimal("2.00")
#: Relative floor: ... and at least this fraction of the best single-store
#: total (0.05 = 5 %). The threshold is the MAX of the two.
DEFAULT_MIN_PAIR_SAVING_FRACTION = Decimal("0.05")

#: Latency cap for the three-store scan: distinct price vectors beyond this
#: skip the O(S³) enumeration (the pair scan is unaffected; the response says
#: why). Measured towns carry 13–17 mapped stores, so this only guards
#: hypothetical mega-towns; public endpoints must stay bounded.
TRIPLE_SCAN_MAX_STORES = 80


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StorePrices:
    """One store's effective unit prices for the basket items.

    ``prices`` maps basket EAN -> effective unit price (special price if the
    store runs one, else regular), or ``None`` when the store does not carry
    the item. Keys outside the basket are ignored. ``chain_code`` is
    informational metadata only (coverage is defined per *store*, since two
    stores of the same chain can still price differently); it may be empty.
    """

    store_id: str
    name: str = ""
    chain_code: str = ""
    prices: Mapping[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ItemCoverage:
    """Per-item cross-store availability within the considered stores."""

    ean: str
    #: Number of stores carrying the item at all (>= 1 to appear here).
    stores_with_price: int
    #: Number of distinct non-empty chain codes among those stores.
    chains_with_price: int
    #: True when at least two stores carry the item, i.e. the item is
    #: *comparable* across stores — the raw material of any two-store saving.
    comparable: bool


@dataclass(frozen=True)
class CoverageReport:
    """How much of the basket can actually be compared across stores.

    With only ~16 % of catalog products present in 2+ chains (measured on
    live cjena, 2026-12-06), this report is not decoration: it is the
    difference between "we optimised your basket" and "we added three
    numbers". ``thin`` is the gate behind ``PairOption.trustworthy``.
    """

    basket_size: int
    #: Items carried by at least two of the considered stores.
    comparable_items: int
    #: comparable_items / basket_size (0.0 for an empty basket).
    coverage_fraction: float
    #: True when coverage is too thin to trust a two-store saving
    #: (comparable_items < min_comparable_items OR fraction <
    #: min_comparable_fraction).
    thin: bool
    per_item: tuple[ItemCoverage, ...] = ()


@dataclass(frozen=True)
class SingleOption:
    """The best store that can supply the ENTIRE basket. Never a store
    missing any item — see the module docstring's ranking rule."""

    store_id: str
    name: str
    chain_code: str
    #: Total EUR for the whole basket at this store.
    total: Decimal


@dataclass(frozen=True)
class PairSplitLine:
    """Where one basket item is bought in the best two-store visit."""

    ean: str
    #: The store of the pair that supplies this item (cheaper of the two;
    #: the only carrier when just one of them has it).
    store_id: str
    store_name: str
    unit_price: Decimal
    qty: int
    line_total: Decimal


#: A three-store split has exactly the same shape as a pair's split: the
#: cheapest of the THREE stores that carry the item (issue #147).
SplitLine = PairSplitLine


@dataclass(frozen=True)
class PairOption:
    """The best eligible two-store visit, if one exists.

    ``total`` is exact arithmetic over the pair's price vectors: every item
    is priced at the cheaper of the two stores that carry it, multiplied by
    its quantity, and the pair is eligible only when the two together carry
    ALL items. ``saving`` is
    versus the best single store (``None`` when no single store is
    complete); a non-positive saving means the second visit buys nothing —
    ``recommendation`` then stays "single" and the note says so.

    ``trustworthy`` is False when basket coverage is too thin for a
    *saving* to mean anything (see ``CoverageReport.thin``). A pair may
    still be recommended under thin coverage when it is a COMPLETION (no
    single store can finish the basket): that claim rests on exact
    arithmetic over every item, not on cross-store comparison, and the
    caveat is attached to the note instead.
    """

    store_a_id: str
    store_b_id: str
    store_a_name: str
    store_b_name: str
    store_a_chain: str
    store_b_chain: str
    total: Decimal
    #: single.total - pair.total, in EUR; negative means the pair costs
    #: MORE than the single store. None when no single store is complete.
    saving_vs_single: Decimal | None
    trustworthy: bool
    untrustworthy_reason: str | None
    #: Which store of the pair buys which item, in basket order.
    split: tuple[PairSplitLine, ...] = ()


@dataclass(frozen=True)
class ThreeStoreOption:
    """The best eligible three-store visit, if one exists (issue #147).

    Same exact arithmetic as ``PairOption`` over three price vectors: every
    item is priced at the cheapest of the three stores that carry it, and
    the triple is eligible only when the three together carry ALL items.

    ``saving_vs_single`` is versus the best single store (``None`` when no
    single store is complete). ``improvement_vs_pair`` is
    ``pair.total - three_store.total`` — how much the third store adds on
    top of the best two-store visit (``None`` when no pair exists). A
    three-store visit is only RECOMMENDED when ``improvement_vs_pair``
    clears the same familiarity threshold as the pair rule; otherwise the
    pair (or single) stands and this object is reported for information.

    ``trustworthy`` follows the same coverage gate as ``PairOption``.
    """

    store_a_id: str
    store_b_id: str
    store_c_id: str
    store_a_name: str
    store_b_name: str
    store_c_name: str
    store_a_chain: str
    store_b_chain: str
    store_c_chain: str
    total: Decimal
    #: single.total - three_store.total, in EUR; None when no single store
    #: is complete.
    saving_vs_single: Decimal | None
    #: pair.total - three_store.total, in EUR; None when no pair exists.
    improvement_vs_pair: Decimal | None
    trustworthy: bool
    untrustworthy_reason: str | None
    #: Which store of the triple buys which item, in basket order.
    split: tuple[SplitLine, ...] = ()


@dataclass(frozen=True)
class BasketOptimization:
    """The full result. ``recommendation`` is one of "single" | "pair" |
    "three_store" | "none"; ``note`` is a plain-language sentence suitable
    for the UI; ``degraded`` is True when the result carries a caveat
    (coverage too thin for the saving claim) or no recommendation could be
    made (empty basket, nothing available).

    ``three_store`` / ``three_store_reason`` and ``min_saving_required_eur``
    are ADDITIVE fields (issue #147): the pre-#147 contract — ``single``,
    ``pair``, ``recommendation`` in {"single","pair","none"}, ``note``,
    ``coverage``, ``degraded`` — is unchanged; ``recommendation`` may now
    also be "three_store". ``min_saving_required_eur`` is the familiarity
    threshold actually applied (``max(min_pair_saving_eur, fraction *
    single.total)``; the EUR floor alone when no single store exists)."""

    basket_size: int
    stores_considered: int
    single: SingleOption | None
    #: Why there is no single option (None when ``single`` is set).
    single_reason: str | None
    pair: PairOption | None
    #: Why there is no pair option (None when ``pair`` is set).
    pair_reason: str | None
    recommendation: str
    note: str
    coverage: CoverageReport
    degraded: bool
    #: Best eligible three-store visit (issue #147), or None. Additive.
    three_store: ThreeStoreOption | None = None
    #: Why there is no three-store option (None when ``three_store`` is set).
    three_store_reason: str | None = None
    #: The familiarity threshold applied to the saving claim, in EUR
    #: (``max(min_pair_saving_eur, fraction * single.total)``; the EUR floor
    #: alone when no single store exists). Additive (issue #147).
    min_saving_required_eur: Decimal | None = None


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _price_to_cents(value: Any, *, ean: str, store_id: str) -> int | None:
    """Convert one price to integer cents, or None for "not carried".

    Accepts int/float/Decimal (never bool, never str). Must be finite and
    >= 0. Rounding is ROUND_HALF_UP at the cent boundary, applied once.
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise TypeError(
            f"price for ean {ean!r} at store {store_id!r} must be int/float/Decimal or None, "
            f"got {type(value).__name__}"
        )
    try:
        d = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    except (
        InvalidOperation
    ) as exc:  # pragma: no cover - Decimal(str) of a float is always valid
        raise ValueError(
            f"price for ean {ean!r} at store {store_id!r} is not a number: {value!r}"
        ) from exc
    if not d.is_finite():
        raise ValueError(
            f"price for ean {ean!r} at store {store_id!r} is not finite: {value!r}"
        )
    if d < 0:
        raise ValueError(
            f"price for ean {ean!r} at store {store_id!r} is negative: {value!r}"
        )
    cents = int((d * _CENTS_PER_EUR).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return cents


def _cents_to_eur(cents: int) -> Decimal:
    return (Decimal(cents) / _CENTS_PER_EUR).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def _eur(cents: int | None) -> Decimal | None:
    return None if cents is None else _cents_to_eur(cents)


def _validate_basket(basket: Mapping[str, Any]) -> list[tuple[str, int]]:
    if not isinstance(basket, Mapping):
        raise TypeError(
            f"basket must be a mapping ean->qty, got {type(basket).__name__}"
        )
    items: list[tuple[str, int]] = []
    for ean, qty in basket.items():
        if not isinstance(ean, str) or not ean:
            raise ValueError(f"basket ean must be a non-empty string, got {ean!r}")
        if isinstance(qty, bool) or not isinstance(qty, int):
            raise TypeError(
                f"quantity for ean {ean!r} must be an int, got {type(qty).__name__}"
            )
        if qty < 1:
            raise ValueError(f"quantity for ean {ean!r} must be >= 1, got {qty}")
        items.append((ean, qty))
    return items


def _validate_stores(stores: Iterable[Any]) -> list[StorePrices]:
    out: list[StorePrices] = []
    seen: set[str] = set()
    for s in stores:
        if not isinstance(s, StorePrices):
            raise TypeError(f"stores must contain StorePrices, got {type(s).__name__}")
        if not isinstance(s.store_id, str) or not s.store_id:
            raise ValueError(f"store_id must be a non-empty string, got {s.store_id!r}")
        if s.store_id in seen:
            raise ValueError(f"duplicate store_id {s.store_id!r}")
        seen.add(s.store_id)
        if not isinstance(s.prices, Mapping):
            raise TypeError(f"prices for store {s.store_id!r} must be a mapping")
        # Keys in s.prices outside the basket are ignored: a store may quote
        # items the user did not ask for; coverage only counts basket items.
        out.append(s)
    return out


def _validate_threshold(
    value: Any,
    default: Decimal,
    *,
    name: str,
    maximum: Decimal | None = None,
) -> Decimal:
    """Coerce a familiarity-threshold argument to a finite, non-negative
    Decimal (None -> ``default``). Mirrors ``_price_to_cents``'s coercion:
    int/float/Decimal accepted, bool and str rejected (issue #147)."""
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise TypeError(
            f"{name} must be int/float/Decimal or None, got {type(value).__name__}"
        )
    try:
        d = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    except (
        InvalidOperation
    ) as exc:  # pragma: no cover - Decimal(str) of a float is always valid
        raise ValueError(f"{name} is not a number: {value!r}") from exc
    if not d.is_finite():
        raise ValueError(f"{name} is not finite: {value!r}")
    if d < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    if maximum is not None and d > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {value!r}")
    return d


# ---------------------------------------------------------------------------
# The optimiser
# ---------------------------------------------------------------------------


def _uncarryable_clause(
    uncarryable: list[str], n_stores: int, *, store_set_capped: bool
) -> str:
    """Phrase the basket items that no given store carries (cjena-crawler#219).

    Over a COMPLETE store set the claim is absolute: "carried by no store".
    Over a CAPPED subset the same evidence only proves the item is missing
    from the considered stores — a carrying store may sit outside the
    subset — so the claim is scoped: "not carried by any of the N stores
    considered". The EAN list is unchanged (first 5, then ", ...").
    """
    eans = f"{', '.join(uncarryable[:5])}{', ...' if len(uncarryable) > 5 else ''}"
    carried_by = (
        f"not carried by any of the {n_stores} stores considered"
        if store_set_capped
        else "carried by no store"
    )
    return f"{len(uncarryable)} item(s) {carried_by} ({eans})"


def optimize_basket(
    stores: Iterable[StorePrices],
    basket: Mapping[str, int],
    *,
    min_comparable_fraction: float = 0.5,
    min_comparable_items: int = 2,
    min_pair_saving_eur: Decimal | int | float | None = None,
    min_pair_saving_fraction: Decimal | int | float | None = None,
    max_triple_stores: int | None = None,
    store_set_capped: bool = False,
) -> BasketOptimization:
    """Best single store and best multi-store visit(s) for ``basket``.

    Parameters
    ----------
    stores:
        The stores in the user's town, each with effective unit prices for
        the basket items (``None`` or a missing key = not carried).
    basket:
        Mapping ean -> quantity (positive int). Insertion order is the
        report order. An empty basket is valid and yields recommendation
        "none".
    min_comparable_fraction / min_comparable_items:
        The coverage floor below which a two-store saving is not trusted.
        Defaults: at least 50 % of basket items carried by >= 2 stores,
        and at least 2 comparable items in absolute terms.
    min_pair_saving_eur / min_pair_saving_fraction:
        The familiarity threshold of issue #147: a two-store visit is
        recommended only when its saving is >= ``max(min_pair_saving_eur,
        min_pair_saving_fraction * best single-store total)``. Defaults:
        ``DEFAULT_MIN_PAIR_SAVING_EUR`` (€2.00) and
        ``DEFAULT_MIN_PAIR_SAVING_FRACTION`` (5 %). The threshold gates
        SAVING claims only; COMPLETION claims (no single store can finish
        the basket) are recommended regardless.
    max_triple_stores:
        Cap on the number of distinct price vectors the O(S³) three-store
        scan may enumerate (default ``TRIPLE_SCAN_MAX_STORES``); beyond it
        the three-store option is skipped with a reason, keeping public
        endpoint latency bounded.
    store_set_capped:
        cjena-crawler#219: set to ``True`` when ``stores`` is a capped
        SUBSET of the town's stores (e.g. the ``MAX_PLAN_STORES`` plan
        bound, #180). The "no store carries item X" evidence then only
        covers the considered subset, so the uncarryable-item note is
        SCOPED to it ("not carried by any of the N stores considered")
        instead of asserting the absolute "carried by no store" — which
        is false when a carrying store sits outside the subset (the
        basket view prices that item in the full store set). Default
        ``False`` keeps the absolute phrasing for complete store sets.

    Raises
    ------
    ValueError on malformed input (bad qty, negative/non-finite price,
    duplicate or empty store_id, non-numeric price, bad threshold).

    Returns
    -------
    BasketOptimization — see the dataclasses above. Deterministic for a
    given input: ties in totals break by store-id scan order, which is the
    input order after deduplication of identical price vectors.
    """
    items = _validate_basket(basket)
    eans = [ean for ean, _ in items]
    qtys = [qty for _, qty in items]
    store_list = _validate_stores(stores)
    min_pair_saving_eur_val = _validate_threshold(
        min_pair_saving_eur,
        DEFAULT_MIN_PAIR_SAVING_EUR,
        name="min_pair_saving_eur",
    )
    min_pair_saving_fraction_val = _validate_threshold(
        min_pair_saving_fraction,
        DEFAULT_MIN_PAIR_SAVING_FRACTION,
        name="min_pair_saving_fraction",
        maximum=Decimal(1),
    )
    if max_triple_stores is None:
        max_triple_stores_val = TRIPLE_SCAN_MAX_STORES
    elif isinstance(max_triple_stores, bool) or not isinstance(max_triple_stores, int):
        raise TypeError(
            f"max_triple_stores must be an int or None, "
            f"got {type(max_triple_stores).__name__}"
        )
    elif max_triple_stores < 1:
        raise ValueError(f"max_triple_stores must be >= 1, got {max_triple_stores}")
    else:
        max_triple_stores_val = max_triple_stores
    n_items = len(eans)
    n_stores = len(store_list)

    # -- per-store price vectors in integer cents, aligned with `eans` ------
    # vector[i] is cents for item i, or None when the store does not carry it.
    vectors: list[tuple[int | None, ...]] = []
    for s in store_list:
        vec = tuple(
            _price_to_cents(s.prices.get(ean), ean=ean, store_id=s.store_id)
            for ean in eans
        )
        vectors.append(vec)

    # -- coverage -----------------------------------------------------------
    per_item: list[ItemCoverage] = []
    comparable_items = 0
    for i, ean in enumerate(eans):
        carriers = [
            s for s, v in zip(store_list, vectors, strict=True) if v[i] is not None
        ]
        chains = {s.chain_code for s in carriers if s.chain_code}
        comparable = len(carriers) >= 2
        if comparable:
            comparable_items += 1
        per_item.append(
            ItemCoverage(
                ean=ean,
                stores_with_price=len(carriers),
                chains_with_price=len(chains),
                comparable=comparable,
            )
        )
    coverage_fraction = (comparable_items / n_items) if n_items else 0.0
    thin = n_items > 0 and (
        comparable_items < min_comparable_items
        or coverage_fraction < min_comparable_fraction
    )
    coverage = CoverageReport(
        basket_size=n_items,
        comparable_items=comparable_items,
        coverage_fraction=coverage_fraction,
        thin=thin,
        per_item=tuple(per_item),
    )

    # -- empty basket -------------------------------------------------------
    if n_items == 0:
        return BasketOptimization(
            basket_size=0,
            stores_considered=n_stores,
            single=None,
            single_reason="empty basket",
            pair=None,
            pair_reason="empty basket",
            recommendation="none",
            note="Basket is empty — add items to compare stores.",
            coverage=coverage,
            degraded=True,
        )

    # -- 1. best single store: complete coverage only ------------------------
    best_single_idx: int | None = None
    best_single_total: int | None = None
    for idx, vec in enumerate(vectors):
        if any(c is None for c in vec):
            continue  # incomplete never competes (ranking rule)
        total = sum(c * q for c, q in zip(vec, qtys, strict=True))  # type: ignore
        if best_single_total is None or (total, store_list[idx].store_id) < (
            best_single_total,
            store_list[best_single_idx].store_id,  # type: ignore
        ):
            best_single_total = total
            best_single_idx = idx
    single: SingleOption | None = None
    single_reason: str | None = None
    if best_single_idx is not None:
        s = store_list[best_single_idx]
        single = SingleOption(
            store_id=s.store_id,
            name=s.name,
            chain_code=s.chain_code,
            total=_eur(best_single_total),  # type: ignore
        )
    else:
        # Report how close the best incomplete store was, for the UI note.
        best_missing = min(
            (sum(1 for c in v if c is None) for v in vectors), default=n_items
        )
        single_reason = (
            f"no store carries all {n_items} items (best store misses {best_missing})"
            if n_stores
            else "no stores given"
        )

    # -- shared store-set reductions (used by the pair and triple scans) -----
    # Deduplicate identical price vectors: identical vectors give identical
    # eligibility and totals, so the first representative is enough (sound
    # reduction, measured in the report).
    reps: dict[tuple[int | None, ...], int] = {}
    for idx, vec in enumerate(vectors):
        reps.setdefault(vec, idx)
    # Fixed scan order = input order of first occurrence.
    rep_indices = sorted(reps.values())
    # Missing-item bitmasks: eligibility of a pair/triple is
    # (mask_a & mask_b [& mask_c]) == 0.
    masks = [
        sum(1 << i for i, c in enumerate(vectors[idx]) if c is None)
        for idx in rep_indices
    ]
    # Global lower bound on any multi-store total: sum of per-item minima
    # across ALL stores. Once the best found total is <= LB, no remaining
    # combination can strictly improve, so the scans can stop (ties keep the
    # first found). Items no store carries are skipped (they make every
    # multi-store combination ineligible anyway, via ``uncarryable``), and
    # with no stores at all every scan is skipped.
    lb = 0
    if store_list:
        for i in range(n_items):
            col = [v[i] for v in vectors if v[i] is not None]
            if col:
                lb += min(col) * qtys[i]  # type: ignore
    best_pair_total: int | None = None
    best_pair: tuple[int, int] | None = None  # indices into rep_indices

    # -- 2. best two-store visit --------------------------------------------
    # Items no store carries make every pair ineligible; say so once.
    uncarryable = [
        ean for i, ean in enumerate(eans) if all(v[i] is None for v in vectors)
    ]
    pair: PairOption | None = None
    pair_reason: str | None = None

    if n_stores == 0:
        pair_reason = "no stores given"
    elif uncarryable:
        pair_reason = (
            f"no two stores together carry all items: "
            f"{_uncarryable_clause(uncarryable, n_stores, store_set_capped=store_set_capped)}"
        )
    elif n_stores == 1:
        pair_reason = "only one store in town — a two-store visit is impossible"
    else:
        # Missing-item bitmasks make the eligibility test O(1); the shared
        # reductions above (reps / rep_indices / masks / lb) are reused here
        # and by the three-store scan.
        for ai in range(len(rep_indices)):
            va = vectors[rep_indices[ai]]
            ma = masks[ai]
            for bi in range(ai + 1, len(rep_indices)):
                if ma & masks[bi]:
                    continue  # some item missing from both
                vb = vectors[rep_indices[bi]]
                total = 0
                for i in range(n_items):
                    ca, cb = va[i], vb[i]
                    if ca is None:
                        total += cb * qtys[i]  # type: ignore
                    elif cb is None:
                        total += ca * qtys[i]
                    else:
                        total += min(ca, cb) * qtys[i]
                if best_pair_total is None or (
                    total,
                    rep_indices[ai],
                    rep_indices[bi],
                ) < (
                    best_pair_total,
                    rep_indices[best_pair[0]],  # type: ignore
                    rep_indices[best_pair[1]],  # type: ignore
                ):
                    best_pair_total = total
                    best_pair = (ai, bi)
                    if best_pair_total <= lb:
                        break
            if best_pair_total is not None and best_pair_total <= lb:
                break

        if best_pair is None and pair_reason is None:
            # Every item is carried by somebody, but no two of them together
            # carry them all (e.g. three stores each specialising in one item).
            pair_reason = "no two stores together carry all items"

        if best_pair is not None:
            ia, ib = best_pair
            sa = store_list[rep_indices[ia]]
            sb = store_list[rep_indices[ib]]
            va = vectors[rep_indices[ia]]
            vb = vectors[rep_indices[ib]]
            split_lines: list[PairSplitLine] = []
            for i, ean in enumerate(eans):
                ca, cb = va[i], vb[i]
                if ca is None or (cb is not None and cb < ca):
                    winner, wprice = sb, cb
                else:
                    winner, wprice = sa, ca
                split_lines.append(
                    PairSplitLine(
                        ean=ean,
                        store_id=winner.store_id,
                        store_name=winner.name,
                        unit_price=_eur(wprice),  # type: ignore
                        qty=qtys[i],
                        line_total=_eur(wprice * qtys[i]),  # type: ignore
                    )
                )
            saving_cents: int | None = None
            if best_single_total is not None:
                saving_cents = best_single_total - best_pair_total
            untrustworthy_reason = (
                f"coverage too thin to trust a two-store saving: only "
                f"{comparable_items} of {n_items} basket items "
                f"({coverage_fraction:.0%}) are carried by 2+ stores"
                if thin
                else None
            )
            pair = PairOption(
                store_a_id=sa.store_id,
                store_b_id=sb.store_id,
                store_a_name=sa.name,
                store_b_name=sb.name,
                store_a_chain=sa.chain_code,
                store_b_chain=sb.chain_code,
                total=_eur(best_pair_total),  # type: ignore
                saving_vs_single=_eur(saving_cents),
                trustworthy=not thin,
                untrustworthy_reason=untrustworthy_reason,
                split=tuple(split_lines),
            )

    # -- 2b. best three-store visit (issue #147) ------------------------------
    # Same exact arithmetic as the pair scan over three price vectors, with
    # the same bitmask eligibility ((mask_a & mask_b & mask_c) == 0) and the
    # same global-lower-bound early exit (a triple total is >= lb, so once
    # the best triple found is <= lb no remaining triple can improve). The
    # O(S³) scan is capped at max_triple_stores distinct price vectors to
    # keep public-endpoint latency bounded.
    three_store: ThreeStoreOption | None = None
    three_store_reason: str | None = None

    if n_stores == 0:
        three_store_reason = "no stores given"
    elif uncarryable:
        three_store_reason = (
            f"no three stores together carry all items: "
            f"{_uncarryable_clause(uncarryable, n_stores, store_set_capped=store_set_capped)}"
        )
    elif n_stores <= 2:
        three_store_reason = (
            f"only {n_stores} store{'s' if n_stores != 1 else ''} in town — "
            f"a three-store visit is impossible"
        )
    elif len(rep_indices) > max_triple_stores_val:
        three_store_reason = (
            f"{len(rep_indices)} distinct price vectors exceed the three-store "
            f"scan cap ({max_triple_stores_val}) — the pair result stands"
        )
    else:
        best_triple_total: int | None = None
        best_triple: tuple[int, int, int] | None = None
        n_rep = len(rep_indices)
        for ai in range(n_rep):
            va = vectors[rep_indices[ai]]
            ma = masks[ai]
            for bi in range(ai + 1, n_rep):
                # NB: no pair-level eligibility prune here — a triple is
                # eligible when (mask_a & mask_b & mask_c) == 0, so two
                # stores may miss a shared item as long as the third carries
                # it (the pair scan's prune does not apply).
                mb = masks[bi]
                vb = vectors[rep_indices[bi]]
                for ci in range(bi + 1, n_rep):
                    if ma & mb & masks[ci]:
                        continue  # some item missing from all three
                    vc = vectors[rep_indices[ci]]
                    total = 0
                    for i in range(n_items):
                        ca, cb, cc = va[i], vb[i], vc[i]
                        cheapest = ca
                        if cb is not None and (cheapest is None or cb < cheapest):
                            cheapest = cb
                        if cc is not None and (cheapest is None or cc < cheapest):
                            cheapest = cc
                        total += cheapest * qtys[i]  # type: ignore
                    if best_triple_total is None or (
                        total,
                        rep_indices[ai],
                        rep_indices[bi],
                        rep_indices[ci],
                    ) < (
                        best_triple_total,
                        rep_indices[best_triple[0]],  # type: ignore
                        rep_indices[best_triple[1]],  # type: ignore
                        rep_indices[best_triple[2]],  # type: ignore
                    ):
                        best_triple_total = total
                        best_triple = (ai, bi, ci)
                        if best_triple_total <= lb:
                            break
                if best_triple_total is not None and best_triple_total <= lb:
                    break
            if best_triple_total is not None and best_triple_total <= lb:
                break

        if best_triple is None and three_store_reason is None:
            # Every item is carried by somebody, but no three of them together
            # carry them all.
            three_store_reason = "no three stores together carry all items"

        if best_triple is not None:
            ia, ib, ic = best_triple
            sa = store_list[rep_indices[ia]]
            sb = store_list[rep_indices[ib]]
            sc = store_list[rep_indices[ic]]
            va = vectors[rep_indices[ia]]
            vb = vectors[rep_indices[ib]]
            vc = vectors[rep_indices[ic]]
            split_lines3: list[SplitLine] = []
            for i, ean in enumerate(eans):
                # Cheapest of the three stores that carry the item; eligibility
                # guarantees at least one does.
                candidates = [
                    (s, p)
                    for s, p in ((sa, va[i]), (sb, vb[i]), (sc, vc[i]))
                    if p is not None
                ]
                winner, wprice = min(candidates, key=lambda sp: sp[1])
                split_lines3.append(
                    SplitLine(
                        ean=ean,
                        store_id=winner.store_id,
                        store_name=winner.name,
                        unit_price=_eur(wprice),  # type: ignore
                        qty=qtys[i],
                        line_total=_eur(wprice * qtys[i]),  # type: ignore
                    )
                )
            three_saving_cents: int | None = None
            if best_single_total is not None:
                three_saving_cents = best_single_total - best_triple_total
            improvement_cents: int | None = None
            if best_pair_total is not None and best_triple_total is not None:
                improvement_cents = best_pair_total - best_triple_total
            three_store = ThreeStoreOption(
                store_a_id=sa.store_id,
                store_b_id=sb.store_id,
                store_c_id=sc.store_id,
                store_a_name=sa.name,
                store_b_name=sb.name,
                store_c_name=sc.name,
                store_a_chain=sa.chain_code,
                store_b_chain=sb.chain_code,
                store_c_chain=sc.chain_code,
                total=_eur(best_triple_total),  # type: ignore
                saving_vs_single=_eur(three_saving_cents),
                improvement_vs_pair=_eur(improvement_cents),
                trustworthy=not thin,
                untrustworthy_reason=(
                    f"coverage too thin to trust a three-store saving: only "
                    f"{comparable_items} of {n_items} basket items "
                    f"({coverage_fraction:.0%}) are carried by 2+ stores"
                    if thin
                    else None
                ),
                split=tuple(split_lines3),
            )

    # -- 3. familiarity threshold (issue #147) --------------------------------
    # The saving a multi-store visit must beat to be recommended at all:
    # max(min_pair_saving_eur, min_pair_saving_fraction * best single-store
    # total), in integer cents (the percentage part rounded UP, so the
    # threshold is never looser than stated). When no single store exists
    # the percentage term is vacuous and the threshold degrades to the
    # EUR floor — a multi-store option in that territory is a completion
    # claim, which the pair scan recommends ungated (see section 4).
    floor_cents = int(
        (min_pair_saving_eur_val * _CENTS_PER_EUR).to_integral_value(
            rounding=ROUND_HALF_UP
        )
    )
    if best_single_total is not None:
        min_saving_cents = max(
            floor_cents,
            int(
                (min_pair_saving_fraction_val * best_single_total).to_integral_value(
                    rounding=ROUND_CEILING
                )
            ),
        )
    else:
        min_saving_cents = floor_cents
    min_saving_required_eur = _eur(min_saving_cents)

    # -- 4. recommendation ----------------------------------------------------
    # Two distinct claims a multi-store option can make, trusted differently:
    #   * a SAVING claim ("two stores beat the cheapest single store by €X")
    #     rests on cross-store price comparison — it is only trusted when
    #     coverage is not thin (see CoverageReport.thin) AND the saving
    #     clears the familiarity threshold above (issue #147: a live case
    #     recommended a two-store visit saving €0.15);
    #   * a COMPLETION claim ("no single store can finish the shop, but these
    #     stores together can, for €X") rests on exact arithmetic over every
    #     item — eligibility already forbids dropped items — so it is
    #     reported even when coverage is thin, with the caveat attached, and
    #     the threshold does not gate it (there is no single total to take a
    #     percentage of).
    # A three-store visit is recommended only when it beats the best
    # two-store visit by the same threshold (or, when no pair exists, saves
    # at least the threshold against the single store).
    pair_recommended = pair is not None and (
        single is None
        or (
            pair.trustworthy
            and pair.saving_vs_single is not None
            and pair.saving_vs_single > Decimal(0)  # never claim a zero saving
            and pair.saving_vs_single * _CENTS_PER_EUR >= min_saving_cents
        )
    )

    three_recommended = False
    if three_store is not None:
        if single is None and pair is None:
            # Pure completion claim: no threshold gate (mirrors the pair's
            # completion semantics); caveat attached to the note.
            three_recommended = True
        elif single is None:
            # Completion territory with a pair present: the third store must
            # earn its place against the pair by the same threshold (which
            # here is the EUR floor — no single total to take a % of).
            three_recommended = (
                three_store.improvement_vs_pair is not None
                and three_store.improvement_vs_pair > Decimal(0)
                and three_store.improvement_vs_pair * _CENTS_PER_EUR >= min_saving_cents
            )
        elif pair is None:
            # No two-store option exists: gate the three-store saving against
            # the single store with the same threshold.
            three_recommended = (
                three_store.trustworthy
                and three_store.saving_vs_single is not None
                and three_store.saving_vs_single > Decimal(0)
                and three_store.saving_vs_single * _CENTS_PER_EUR >= min_saving_cents
            )
        else:
            # Pair exists: the third store must beat it by the threshold.
            three_recommended = (
                three_store.trustworthy
                and three_store.improvement_vs_pair is not None
                and three_store.improvement_vs_pair > Decimal(0)
                and three_store.improvement_vs_pair * _CENTS_PER_EUR >= min_saving_cents
            )

    if three_recommended and three_store is not None:
        recommendation = "three_store"
        if single is None and pair is None:
            note = (
                f"No single store carries all {n_items} items; buying from "
                f"{three_store.store_a_name or three_store.store_a_id}, "
                f"{three_store.store_b_name or three_store.store_b_id} and "
                f"{three_store.store_c_name or three_store.store_c_id} "
                f"completes the basket for €{three_store.total}."
            )
        elif pair is None:
            assert three_store.saving_vs_single is not None
            note = (
                f"Visit three stores ({three_store.store_a_name or three_store.store_a_id} + "
                f"{three_store.store_b_name or three_store.store_b_id} + "
                f"{three_store.store_c_name or three_store.store_c_id}) and save "
                f"€{three_store.saving_vs_single} versus the cheapest single store."
            )
        else:
            assert three_store.improvement_vs_pair is not None
            note = (
                f"Visit three stores ({three_store.store_a_name or three_store.store_a_id} + "
                f"{three_store.store_b_name or three_store.store_b_id} + "
                f"{three_store.store_c_name or three_store.store_c_id}): "
                f"€{three_store.improvement_vs_pair} cheaper than the best "
                f"two-store visit (total €{three_store.total})."
            )
        # The completion-territory branches are recommended even when
        # coverage is thin (the pair's precedent); attach the caveat.
        if not three_store.trustworthy:
            note += f" Caveat: {three_store.untrustworthy_reason}."
    elif pair_recommended and pair is not None:
        recommendation = "pair"
        if single is None:
            note = (
                f"No single store carries all {n_items} items; buying from "
                f"{pair.store_a_name or pair.store_a_id} and "
                f"{pair.store_b_name or pair.store_b_id} completes the basket "
                f"for €{pair.total}."
            )
            if not pair.trustworthy:
                note += f" Caveat: {pair.untrustworthy_reason}."
        else:
            assert pair.saving_vs_single is not None
            note = (
                f"Visit two stores ({pair.store_a_name or pair.store_a_id} + "
                f"{pair.store_b_name or pair.store_b_id}) and save "
                f"€{pair.saving_vs_single} versus the cheapest single store."
            )
    elif single is not None:
        recommendation = "single"
        if pair is None:
            note = (
                f"Buy everything at {single.name or single.store_id} for "
                f"€{single.total}. {pair_reason or 'No two-store visit available.'}"
            )
        elif not pair.trustworthy:
            note = (
                f"Buy everything at {single.name or single.store_id} for "
                f"€{single.total}. A two-store visit could not be assessed: "
                f"{pair.untrustworthy_reason}."
            )
        elif pair.saving_vs_single == Decimal(0):
            note = (
                f"Buy everything at {single.name or single.store_id} for "
                f"€{single.total}. The best two-store visit also totals "
                f"€{pair.total} — a second visit saves nothing."
            )
        elif pair.saving_vs_single is not None and pair.saving_vs_single < Decimal(0):
            extra = -pair.saving_vs_single
            note = (
                f"Buy everything at {single.name or single.store_id} for "
                f"€{single.total}. A second visit would cost €{extra} more "
                f"(best pair totals €{pair.total}) — one store is enough."
            )
        else:
            # 0 < saving < threshold: the issue #147 case — a second visit
            # saves something, but not enough to be worth the trip.
            assert pair.saving_vs_single is not None
            note = (
                f"Buy everything at {single.name or single.store_id} for "
                f"€{single.total}. A two-store visit would save only "
                f"€{pair.saving_vs_single} — below the "
                f"€{min_saving_required_eur} minimum to be worth the trip."
            )
    else:
        recommendation = "none"
        note = (
            f"No store option available: {single_reason}. {pair_reason or ''}".strip()
        )

    degraded = (
        recommendation == "none"
        or (pair is not None and not pair.trustworthy)
        or (
            recommendation == "three_store"
            and three_store is not None
            and not three_store.trustworthy
        )
    )

    return BasketOptimization(
        basket_size=n_items,
        stores_considered=n_stores,
        single=single,
        single_reason=single_reason,
        pair=pair,
        pair_reason=pair_reason,
        recommendation=recommendation,
        note=note,
        coverage=coverage,
        degraded=degraded,
        three_store=three_store,
        three_store_reason=three_store_reason,
        min_saving_required_eur=min_saving_required_eur,
    )
