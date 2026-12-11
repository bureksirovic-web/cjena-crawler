"""Taxonomy v1 listing rules for search before leaf assignments are published."""

import re
from dataclasses import dataclass
from typing import Any

from service.listing_queries import ListingRules, fold_name


def _words(alternatives: str) -> str:
    return rf"\b(?:{alternatives})\b"


def _category_tokens(alternatives: str) -> str:
    return rf"(?:^|;)\s*(?:{alternatives})\s*(?:;|$)"


_FOOD = _category_tokens(
    r"hrana|pice|pakirana hrana i pice|svjezi odjeli|hladeno i smrznuto"
)
_NON_FOOD = _category_tokens(
    r"kozmetika|sredstva za ciscenje|proizvodi za kucanstvo|toaletne potrepstine|"
    r"neprehrana|kucne potrepstine|ambalaza|higijena|drogerija|kemija"
)
_SCENTED = (
    r"sapun\w*|sampon\w*|dezodorans\w*|deo|losion\w*|osvjezivac\w*|"
    r"sonax|sprej\w*|spray|mirisn\w* stapic\w*|svijec\w*|deterdzent\w*|"
    r"sredstv\w* za ciscenje|gel za tusiranje|kapsul\w* za pranje"
)


@dataclass(frozen=True)
class CategoryIntent:
    rules: ListingRules
    unit: str
    preferred_name: str | None = None
    piece_name: str | None = None
    variant_requested: bool = False

    def price_key(self, product: dict[str, Any]) -> tuple[bool, float]:
        offers = product["chains"]
        piece_name = self.piece_name
        names = [product.get("raw_name"), *(offer["raw_name"] for offer in offers)]
        piece = piece_name is not None and any(
            name and re.search(piece_name, fold_name(name)) for name in names
        )
        unit = "kom" if piece else self.unit
        prices = (
            offer["unit_price_min"]
            for offer in offers
            if offer["canonical_pack"]
            and offer["canonical_pack"]["unit_base"] == unit
            and not offer["wholesale_case"]
            and offer["unit_price_min"] is not None
        )
        # A coffee capsule's €/piece and ground coffee's €/kg are separate
        # comparisons. Keep weight packs first within the same name tier.
        return piece, min(prices, default=float("inf"))


def _intent(
    name: str,
    unit: str,
    *,
    exclude: str = "",
    non_food: bool = False,
    preferred_name: str | None = None,
    piece_name: str | None = None,
    variant_requested: bool = False,
) -> CategoryIntent:
    allowed, denied = (_NON_FOOD, _FOOD) if non_food else (_FOOD, _NON_FOOD)
    exclusions = exclude if non_food else "|".join(filter(None, (_SCENTED, exclude)))
    return CategoryIntent(
        ListingRules(
            required_name=name,
            excluded_name=_words(exclusions) if exclusions else None,
            # Retailer categories can merge conflicting labels with ';'.
            excluded_category=rf"^(?!.*{allowed}).*{denied}",
        ),
        unit,
        preferred_name=preferred_name,
        piece_name=piece_name,
        variant_requested=variant_requested,
    )


