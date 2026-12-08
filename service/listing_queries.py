"""Product-name rules shared by v2 search and basket matching."""

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

_PLANT_DRINK = "napitak"
_NON_FOOD_CATEGORY = (
    r"\b(?:ne\s*hrana|neprehramben\w*|non[ -]?food|kemija|higijen\w*|kozmetik\w*|"
    r"deterdzent\w*|ciscenj\w*|drogerij\w*)\b"
)
_NON_FOOD_NAME = (
    r"abraziv\w*|kozmetic\w*|ciscenj\w*|tusiranj\w*|suncanj\w*|"
    r"tijel\w*|skidanje sminke|tekuci sapun"
)
_INGREDIENTS = {
    "gljive": r"gljiv\w*|sampinjon\w*|bukovac|bukovac[ei]|bukovaca",
    "leca": r"lec(?:a|e|u|i|om)?",
}
_COMPOSITES = (
    r"\b(?:pizz\w*|ju(?:ha|he|hu|hom)|uma(?:k|ci|ka|ke|kom)|ri[sz]ot\w*|"
    r"cips\w*|tjest\w*|tj|keks\w*|bruschett\w*|dod(?:atak|\.\s*jel\w*))\b"
)


def fold_name(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c)).replace(
        "đ", "d"
    )


_PLANT_MILK_STEMS = {
    fold_name(query): stem
    for query, stem in json.loads(
        Path(__file__).with_name("plant_milk_synonyms.json").read_text(encoding="utf-8")
    ).items()
}
_ALL_PLANTS = "|".join(_PLANT_MILK_STEMS.values())


def _word_pattern(pattern: str) -> str:
    return rf"\b(?:{pattern})\b"


@dataclass(frozen=True)
class ListingRules:
    anchor: str | None = None
    required_name: str | None = None
    excluded_name: str | None = None
    excluded_category: str | None = None
    prefer_head: bool = False

    def accepts(self, name: str, category: str | None) -> bool:
        folded = fold_name(name)
        return (
            (
                self.required_name is None
                or re.search(self.required_name, folded) is not None
            )
            and (
                self.excluded_name is None
                or re.search(self.excluded_name, folded) is None
            )
            and (
                self.excluded_category is None
                or re.search(self.excluded_category, fold_name(category or "")) is None
            )
        )

    def head_rank(self, name: str, category: str | None) -> int:
        if self.required_name is None or not self.prefer_head:
            return 0
        head = re.match(r"^\W*" + self.required_name, fold_name(name))
        category_match = re.search(self.required_name, fold_name(category or ""))
        return 0 if head or category_match else 1


def listing_rules(query: str, *, basket: bool = False) -> ListingRules:
    # Normalize spacing and accents for alias lookup only. Other search terms
    # keep their existing matching semantics.
    term = " ".join(fold_name(query).split())
    stem = _PLANT_MILK_STEMS.get(term)
    if stem:
        plant = _ALL_PLANTS if term == "biljno mlijeko" else stem
        return ListingRules(
            anchor=_PLANT_DRINK,
            required_name=rf"^(?=.*\b{_PLANT_DRINK}\b)(?=.*{_word_pattern(plant)})",
            excluded_name=_word_pattern(_NON_FOOD_NAME),
            excluded_category=_NON_FOOD_CATEGORY,
        )
    if term == "mlijeko":
        return ListingRules(
            excluded_name=_word_pattern(
                rf"{_ALL_PLANTS}|napit(?:ak|ka|ci)|vegansk\w*|{_NON_FOOD_NAME}"
            ),
            excluded_category=_NON_FOOD_CATEGORY,
        )
    if basket and (ingredient := _INGREDIENTS.get(term)):
        head = _word_pattern(ingredient)
        return ListingRules(
            required_name=head,
            excluded_name=_COMPOSITES,
            excluded_category=f"{_NON_FOOD_CATEGORY}|{_COMPOSITES}",
            prefer_head=True,
        )
    return ListingRules()
