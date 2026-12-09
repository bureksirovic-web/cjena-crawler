"""Whole-word patterns for public product search."""

import csv
import logging
import re
from collections import defaultdict
from pathlib import Path

from service.listing_queries import MILK_FORMS, fold_name

# Explicit forms avoid turning arbitrary prefixes into Croatian stems.
_FORMS = (
    MILK_FORMS,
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
# A dose can be glued to the drug name. Alphabetic compounds remain excluded.
_PARACETAMOL = "paracetamol"
PARACETAMOL_PATTERN = r"(?:\mparacetamol(?:\M|[0-9])|\mprct\.)"
_PARACETAMOL_TYPOS = {
    _PARACETAMOL[:i] + _PARACETAMOL[i + 1 :] for i in range(len(_PARACETAMOL))
}
PEANUT_SWEETS = r"\m(?:jaffa|buttons|bombon\w*|cokolada|praline|keks\w*)\M|\mm&m\M"
MILK_SWEETS = r"\m(?:cokolada|cokol|cok|coksa|bombon\w*|keks\w*|praline)\M"


def _abbreviations() -> dict[str, list[str]]:
    result: dict[str, list[str]] = defaultdict(list)
    path = Path(__file__).resolve().parents[1] / "scripts" / "abbrev_hr.tsv"
    try:
        source = path.open(encoding="utf-8")
    except FileNotFoundError:
        logging.getLogger(__name__).warning(
            "Search abbreviations unavailable: %s", path
        )
        return {}
    with source:
        for row in csv.DictReader(
            (line for line in source if not line.startswith("#")), delimiter="\t"
        ):
            token = fold_name(row["abbrev"])
            # "hr." is context-dependent in the display dictionary.
            if token != "hr.":
                result[fold_name(row["expansion"])].append(token)
    return dict(result)


_ABBREVIATIONS = _abbreviations()


def word_patterns(query: str, *, expand_abbreviations: bool = False) -> list[str]:
    """Build PostgreSQL regexes for plain words, preserving punctuation queries."""
    words = fold_name(query).split()
    if not words or not all(word.isalnum() for word in words):
        return []
    patterns = []
    for word in words:
        forms = _INFLECTIONS.get(word, [word])
        alternatives = [rf"\m{form}\M" for form in forms]
        if word == _PARACETAMOL:
            patterns.append(PARACETAMOL_PATTERN)
            continue
        if expand_abbreviations:
            for form in forms:
                alternatives.extend(
                    rf"\m{re.escape(token)}" + ("" if token.endswith(".") else r"\M")
                    for token in _ABBREVIATIONS.get(form, ())
                )
        patterns.append("(?:" + "|".join(alternatives) + ")")
    return patterns


def is_medicine_query(query: str) -> bool:
    return _PARACETAMOL in re.findall(r"[^\W_]+", fold_name(query))


def needs_medicine_fuzzy_filter(query: str) -> bool:
    words = re.findall(r"[^\W_]+", fold_name(query))
    return any(word == _PARACETAMOL or word in _PARACETAMOL_TYPOS for word in words)


def is_plain_butter_query(query: str) -> bool:
    return fold_name(query).strip() in _INFLECTIONS["maslac"]


# "mas." and undotted "masl" are ambiguous outside the peanut-butter phrase.
_PEANUT, _BUTTER = word_patterns("kikiriki maslac", expand_abbreviations=True)
_BUTTER = rf"(?:{_BUTTER}|\mmas\.|\mmasl\M)"
# Local priced listings also use "namaz od kikirikija" and "peanut butter".
# The retailer typo "kikriki" qualifies only in the spread phrase.
_PEANUT_SPREAD = rf"\mnamaz\M[[:space:]]+(?:od[[:space:]]+)?(?:{_PEANUT}|\mkikriki\M)"
PEANUT_BUTTER = (
    rf"(?:{_PEANUT}[[:space:].-]*{_BUTTER}|"
    rf"{_BUTTER}[[:space:].-]*(?:od[[:space:]]+)?{_PEANUT}|"
    rf"{_PEANUT_SPREAD}|\mpeanut[[:space:]]+butter\M)"
)
