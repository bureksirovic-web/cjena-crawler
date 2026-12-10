"""Product-name rules shared by v2 search and basket matching."""

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

MILK_FORMS = "mlijeko mlijeka mlijeku mlijekom mlije mlij"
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
_MILK_QUERY = re.compile(r"\b(?:" + MILK_FORMS.replace(" ", "|") + r")\b")


def is_milk_query(query: str) -> bool:
    return _MILK_QUERY.search(fold_name(query)) is not None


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


_TELEVISION = ListingRules(
    anchor="televizor",
    required_name=_word_pattern(r"televizor\w*"),
    excluded_name=_word_pattern(r"nosac\w*|daljinsk\w*|anten\w*|stalk\w*"),
)
_BICYCLE = ListingRules(
    anchor="bicikl",
    required_name=_word_pattern(r"bicikl(?:a|e|i|u|om)?"),
    excluded_name=_word_pattern(
        r"i bicikl|igrack\w*|figuric\w*|lutk\w*|mini|model|lego|"
        r"lokot\w*|brav\w*|zvon\w*|alat\w*|tool|pump\w*|"
        r"nosac\w*|drzac\w*|kacig\w*|svjetl\w*|botl\w*|"
        r"za bicikl\w*|stala[kc]\w*|torb\w*|sjedal\w*|guma|gume|lanac|lanci|dijel\w*"
    ),
)
_WIPER = ListingRules(
    anchor="brisac",
    required_name=(
        r"^(?=.*\b(?:brisac\w*|metlic\w*)\b)"
        r"(?=.*\b(?:auto|automobil\w*|vjetrobran\w*|bosch|aerotwin|vale[oa]|"
        r"\d{3}\s*mm|\d{2}\s*cm)\b)"
    ),
    excluded_name=_word_pattern(r"pod[au]?|ploc\w*|magnet\w*|home|spuzv\w*|krp\w*"),
)
_NOTEBOOK = ListingRules(
    anchor="bilj",
    required_name=r"\b(?:bilj\.(?![a-z])|biljeznic\w*|biljezn\.)",
)
_MISSION_RULES = {
    "televizor": _TELEVISION,
    "bicikl": _BICYCLE,
    "biljeznica": _NOTEBOOK,
    "sveska": _NOTEBOOK,
    "svjeska": _NOTEBOOK,
    "brisac za auto": _WIPER,
}


def listing_rules(query: str, *, basket: bool = False) -> ListingRules:
    # Normalize spacing and accents for alias lookup only. Other search terms
    # keep their existing matching semantics.
    term = " ".join(fold_name(query).split())
    if not basket and (mission := _MISSION_RULES.get(term)):
        return mission
    plant_term = _MILK_QUERY.sub("mlijeko", term)
    stem = _PLANT_MILK_STEMS.get(plant_term)
    if stem:
        plant = _ALL_PLANTS if plant_term == "biljno mlijeko" else stem
        return ListingRules(
            anchor=_PLANT_DRINK,
            required_name=rf"^(?=.*\b{_PLANT_DRINK}\b)(?=.*{_word_pattern(plant)})",
            excluded_name=_word_pattern(_NON_FOOD_NAME),
            excluded_category=_NON_FOOD_CATEGORY,
        )
    if term == "mlijeko" or (not basket and (is_milk_query(term) or term == "mljeko")):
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


# --------------------------------------------------------------------------
# RC2 (#265): versioned staple intent table. Common-name searches must rank
# the STAPLE above derived and unrelated products ("COKOLADA RIZA" below
# "RIŽA DUGOZRNATA"). The table is data (service/staple_intent.json), keyed
# by the folded query, and generalises the hard-coded tomato/mlijeko
# precedents in the v2 router into one data-driven ranking tier key:
#   tier 0  derived product (deny_name / deny_category match) — LAST, never
#           filtered out
#   tier 4  head noun at the START of the name (or a category match)
#   tier 3  query word(s) matched in the name
#   tier 2  name or category mention without the head signal
# The denylist mirrors the nightly-sweep SEARCH_ORACLE exc lists: patterns
# are word-START prefixes ("\bstem"), so "cokolad" does NOT match "cok."
# and "vlazn" does NOT match "vlazani". Patterns are regex/keyword data
# only — never UI prose. The same patterns run in SQL (with \b converted
# to \y) and in Python below, so the ranking tier and the fixtures agree.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class StapleIntent:
    """One staple query's intent: matching forms, head noun and denylist."""

    term: str
    forms: tuple[str, ...]
    head: str
    word_stems: dict[str, str]
    deny_name: str | None
    deny_category: str | None


