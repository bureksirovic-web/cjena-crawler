"""Whole-word patterns for public product search."""

import csv
import re
from collections import defaultdict
from pathlib import Path

from service.listing_queries import fold_name

# Explicit forms avoid turning arbitrary prefixes into Croatian stems.
_FORMS = (
    "mlijeko mlijeka mlijeku mlijekom mlije",
    "kruh kruha kruhu kruhom kruhovi",
    "jaje jaja jajeta jajetu jajima",
    "secer secera seceru secerom",
    "brasno brasna brasnu brasnom",
    "ulje ulja ulju uljem uljima",
    "rajcica rajcice rajcici rajcicu rajcicom rajcicama",
    "banana banane banani bananu bananom bananama",
    "piletina piletine piletini piletinu piletinom",
    "kava kave kavi kavu kavom kavama",
    "kikiriki kikirikija kikirikiju kikirikijem",
    "maslac maslaca maslacu maslacem",
)
_INFLECTIONS = {form: group.split() for group in _FORMS for form in group.split()}
_MEDICINE_FORMS = {"paracetamol": r"\mprct\."}
PEANUT_SWEETS = r"\m(?:jaffa|buttons|bombon\w*|cokolada|praline|keks\w*)\M|\mm&m\M"
MILK_SWEETS = r"\m(?:cokolada|cokol|cok|coksa|bombon\w*|keks\w*|praline)\M"


def _abbreviations() -> dict[str, list[str]]:
    result: dict[str, list[str]] = defaultdict(list)
    path = Path(__file__).resolve().parents[1] / "scripts" / "abbrev_hr.tsv"
    with path.open(encoding="utf-8") as source:
        for row in csv.DictReader(
            (line for line in source if not line.startswith("#")), delimiter="\t"
        ):
            token = fold_name(row["abbrev"])
            # "hr." is context-dependent in the display dictionary.
            if token != "hr.":
                result[fold_name(row["expansion"])].append(token)
    return dict(result)


_ABBREVIATIONS = _abbreviations()


def word_patterns(query: str) -> list[str]:
    """Build PostgreSQL regexes for plain words, preserving punctuation queries."""
    words = fold_name(query).split()
    if not words or not all(word.isalnum() for word in words):
        return []
    patterns = []
    for word in words:
        forms = _INFLECTIONS.get(word, [word])
        alternatives = [rf"\m{form}\M" for form in forms]
        for form in forms:
            alternatives.extend(
                rf"\m{re.escape(token)}" + ("" if token.endswith(".") else r"\M")
                for token in _ABBREVIATIONS.get(form, ())
            )
        if alias := _MEDICINE_FORMS.get(word):
            alternatives.append(alias)
        patterns.append("(?:" + "|".join(alternatives) + ")")
    return patterns


def is_medicine_query(query: str) -> bool:
    return any(
        word in _MEDICINE_FORMS for word in re.findall(r"[^\W_]+", fold_name(query))
    )


def is_milk_query(query: str) -> bool:
    """True for any inflected form of the milk group (cjena-hr#218).

    The milk exclusions must fire for "mlijeka"/"mlijeku"/... too, not
    only the exact base form, or chocolate/cosmetic labels tie with real
    milk and can outrank it."""
    milk_forms = set(_INFLECTIONS["mlijeko"])
    return any(word in milk_forms for word in re.findall(r"[^\W_]+", fold_name(query)))


# "mas." and undotted "masl" are ambiguous outside the peanut-butter phrase.
_PEANUT, _BUTTER = word_patterns("kikiriki maslac")
_BUTTER = rf"(?:{_BUTTER}|\mmas\.|\mmasl\M)"
# Local priced listings also use "namaz od kikirikija" and "peanut butter".
# The retailer typo "kikriki" qualifies only in the spread phrase.
_PEANUT_SPREAD = rf"\mnamaz\M[[:space:]]+(?:od[[:space:]]+)?(?:{_PEANUT}|\mkikriki\M)"
PEANUT_BUTTER = (
    rf"(?:{_PEANUT}[[:space:].-]*{_BUTTER}|"
    rf"{_BUTTER}[[:space:].-]*(?:od[[:space:]]+)?{_PEANUT}|"
    rf"{_PEANUT_SPREAD}|\mpeanut[[:space:]]+butter\M)"
)
