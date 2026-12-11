"""Deterministic product category proposals for catalogue enrichment."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

_FOOD = frozenset(
    {
        "hrana",
        "pice",
        "bezalkoholna pica",
        "pakirana hrana i pice",
        "svjezi odjeli",
        "hladeno i smrznuto",
    }
)
_NON_FOOD = frozenset(
    {
        "kozmetika",
        "sredstva za ciscenje",
        "proizvodi za kucanstvo",
        "toaletne potrepstine",
        "neprehrana",
        "kucne potrepstine",
        "ambalaza",
    }
)
_WEAK = frozenset({"voce_povrce", "meso"})

# These complete words have unrelated compounds in grocery names. For
# example, FINISHLINE is an automotive brand and ŠEĆERAC is sweetcorn.
_EXACT = frozenset(
    {"finish", "secer", "bombon", "monster", "vegeta", "salama", "nektar"}
)

# Product types that outrank ingredient and flavour matches. Keep the markers
# specific enough to identify a type without retailer category information.
_HEADS = {
    "pice.voda": ("voda", "jana vitamin"),
    "pice.energetska": ("iso sport", "izotonik", "izotonicko pice", "hidra iso"),
    "pice.sok": ("sok", "nektar"),
    "pice.gazirano": ("gazirano pice", "gazirani sok", "tonic water"),
    "pice.ledeni_caj": ("ledeni caj", "led caj", "ice tea"),
    "sl.keksi": (
        "keks",
        "keksi",
        "vafli",
        "vafel",
        "medenjak",
        "medenjaci",
        "brownie",
        "stapici s punjenjem",
        "kinder happy hippo",
    ),
    "sl.cips": ("kokice", "cips", "krekeri", "crackers"),
    "sl.bomboni": ("bombon", "bomboni"),
    "dj.hrana": ("nutrino vocni pire", "bebimil"),
    "tj.zitarice": ("zitne kuglice", "kuglice zitne"),
    "sir.svjezi": ("svjezi krem sir", "krem sir"),
    "sir.meki": ("topljeni sir", "sir topljeni"),
    "kefir": ("kefir", "acidofilno mlijeko"),
    "mlijeko.bez_laktoze": ("mlijeko bez laktoze", "lactose free mlijeko"),
    "mlijeko.trajno": ("trajno mlijeko", "mlijeko trajno", "uht mlijeko"),
    "voce.suho": ("suha brusnica", "brusnica suha", "susena brusnica"),
    "kon.povrce": ("krastavci del past", "kukuruz secerac"),
    "smr.krumpir": ("pommes frites", "pomfrit"),
    "zac.zacini": ("vegeta",),
    "suho.salama": ("salama", "budola"),
    "kuc.ostalo": ("spuzva za aranziranje cvijeca",),
    "ostalo.igracke": ("lego",),
    "ljub.psi": ("za pse", "pedigree", "dog food", "tomi dog"),
    "ljub.macke": ("za macke", "whiskas", "felix", "cat food", "cat adult"),
}

# An ingredient or brand alone can match these taxa in a prepared product.
_VETOES = {
    "riba.konzerva": ("sendvic",),
    "zac.pecenje": ("proteinski puding", "puding proteinski"),
    "voce.banane": ("vuse",),
}


def fold(text: str) -> str:
    """Fold Croatian spelling and split punctuation, keeping decimals intact."""
    text = unicodedata.normalize("NFKD", text.casefold().replace("đ", "d"))
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = re.sub(r"(?<=[0-9]),(?=[0-9])", ".", text)
    return " ".join(re.findall(r"[0-9]+\.[0-9]+|[a-z0-9]+|&", text))


def _pattern(phrase: str, *, prefixes: bool) -> re.Pattern[str]:
    tokens = phrase.split()
    last = tokens[-1]
    # Only the final token may be a stem. Interior tokens must be whole.
    stem = prefixes and len(last) > 4 and last.isalpha() and last not in _EXACT
    end = "" if stem else r"(?= |$)"
    return re.compile(r"(?:^| )" + re.escape(phrase) + end)


def _patterns(
    phrases: Iterable[str], *, prefixes: bool = True
) -> tuple[tuple[int, re.Pattern[str]], ...]:
    return tuple(
        (len(phrase), _pattern(phrase, prefixes=prefixes))
        for phrase in sorted({fold(raw) for raw in phrases} - {""})
    )


@dataclass(frozen=True)
class _Rule:
    leaf_id: str
    non_food: bool
    weak: bool
    pet: bool
    includes: tuple[tuple[int, re.Pattern[str]], ...]
    excludes: tuple[tuple[int, re.Pattern[str]], ...]
    heads: tuple[tuple[int, re.Pattern[str]], ...]


class CategoryClassifier:
    """Compile the CAT-1 taxonomy once and classify many names."""

    def __init__(
        self,
        leaves: Iterable[Mapping],
        lemmatize: Callable[[str], str] | None = None,
    ):
        self._lemmatize = lemmatize
        self._rules = tuple(
            _Rule(
                leaf_id=leaf["id"],
                non_food="non_food" in leaf.get("flags", ()),
                weak=leaf["parent"] in _WEAK,
                pet=leaf["parent"] == "ljubimci",
                includes=_patterns(leaf["inc"]),
                excludes=_patterns(
                    (*leaf.get("exc", ()), *_VETOES.get(leaf["id"], ()))
                ),
                heads=_patterns(_HEADS.get(leaf["id"], ()), prefixes=False),
            )
            for leaf in leaves
            if leaf["inc"]
        )

    @staticmethod
    def _best(rules: Iterable[_Rule], text: str, original: str) -> _Rule | None:
        best = None
        best_score = (False, 0, False, 0)
        for rule in rules:
            head = max((size for size, rx in rule.heads if rx.search(text)), default=0)
            match = max(
                (size for size, rx in rule.includes if rx.search(text)), default=0
            )
            if not (head or match):
                continue
            if any(rx.search(text) or rx.search(original) for _, rx in rule.excludes):
                continue
            score = (rule.pet, head, not rule.weak, max(head, match))
            if score > best_score:
                best, best_score = rule, score
            elif score == best_score:
                best = None
        return best

    def classify(
        self, name: str, retailer_categories: Iterable[str] = ()
    ) -> str | None:
        """Return a leaf ID, or abstain when no admissible rule matches."""
        text = fold(name)
        if not text:
            return None
        categories = {fold(category) for category in retailer_categories}
        food, non_food = bool(categories & _FOOD), bool(categories & _NON_FOOD)
        # Mixed signals allow either type. A one-sided signal vetoes the other.
        rules = tuple(
            rule
            for rule in self._rules
            if (not food or non_food or not rule.non_food)
            and (not non_food or food or rule.non_food)
        )
        best = self._best(rules, text, text)
        if self._lemmatize is not None and (best is None or best.weak):
            lemmas = fold(self._lemmatize(name))
            if lemmas and lemmas != text:
                lemma_match = self._best(rules, lemmas, text)
                if lemma_match is not None and (best is None or not lemma_match.weak):
                    best = lemma_match
        return best.leaf_id if best is not None else None
