"""Whole-word patterns for public product search."""

import csv
import logging
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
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
    # Issue #277: riža had no inflection group, so "rižom/riže" listings
    # only entered via another chain's "RIŽA" spelling of the same product.
    "riza rize rizi rizu rizom rizin",
    "banana banane banani bananu bananom bananama",
    "piletina piletine piletini piletinu piletinom",
    "kecap kecapa kecapu kecapom",
    # Issue #354: skyr is an invariant loanword; the group exists so the
    # word resolves as a staple intent in the staple tables below.
    "skyr",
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
MILK_SWEETS = r"\m(?:cokol\w*|cok|coksa|vafel\w*|bombon\w*|keks\w*|praline)\M"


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

# Issue #279 (RC2-T3a): abbreviated multiword recall. "paprika mljevena"
# listings write the second word as "MLJ.", "MLJEV." or joined after a
# known qualifier stem ("SLATKAMLJ." = slatka + mlj.), where the anchored
# `\mmlj\.` cannot match. The joined stem stays word-start anchored to the
# qualifier (slatk\w*) and keeps the dot requirement, so unrelated "mlj"
# labels (DIMLJ., ŽEMLJ., JUBILARNAMLJ., MLJEKARA) stay negative (Luna
# review on 409ebc0; design §6: test the negative).
#
# Coverage of the three sweep miss-names (each alternative maps to the forms
# it matches; verified against the 20261210 sweep + test_279_*):
#   \mmljev\w*  -> MLJEV.SLAT, MLJEVENI, MLJEV. (word-initial "mljev")
#   \mmlj\.     -> MLJ.25, MLJ. (word-initial bare abbreviation, dot kept)
#   \mslatk\w*mlj\. -> SLATKAMLJ. (joined after the slatka qualifier)
_WORD_STEMS = {
    "mljevena": (r"\mmljev\w*", r"\mmlj\.", r"\mslatk\w*mlj\."),
}


def word_patterns(
    query: str,
    *,
    expand_abbreviations: bool = False,
    lemma_lookup: Mapping[str, Sequence[str]] | None = None,
) -> list[str]:
    """Build PostgreSQL regexes for plain words, preserving punctuation queries.

    ``lemma_lookup`` (#314) is the optional surface->lemma-list map the
    query path caches from ``public.query_lemma_lookup``. When provided, a
    query word that resolves to lemmas the reviewed inflection groups do
    not already carry gains each of those lemmas as an extra alternative,
    so an inflected query form ("jogurta", "piva") also matches the
    base-form listings ("JOGURT", "PIVO"). A surface may carry MULTIPLE
    lemmas (Luna review FIX round 8, PR #396): every one of them is
    expanded, so a query for the second lemma of a shared surface is not
    lost. ``None`` keeps the pre-#314 behaviour byte-identical.
    """
    words = fold_name(query).split()
    if not words or not all(word.isalnum() for word in words):
        return []
    patterns = []
    for word in words:
        forms = _INFLECTIONS.get(word, [word])
        if lemma_lookup:
            for lemma in lemma_lookup.get(word, ()):
                if lemma not in forms:
                    forms = [*forms, lemma]
        alternatives = [rf"\m{form}\M" for form in forms]
        # Issue #279: stems widen recall for abbreviated/joined labels.
        alternatives.extend(_WORD_STEMS.get(word, ()))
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