def _load_staple_intents() -> dict[str, StapleIntent]:
    data = json.loads(
        Path(__file__).with_name("staple_intent.json").read_text(encoding="utf-8")
    )
    intents: dict[str, StapleIntent] = {}
    for term, entry in data["staples"].items():
        stems = dict(entry.get("word_stems") or {})
        words = term.split()
        if len(words) > 1:
            # Multi-word intents match per word; every word needs a stem
            # override (abbreviations like "TOAL PAP" or glued "MLJ.").
            missing = [word for word in words if word not in stems]
            if missing:
                raise ValueError(f"staple intent {term!r} lacks stems for {missing}")
        intents[term] = StapleIntent(
            term=term,
            forms=tuple(entry["forms"]),
            head=entry["head"],
            word_stems=stems,
            deny_name=entry.get("deny_name"),
            deny_category=entry.get("deny_category"),
        )
    return intents


_STAPLE_INTENTS = _load_staple_intents()
_STAPLE_INTENT_BY_FORM = {
    form: intent for intent in _STAPLE_INTENTS.values() for form in intent.forms
}


def staple_intent(query: str) -> StapleIntent | None:
    """The intent entry for a common-name staple query, or None.

    Lookup is on the folded query: the table key first, then any inflected
    form listed under an entry ("secera" -> šećer intent).
    """
    term = " ".join(fold_name(query).split())
    return _STAPLE_INTENTS.get(term) or _STAPLE_INTENT_BY_FORM.get(term)


def intent_word_patterns(intent: StapleIntent) -> list[str]:
    """One ``\\b``-anchored Python regex per query word of the intent.

    A word_stems override wins (it may widen matching to label abbreviations
    or brand names, e.g. "TOAL" for "toaletni"); otherwise the entry's
    inflected forms are the alternatives. Both branches are anchored on
    BOTH ends (``\\b ... \\b``), mirroring the ``\\mX\\M`` whole-word matching
    of :func:`search_relevance.word_patterns`: a stem must never prefix-match
    a longer word ("secer" must not match "ŠEĆERNA", "banana" must not match
    "BANANELLA"), or the intent would silently widen the lexical match set
    and reorder unrelated products.
    """
    words = intent.term.split()
    patterns = []
    for word in words:
        stem = intent.word_stems.get(word)
        if stem is not None:
            patterns.append(rf"\b(?:{stem})\b")
            continue
        if len(words) == 1:
            forms = "|".join(re.escape(form) for form in intent.forms)
            patterns.append(rf"\b(?:{forms})\b")
            continue
        raise ValueError(f"staple intent {intent.term!r} lacks a stem for {word!r}")
    return patterns


def intent_denied(intent: StapleIntent, name: str, category: str | None = None) -> bool:
    """True when the product is a DERIVED/related item, not the staple.

    Mirrors the SQL deny branches: deny_name matches the folded product
    name, deny_category the folded chain category. A denial demotes the
    product to the last ranking tier; it never removes it from results.
    """
    if intent.deny_name and re.search(intent.deny_name, fold_name(name)):
        return True
    if intent.deny_category and category:
        if re.search(intent.deny_category, fold_name(category)):
            return True
    return False


def intent_head_pattern(intent: StapleIntent) -> str:
    """The head-noun regex: a COMPLETE inflected word, never a stem prefix.

    Bare stems prefix-match unrelated labels ("secer" would match
    "ŠEĆERNA VUNA", "banan" -> "BANANELLA BOMBONI"), so the head is either
    the entry's stem override for the first query word (inflection- and
    brand-aware, e.g. "riz(?:a|e|i|u|om|ama)", "pelen\\w*|pampers|...") or
    the alternation of the entry's own forms. Callers must anchor a word
    boundary after the result (``\\y`` in SQL, ``\\b`` in Python) so a longer
    word never satisfies the head signal.
    """
    words = intent.term.split()
    stem = intent.word_stems.get(words[0])
    if stem is not None:
        return stem
    if len(words) == 1:
        return "|".join(re.escape(form) for form in intent.forms)
    # Multi-word intents without a stem override: the first word of each form.
    return "|".join(re.escape(form.split()[0]) for form in intent.forms)


def intent_head(intent: StapleIntent, name: str) -> bool:
    """True when the head noun starts the product name.

    A leading pack-size token ("1KG RIŽA ...", "50G BIG ...") is allowed
    before the head noun, mirroring the SQL head pattern.
    """
    folded = fold_name(name).lstrip()
    pattern = intent_head_pattern(intent)
    return re.match(rf"^(?:[0-9][^ ]* )?(?:{pattern})\b", folded) is not None


def intent_tier(intent: StapleIntent, name: str, category: str | None = None) -> int:
    """Pure relative-ordering mirror of the SQL tier CASE (4 > 3 > 2 > 1 > 0).

    Fixture-facing only: it omits the marker/composite exclusions applied
    in the router (those can only demote), so ``tier(staple) > tier(junk)``
    assertions are exact while absolute values are indicative.
    """
    if intent_denied(intent, name, category):
        return 0
    patterns = intent_word_patterns(intent)
    folded = fold_name(name)
    name_match = any(re.search(pattern, folded) for pattern in patterns)
    category_match = bool(category) and any(
        re.search(pattern, fold_name(category)) for pattern in patterns
    )
    if name_match:
        if category_match or intent_head(intent, name):
            return 4
        return 3
    if category_match:
        return 2
    return 1
