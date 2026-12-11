"""Property test: canonicalise_pack vs hand-labelled packs (#282).

RC3-T4b of epic #266. Astra's critique of the T4 split: checking
``unit_price_min == min_price / base_quantity`` is tautological — it
re-runs #270's own division against itself. This test instead compares
``canonicalise_pack`` against a hand-labelled CSV of real listing rows
(``tests/fixtures/pack_labels_266.csv``). Every expected
``pack_count`` / ``inner_quantity`` / unit family in the fixture was
labelled from the product/package semantics — what the listing actually
is — NOT by running the code under test, so a regression in
``service/pack_size.py`` fails here instead of agreeing with itself.
Scope note (Luna FIX on head 917d538): the labelling independence is a
provenance fact about the fixture (hand-recorded from product semantics,
ticket #282); what the SUITE mechanically proves is that the comparison
consumes the labels and is non-vacuous — pinned by
``test_flipping_one_label_fails_exactly_that_row`` (a fixture-regression
guard), not by re-deriving how the labels were written.

Fixture columns:

* ``chain`` — chain code as the router passes it (``canonicalise_pack``
  ``chain_code``); drives wholesale/metro/pivac behaviour.
* ``category`` — coverage tag (eggs N/1, pivac per-piece, Konzum "0,2"
  placeholder, beer 6/1, multipacks, wholesale cases, size-less milk,
  retail measured sizes, piece goods, loose goods, fail-closed).
* ``name`` / ``quantity`` / ``unit`` — the listing row verbatim as the
  feed publishes it (Croatian decimal comma included); empty = None.
* ``price`` / ``unit_price`` — the offer's price and published unit
  price. ``unit_price`` equal to (or empty vs) ``price`` reproduces the
  router's fallback marker (``is_missing_or_fallback_unit_price``); a
  distinct ``unit_price`` marks a genuinely published one. Together
  they build the ``price_row`` the v2 router passes.
* ``product_name`` — optional EAN/product title (empty = None), the
  router's ``product_name`` argument.
* ``expected_pack_count`` / ``expected_inner_quantity`` /
  ``expected_family`` — the hand-labelled answer.

Known gaps labelled per the endorsed head behaviour (the design's
G-list; each is a later ticket's job, not this one's):

* ``beer_6_1`` — "PIVO ... 0,5 L 6/1" is labelled with the 6-pack total
  (pack_count 6): RC3-T1/#283 (merged) adds the retail N/1 multiplier, so
  these rows now match the post-#283 behaviour.
* ``milk_sizeless`` "Mlijeko trajno" — the feed fill quantity 1,03 L
  survives until RC3-T2/#284 reads the authoritative title size (G3).
* ``milk_sizeless`` "MLIJEKO 0,2 ZBREGOV VINDIJA" — no size evidence in
  the feed, so the sales-unit doctrine publishes 1 kom (G7).

No database, no network, no clock: pure function against pure data.
"""

from __future__ import annotations

import csv
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final

import pytest

from service.pack_size import QuantityFamily, canonicalise_pack

FIXTURE: Final[Path] = Path(__file__).parent / "fixtures" / "pack_labels_266.csv"

# The ticket's mandatory coverage; the fixture may carry more.
REQUIRED_CATEGORIES: Final[frozenset[str]] = frozenset(
    {
        "eggs_n1",
        "pivac_piece",
        "konzum_placeholder",
        "beer_6_1",
        "multipack_6x1",
        "wholesale_case",
        "milk_sizeless",
    }
)

FAMILY_BY_LABEL: Final[Mapping[str, QuantityFamily]] = {
    "mass": QuantityFamily.MASS,
    "volume": QuantityFamily.VOLUME,
    "piece": QuantityFamily.PIECE,
}


@dataclass(frozen=True)
class LabelledRow:
    """One fixture row: a verbatim listing plus its hand-labelled pack."""

    index: int
    chain: str
    category: str
    name: str
    quantity: str | None
    unit: str | None
    price: Decimal
    unit_price: Decimal | None
    product_name: str | None
    expected_pack_count: int
    expected_inner_quantity: Decimal | None
    expected_family: QuantityFamily | None

    @property
    def price_row(self) -> dict[str, object]:
        """The price row the v2 router hands to canonicalise_pack."""
        return {
            "regular_price": self.price,
            "eff_price": self.price,
            "special_price": None,
            "unit_price": self.unit_price,
        }


def _text(row: Mapping[str, object], key: str) -> str | None:
    value = row.get(key)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _require(row: Mapping[str, object], key: str) -> str:
    text = _text(row, key)
    if text is None:
        raise ValueError(f"fixture row is missing column {key!r}")
    return text


def _decimal(row: Mapping[str, object], key: str) -> Decimal:
    text = _require(row, key)
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"fixture column {key!r} is not a number: {text!r}") from exc


