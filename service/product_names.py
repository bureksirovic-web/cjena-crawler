"""Canonical display-name core for cjena-crawler#268 (root cause RC7, part 1).

Pure functions only — no database, no network, no clock. Later epic parts
wire this into the API/service layer (migration 889 backfill, API fields);
part 1 pins the normalization contract itself so the wiring cannot drift.

Contract (epic #268 fix design, part-1 slice):

* one canonical display name per EAN, chosen as the BEST SOURCE NAME across
  chains: the most complete and readable listing wins, with mixed case and
  Croatian accents preserved (:func:`canonical_display_name`);
* retailer abbreviations are expanded from the reviewed dictionary
  ``scripts/abbrev_hr.tsv`` — shared with RC2 (#265), whose search loader
  reads the same file (:func:`load_abbreviations`,
  :func:`expand_abbreviations`);
* the brand is fixed per EAN, never per listing, so a card and its detail
  page can read the same record (cjena-hr#1238) (:func:`fixed_brand`);
* an all-zero or invalid-checksum EAN is "not a product" (cjena-hr#1229)
  (:func:`is_product_ean`).

Known part-1 boundaries (deliberately NOT here yet):

* size is stripped from the name only when the RC3 canonical pack supplies
  it — until then the pack token stays inside the canonical name (the #889
  backfill script strips it for the DB column; that path is unchanged);
* no API field, no variant key, no DB write — those are later parts of the
  epic and must not be guessed here.

No machine translation and no Qwen for Croatian text (epic rule): every
expansion below is a reviewed dictionary row traceable to a real register
string (the TSV keeps one per row).
"""

from __future__ import annotations

import csv
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from common.barcodes import is_all_zero_barcode, is_valid_ean

#: Brand values that mean "no brand" (same set as the #889 backfill script).
_MISSING_BRANDS = frozenset({"", "-", "no brand", "nema brend"})

#: Raw-name upper-case ratio at/above which a name is a register shell
#: (same threshold as the nightly ``name_metric.py``: mostly upper case).
_RAW_UPPER_RATIO = 0.7


@dataclass(frozen=True)
class NameSource:
    """One chain listing of one product: raw name, brand, chain code."""

    name: str | None
    brand: str | None
    chain: str | None


@dataclass(frozen=True)
class CanonicalName:
    """The canonical identity fixed for one EAN (part-1 slice of #268).

    ``name`` is None when no source supplied a usable name; ``brand`` is
    fixed per EAN across ALL sources (cjena-hr#1238), not per winning
    listing; ``source_chain`` is the chain the winning name came from.
    """

    name: str | None
    brand: str | None
    source_chain: str | None


def load_abbreviations(path: Path) -> dict[str, str]:
    """Read the reviewed abbreviation dictionary (shared with RC2, #265).

    Same TSV, same rules as ``scripts.product_display_names.load_abbreviations``:
    ``#`` comment lines, an ``abbrev / expansion / example`` header, tokens
    casefolded and NFC-normalised, empty or duplicate tokens rejected. Keeping
    the two readers in lockstep is what makes the dictionary genuinely shared.
    """
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.reader(
            (line for line in source if not line.startswith("#")), delimiter="\t"
        )
        if next(reader, None) != ["abbrev", "expansion", "example"]:
            raise ValueError(f"{path}: expected abbrev, expansion and example columns")
        abbreviations: dict[str, str] = {}
        for token, expansion, _ in reader:
            token = unicodedata.normalize("NFC", token.strip()).casefold()
            expansion = unicodedata.normalize("NFC", expansion.strip())
            if not token or not expansion or token in abbreviations:
                raise ValueError(f"{path}: empty or duplicate abbreviation {token!r}")
            abbreviations[token] = expansion
        return abbreviations


def _expansion_pattern(abbreviations: dict[str, str]) -> re.Pattern[str]:
    """One regex matching any dictionary token (longest token first).

    Dotted tokens keep their dot in the pattern (the dot is itself a
    boundary); undotted tokens need ``(?![\\w])`` so ``mlj`` never fires
    inside ``mljevena`` or ``MLJEV.``.
    """
    alternatives = [
        re.escape(token) + ("" if token.endswith(".") else r"(?!\w)")
        for token in sorted(abbreviations, key=lambda token: (-len(token), token))
    ]
    if not alternatives:
        return re.compile(r"(?!)")
    return re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")", re.IGNORECASE)


def expand_abbreviations(text: str, abbreviations: dict[str, str]) -> str:
    """Expand known abbreviation tokens in ``text``; leave the rest alone.

    Expansions are inserted as the dictionary's lower-case base form — the
    casing pass in :func:`canonical_display_name` decides final case. Unknown
    dotted tokens are kept verbatim: honest degradation, never a guess.
    """
    text = unicodedata.normalize("NFC", text)
    pattern = _expansion_pattern(abbreviations)
    return pattern.sub(lambda match: f" {abbreviations[match[0].casefold()]} ", text)


def _clean_brand(brand: str | None) -> str | None:
    """NFC + whitespace-collapse a brand; None/placeholder brands → None."""
    if brand is None:
        return None
    cleaned = " ".join(unicodedata.normalize("NFC", brand).split())
    if cleaned.casefold() in _MISSING_BRANDS:
        return None
    return cleaned