# Catalog terms describe product classes, preparations and common label
# abbreviations. Keep these scoped to the corresponding single-noun intent.
_STAPLE_COMPOSITES = {
    "jaje": (r"\m(?:majonez\w*|majo|cokolad\w*|tijest\w*|tjestenin\w*|rezac|drzac)\M"),
    "kava": (
        r"\m(?:tort|kolac|liker|jogurt|bombon|cokol|keks|napit|mlijek|frappe|"
        r"cappuccino|kapucino|latte)\w*"
        r"|\m(?:bijela[[:space:]]+kava|espresso[[:space:]]+[0-9]+[[:space:]]*ml)\M"
        r"|\m[23][[:space:]]*(?:u|in)[[:space:]]*1\M"
    ),
    "ulje": (
        r"\m(?:tun(?:j|[aeiu])|sardin|srdel|sapun|mirisn|motor|atf|cbd|kozmet|masaz|sprej)\w*"
        r"|\m(?:ocat|preljev\w*|chain|lanac|2t)\M|\msap\."
        r"|\mza[[:space:]]+(?:usne|kosu|tijelo|dvotaktne)\M"
    ),
    "mlijeko": (
        r"\m(?:des\.|desert\w*|cokol\w*|kav[aeiou]\w*|puding\w*|namaz\w*|"
        r"kasica\w*|vafel\w*|body|maska|krema|u[[:space:]]+prahu)"
    ),
    # Issue #227: pet food, snack flavours and wet wipes must not outrank the
    # plain staple. Markers are stem-based and query-scoped by the staple gate.
    "piletina": (
        r"\m(?:hrana[[:space:]]+za|poslastica|pasteta|pastic\w*|ljubim\w*|"
        r"sheba|friskies|felix|dreamies|pedigr\w*|whisk\w*|wisk\w*|kitek\w*|"
        r"dorty|dotty|loki|simba|purina|chappi\w*|rima|wise|proof|voli|hobby|"
        r"macj\w*|mack\w*|za[[:space:]]+ps\w*|cat|dog|"
        r"cips\w*|chip\w*|flip\w*|clip\w*)\M"
    ),
    "kecap": r"\m(?:cips\w*|chip\w*|flip\w*|clip\w*|grickalic\w*)\M",
    "toaletni papir": r"\m(?:vlazn\w*|maramic\w*|drzac\w*|sapun\w*)\M",
    # Issue #277 (RC2-T2): vanilla/rum sugar sachets, chocolate/cracker/
    # milk-rice preparations and banana-flavour products are derived from
    # the plain staple and tie with 1 kg packs on tier, then win on price.
    # Demote only, never filter: a deliberate "vanilin šećer" query must
    # still return vanilin šećer first. "u prahu" and "smeđi" stay plain.
    "secer": (
        r"\m(?:vanil\w*|rum\w*|bombon\w*|sladil\w*|napit\w*|keks\w*|"
        r"cokolad\w*|sok\w*)\M"
        r"|\mu[[:space:]]+prahu[[:space:]]+za\M"
    ),
    "riza": (
        r"\m(?:cokolad\w*|kreker\w*|galet\w*|krispi\w*|pahulj\w*|napit\w*|"
        r"puding\w*|cips\w*|kolac\w*)\M"
        r"|\mna[[:space:]]+mlije\w*\M"
    ),
    "banana": (
        r"\m(?:cokolad\w*|desert\w*|banank\w*|kiflic\w*|sok\w*|napit\w*|"
        r"jogurt\w*|cips\w*|kasic\w*|keks\w*|smoothie\w*|puding\w*)\M"
    ),
    # Issue #354 (RC2-T2d): the #354 sweep returned fruit (borovnica),
    # blueberry cleaner, nectar and tea for skyr-adjacent queries. These
    # derived classes demote below plain skyr; demote only, never filter.
    "skyr": (
        r"\m(?:borovnic\w*|blueberr\w*|voce|sredstv\w*|cistac\w*|nektar\w*|"
        r"sok\w*|caj\w*)\M"
    ),
}
_STAPLE_QUALIFIERS = {
    "ulje": (
        r"\m(?:sunc\w*|sunc\.|maslin\w*|biljn\w*|bucin\w*|repicin\w*|"
        r"salatn\w*|jestiv\w*|przenje)\M"
    ),
    "mlijeko": r"\m(?:uht|trajno|svjeze|punomasno|za[[:space:]]+djecu)\M|[0-9][[:space:]]*%",
    # Issue #277: plain variants of the new staples keep the head tier;
    # "šećer u prahu" and "smeđi šećer" stay relevant (design §7).
    "secer": r"\m(?:bijel\w*|crven\w*|trsk\w*|smedi\w*|krist\w*|prahu)\M",
    "riza": r"\m(?:basmati|dugo|zrno|jasmin|rio|integral\w*)\M",
}


def staple_head_intent(query: str) -> bool:
    """True when a MULTI-WORD query leads with a staple noun plus a
    secondary CONTENT word.

    Issue #354: "skyr borovnica" folds to a two-word query that never hits
    the single-noun staple gate (staple_name_patterns), so the head noun
    gets no protection: the cheaper secondary word's products (borovnica)
    outrank plain skyr. The v2 tier logic uses this flag to keep the head
    word's own listings as candidates and above secondary-word-only
    matches. Demote-only design: the flag never filters, it only re-tiers.

    Pack-size/quantity modifiers ("mlijeko 1 l") do NOT qualify: plain
    staple names already contain the full phrase, so the LIKE substring
    path matches them without widening, and widening there let derived
    milk products (DES.MLIJEKO) in as candidates.
    """
    words = fold_name(query).split()
    if len(words) < 2:
        return False
    staple = _INFLECTIONS.get(words[0], [words[0]])[0]
    if staple not in _STAPLE_COMPOSITES:
        return False
    return any(word.isalpha() and len(word) >= 3 for word in words[1:])


def staple_name_patterns(query: str) -> tuple[str, str | None] | None:
    """Return composite and optional qualifier signals for a staple noun."""
    word = fold_name(query)
    staple = _INFLECTIONS.get(word, [word])[0]
    other = _STAPLE_COMPOSITES.get(staple)
    if other is None:
        return None
    ingredient = (
        r"\m(?:u|s|sa|od|bez)\M[[:space:].-]+(?:[[:alpha:]]+[[:space:].-]+){0,2}"
        + word_patterns(query)[0]
    )
    return f"(?:{ingredient}|{other})", _STAPLE_QUALIFIERS.get(staple)