def _decimal_or_none(row: Mapping[str, object], key: str) -> Decimal | None:
    text = _text(row, key)
    if text is None:
        return None
    try:
        return Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"fixture column {key!r} is not a number: {text!r}") from exc


def _family_or_none(row: Mapping[str, object], key: str) -> QuantityFamily | None:
    text = _text(row, key)
    if text is None:
        return None
    family = FAMILY_BY_LABEL.get(text)
    if family is None:
        raise ValueError(f"fixture column {key!r} is not a known family: {text!r}")
    return family


def _load_rows() -> list[LabelledRow]:
    rows: list[LabelledRow] = []
    with FIXTURE.open(newline="", encoding="utf-8") as handle:
        for index, raw in enumerate(csv.DictReader(handle), start=1):
            rows.append(
                LabelledRow(
                    index=index,
                    chain=_require(raw, "chain"),
                    category=_require(raw, "category"),
                    name=_require(raw, "name"),
                    quantity=_text(raw, "quantity"),
                    unit=_text(raw, "unit"),
                    price=_decimal(raw, "price"),
                    unit_price=_decimal_or_none(raw, "unit_price"),
                    product_name=_text(raw, "product_name"),
                    expected_pack_count=int(_require(raw, "expected_pack_count")),
                    expected_inner_quantity=_decimal_or_none(
                        raw, "expected_inner_quantity"
                    ),
                    expected_family=_family_or_none(raw, "expected_family"),
                )
            )
    return rows


ROWS: Final[list[LabelledRow]] = _load_rows()


def _matches(row: LabelledRow) -> tuple[bool, str]:
    """Compare canonicalise_pack output against one row's hand-labelled pack.

    Returns ``(ok, message)``. Shared by the per-row parametrized test and the
    label-flip meta-test so both exercise the identical comparison.
    """
    pack = canonicalise_pack(
        name=row.name,
        quantity=row.quantity,
        unit=row.unit,
        chain_code=row.chain,
        price_row=row.price_row,
        product_name=row.product_name,
    )
    if pack.family is not row.expected_family:
        return False, (
            f"row {row.index} ({row.chain} {row.name!r}): "
            f"family {pack.family!r} != label {row.expected_family!r}"
        )
    if pack.inner_quantity != row.expected_inner_quantity:
        return False, (
            f"row {row.index} ({row.chain} {row.name!r}): "
            f"inner_quantity {pack.inner_quantity!r} != "
            f"label {row.expected_inner_quantity!r}"
        )
    if pack.pack_count != row.expected_pack_count:
        return False, (
            f"row {row.index} ({row.chain} {row.name!r}): "
            f"pack_count {pack.pack_count!r} != label {row.expected_pack_count!r}"
        )
    return True, ""


@pytest.mark.parametrize(
    "row",
    ROWS,
    ids=[f"{row.index:02d}-{row.chain}-{row.category}" for row in ROWS],
)
def test_canonicalise_pack_matches_fixture_label(row: LabelledRow) -> None:
    ok, message = _matches(row)
    assert ok, message


def test_flipping_one_label_fails_exactly_that_row() -> None:
    # crawler#282 (Luna FIX on head 917d538): this is a fixture-REGRESSION
    # guard, not an independence proof. Flip ONE expected label, re-run the
    # identical comparison across every row, and confirm exactly the flipped
    # row fails — every other row still matches. What it proves: the
    # comparison actually consumes the labels and is non-vacuous, so a label
    # (or a code regression that moves one row's pack_count) cannot silently
    # pass. Label independence is an authoring fact about the fixture (the
    # expected values were hand-recorded from product semantics before the
    # comparison existed, per the module docstring and ticket #282); no test
    # can re-derive that, so the claim is scoped here and not overclaimed.
    target = next(r for r in ROWS if r.expected_pack_count >= 1)
    flipped = replace(target, expected_pack_count=target.expected_pack_count + 1)
    # Compare against the set with the ONE label flipped.
    rows_with_flip = [flipped if r.index == target.index else r for r in ROWS]
    results = {row.index: _matches(row) for row in rows_with_flip}
    # The flipped row must fail; every unmodified row must still pass.
    assert results[target.index][0] is False
    failing = [idx for idx, (ok, _) in results.items() if not ok]
    assert failing == [target.index], (
        f"flipping row {target.index} should fail exactly that row, got {failing}"
    )
    # And the un-flipped original must still match (sanity: the flip is the
    # only difference).
    assert _matches(target)[0] is True


def test_fixture_covers_at_least_sixty_real_rows() -> None:
    assert len(ROWS) >= 60


def test_fixture_covers_required_categories() -> None:
    categories = {row.category for row in ROWS}
    missing = REQUIRED_CATEGORIES - categories
    assert not missing, f"fixture is missing required categories: {sorted(missing)}"