_COFFEE = _words(r"kav(?:a|e|u|om)|coffee")
_CAPSULES = _words(r"kaps|kapsul\w*|nespresso|dolce gusto|tassimo|caffitaly|pods")
_COFFEE_READY = r"go|leden\w*|iced|cold\s+brew|landessa|limenk\w*"
_COFFEE_READY_NAMES = _words(_COFFEE_READY)
_COFFEE_SCENT_NAMES = _words(r"sonax|osvjezivac\w*|sprej\w*")
_COFFEE_OTHER = (
    r"juh\w*|tort\w*|kolac\w*|liker\w*|jogurt\w*|bombon\w*|cok|cokol\w*|"
    r"keks\w*|sladoled\w*|vrhnj\w*|mlijek\w*|aparat\w*|mlin\w*|salic\w*|"
    r"soljic\w*|miris\w*|perilic\w*|pranje|ariel|persil|faks|bonux|"
    r"bijel\w*|bije|divka|cikorij\w*|kavovin\w*|zitn\w*|inka|surogat\w*|"
    r"zamjen\w*"
)
_COFFEE_PACKS = _intent(
    rf"(?:{_COFFEE}|{_CAPSULES}|"
    + _words(r"espresso|nescafe|cappuccino|kapucino|barcaffe classic|franck jubilarna")
    + ")",
    "kg",
    exclude=rf"{_COFFEE_OTHER}|{_COFFEE_READY}|napit\w*",
    preferred_name=_COFFEE,
    piece_name=_CAPSULES,
)
_READY_COFFEE = _intent(
    rf"(?:{_COFFEE}.*{_COFFEE_READY_NAMES}|{_COFFEE_READY_NAMES}.*{_COFFEE}|"
    rf"{_words(r'cold brew|landessa.*(?:espresso|cappuccino|latte)')})",
    "l",
    exclude=rf"{_COFFEE_OTHER}|prah|instant|kapsul\w*",
)
_COFFEE_SCENT = _intent(
    rf"(?:{_COFFEE_SCENT_NAMES}.*{_COFFEE}|{_COFFEE}.*{_COFFEE_SCENT_NAMES})",
    "kom",
    non_food=True,
)
_PAPER = _words(r"(?:wc|toal(?:etni|et)?)[\s.-]+papir|papir[\s.-]+(?:wc|toaletni)")
_WET = _words(r"vlaz\w*|vl|moist")
_DRY_PAPER = _intent(
    _PAPER,
    "kom",
    non_food=True,
    exclude=r"vlaz\w*|vl|moist|maramic\w*|kuhinj\w*|drzac\w*|stalak|osvjezivac\w*|kemijski",
)
_WET_PAPER = _intent(rf"(?:{_WET}.*{_PAPER}|{_PAPER}.*{_WET})", "kom", non_food=True)
_SKYR = _intent(_words("skyr"), "kg", exclude=r"napitak|desert\w*|krema za")
_BLUEBERRY_SKYR = _intent(
    _words("skyr"),
    "kg",
    exclude=(
        r"napitak|desert\w*|krema za|jagod\w*|vanil\w*|malin\w*|breskv\w*|"
        r"sumsk\w*|mang\w*|limun\w*|visnj\w*|banan\w*|cokolad\w*|"
        r"kokos\w*|ananas\w*|marakuj\w*|stracciatell\w*"
    ),
    preferred_name=_words(r"borovnic\w*|blueberr\w*"),
    variant_requested=True,
)
_OAT_DRINK = _intent(
    _words(r"zob\w*\b.*\bnapit\w*|napit\w*\b.*\bzob\w*|oat[\s-]+drink"),
    "l",
    exclude=r"jogurt\w*|desert\w*|krema\w*|juh\w*|kav\w*|coffee|leden\w*",
    preferred_name=(
        rf"^(?!.*{_words(r'barista|cokolad\w*|kakao|vanil\w*|jagod\w*|okus\w*')})"
    ),
)
_RICE = _intent(
    _words(r"riz|riz(?:a|e|u|i|om)|basmati|arborio|parboiled"),
    "kg",
    exclude=(
        r"cok|cokol\w*|mikado|napit\w*|kreker\w*|vafl\w*|puding\w*|pahulj\w*|"
        r"cips\w*|galet\w*|krispi\w*|kolac\w*|mlijecna|mlijek\w*|"
        r"gotovo jelo|gotov rizoto|rizoto gotov|krem\w*"
    ),
)
_ORANGE = _intent(
    _words(r"naranc(?:a|e|i|u|om|ama)"),
    "kg",
    exclude=(
        r"sok\w*|nektar\w*|sirup\w*|cokolad\w*|okus\w*|caj\w*|liker\w*|"
        r"bombon\w*|dzem\w*|marmelad\w*|koric\w*|arom\w*|jogurt\w*|"
        r"sladoled\w*|napit\w*|kolac\w*|keks\w*|kupk\w*|ulj\w*|"
        r"pice|negaziran\w*|fruc"
    ),
)
_MILK = _intent(
    _words(r"mlijek(?:o|a|u|om)|mlije|mlij|mleko"),
    "l",
    exclude=(
        r"cokol\w*|cok|kakao|prah\w*|kav\w*|biljn\w*|zob\w*|soj\w*|"
        r"badem\w*|kokos\w*|riz\w*|napit\w*|keks\w*|puding\w*|"
        r"kondenz\w*|dojenc\w*|jogurt\w*|sir\w*|desert\w*|des|"
        r"kupk\w*|mask\w*|krem\w*|mlijek\w* za tijel\w*|vrc\w* za"
    ),
    preferred_name=rf"{_words(r'uht|trajno|svjeze|pasterizirano')}|\bmlijeko\s+\d",
)

# The fixed CAT-6 owner query set can run before the taxonomy build (#403–406).
# Lookup is exact after folding so qualifiers outside the table keep their
# established search behavior, including searches for named scented products.
_INTENTS = {
    "kava": _COFFEE_PACKS,  # kava.mljevena/zrno/kapsule/instant
    "kave": _COFFEE_PACKS,
    "kava to go": _READY_COFFEE,  # kava.napitak
    "ledena kava": _READY_COFFEE,
    "kava ledena": _READY_COFFEE,
    "sprej kava": _COFFEE_SCENT,  # cis.osvjezivaci
    "sonax sprej kava": _COFFEE_SCENT,
    "toaletni papir": _DRY_PAPER,  # hig.toaletni_papir
    "wc papir": _DRY_PAPER,
    "vlazni toaletni papir": _WET_PAPER,  # hig.vlazni_tp
    "toaletni papir vlazni": _WET_PAPER,
    "skyr": _SKYR,
    "skyr borovnica": _BLUEBERRY_SKYR,
    "skyr borovnice": _BLUEBERRY_SKYR,
    "zobeni napitak": _OAT_DRINK,  # mlijeko.biljno
    "zobeno mlijeko": _OAT_DRINK,
    "riza": _RICE,  # tj.riza
    "rize": _RICE,
    "naranca": _ORANGE,  # voce.agrumi
    "narance": _ORANGE,
    "mlijeko": _MILK,  # mlijeko.svjeze/trajno/bez_laktoze
    "mlijeka": _MILK,
}


def category_intent(query: str) -> CategoryIntent | None:
    return _INTENTS.get(" ".join(re.findall(r"[^\W_]+", fold_name(query))))