def fixed_brand(sources: list[NameSource]) -> str | None:
    """The ONE brand for this EAN, fixed across all its listings (#1238).

    Deterministic and input-order independent: the lowest ``(casefold, raw)``
    real brand wins, so every caller and every re-run computes the same brand
    no matter which chain crawled last. Placeholder brands (``-``, ``No
    Brand``, ``nema brend``) never fix anything.
    """
    candidates = sorted(
        (brand for brand in (_clean_brand(s.brand) for s in sources) if brand),
        key=lambda brand: (brand.casefold(), brand),
    )
    return candidates[0] if candidates else None


def is_product_ean(ean: str | None) -> bool:
    """Whether ``ean`` names a real product (epic point 4, cjena-hr#1229).

    The all-zero sample slot and any code whose GS1 check digit does not
    validate are "not a product": they may never receive a canonical display
    name, brand or variant key. Synthetic ``chain:product_id`` codes and
    empty values are not products either.
    """
    if not ean or is_all_zero_barcode(ean):
        return False
    return is_valid_ean(ean)


_DOTTED = re.compile(r"(?<!\w)[^\W\d_]{2,12}\.")
_WORD = re.compile(r"[^\W_]+")


def _normalise_source_name(
    raw_name: str,
    brands_to_strip: tuple[str | None, ...],
    abbreviations: dict[str, str],
) -> str:
    """Expand, de-brand and case one source name into its canonical shell.

    Every brand that must not travel inside the canonical name is stripped
    here: the EAN's fixed brand AND this listing's own brand (Luna FIX 1 on
    PR #271 — a listing carrying a different brand must not leak that brand
    into the name while the result reports another one). The brands stay on
    the result record only.

    Casing decision is taken on the RAW name (before expansion changes the
    letter statistics): a mostly-upper-case register shell is degraded to
    sentence case with lower-cased words (numeric/model tokens keep their
    shape), while a mixed-case listing keeps the casing and accents its
    chain supplied — only the first letter is capitalised. Accents are never
    stripped (NFC only); no translation, no transliteration.
    """
    raw_letters = [ch for ch in raw_name if ch.isalpha()]
    raw_upper_ratio = (
        sum(ch.isupper() for ch in raw_letters) / len(raw_letters)
        if raw_letters
        else 0.0
    )
    name = expand_abbreviations(raw_name, abbreviations)
    for brand in brands_to_strip:
        if not brand:
            continue
        brand_pattern = r"(?<!\w)" + re.escape(brand).replace(r"\ ", r"\s+") + r"(?!\w)"
        name = re.sub(brand_pattern, " ", name, flags=re.IGNORECASE)
    name = " ".join(name.split()).strip(" ,.;:_/–-*")
    if not name:
        return ""
    if raw_upper_ratio >= _RAW_UPPER_RATIO:
        # Register shell: lower-case the words, keep numeric tokens intact.
        name = _WORD.sub(
            lambda match: match[0]
            if any(char.isdigit() for char in match[0])
            else match[0].lower(),
            name,
        )
    return name[:1].upper() + name[1:]


def _score_name(
    name: str, source_brand: str | None, chain: str | None
) -> tuple[int, int, int, int, str, str]:
    """Ranking key for one candidate — higher is better, total order.

    Mirrors the #889 backfill scoring: fewer leftover dotted tokens, more
    distinct words (completeness), then whether THIS listing supplied a
    brand of its own (a brand-less all-caps shell never outranks a readable
    branded listing), then length; the name and chain strings break every
    remaining tie so the winner is a pure function of the input set, never
    of its order.
    """
    return (
        -len(_DOTTED.findall(name)),
        len(set(_WORD.findall(name.casefold()))),
        1 if source_brand else 0,
        len(name),
        name,
        chain or "",
    )


def canonical_display_name(
    sources: list[NameSource], abbreviations: dict[str, str]
) -> CanonicalName:
    """Pick the best source name for one EAN and fix its brand (#268 part 1).

    Every listing of the EAN is a :class:`NameSource`; the most complete and
    readable one wins (see :func:`_score_name`). The EAN's fixed brand AND
    each listing's own brand are stripped out of the names (Luna FIX 1 on
    PR #271: no listing may leak a brand into the canonical name that is
    not the fixed one) — the brands stay on the result record only, fixed
    across ALL sources (cjena-hr#1238). Deterministic: reversing the input
    never changes the result. Sources without a name can still fix the
    brand.
    """
    brand = fixed_brand(sources)
    best: tuple[tuple[int, int, int, int, str, str], str, str | None] | None = None
    for source in sources:
        if not source.name or not source.name.strip():
            continue
        own_brand = _clean_brand(source.brand)
        brands_to_strip = (brand, own_brand) if own_brand != brand else (brand,)
        name = _normalise_source_name(source.name, brands_to_strip, abbreviations)
        if not name:
            continue
        score = _score_name(name, own_brand, source.chain)
        if best is None or score > best[0]:
            best = (score, name, source.chain)
    if best is None:
        return CanonicalName(name=None, brand=brand, source_chain=None)
    return CanonicalName(name=best[1], brand=brand, source_chain=best[2])
