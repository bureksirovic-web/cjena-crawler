"""CAT-8 (issue #410): group /v2/search cards by (leaf, brand, variant) with
pack sizes as chips.

Completes hr#1303. The grouping is a PRESENTATION view over the assembled
``/v2/search`` ``products`` rows. ``products`` is the authoritative pick list
and is never mutated here; ``groups`` is additive so the web's existing
consumer (and every existing test) keeps working unchanged.

Pack-unit contract (PR #397):
- rule 4 — unit families never mix: kg/l/kom rows never group together, and
  wholesale (GASTRO) rows sort into the wholesale group, never into retail
  cards; ground coffee, beans and ready-to-drink sit on different taxonomy
  leaves and therefore never collapse into one card either;
- rule 5 — conflicts visible: brand candidates that no chain row's majority
  resolves are pinned with ``brand_conflict=True`` and the candidate list,
  never guessed; a minority candidate never vanishes silently.
- rule 6 — the unit family is part of the grouping key.

Leaf assignment (``classify_kava_leaf``) is name-driven, in the house style
of ``service/category_search.py`` (its ``_COFFEE_SCENT`` sonax/sprej rule and
its "franck jubilarna" line marker are the prior art cited below):

- capsule descriptors (checked FIRST, ahead of the "kava" gate) ->
  ``kava.kapsule``: a capsule row is a capsule row even when its own name
  lacks the "kava" token ("BARCAFFE DG LATTE");
- no "kava" token -> no leaf (soup, ...);
- scent tokens (sonax/sprej/osvezivac/miris) -> no leaf: car/household
  "kava" sprays are not beverage rows (category_search._COFFEE_SCENT);
- "gastro" token -> ``kava.mljevena`` (catering ground coffee; the wholesale
  flag is carried separately, rule 4);
- "zrno"/"zrnu" token -> ``kava.zrno``;
- capsule descriptors -> ``kava.kapsule`` (Luna FIX on PR #426, issue #410):
  the descriptor set is evidence-based, never invented — the fixture chain
  listings ("KAVA KAPS CAFFE LATTE 160 G PERFETTO DG", "KAVA PERFETTO LATTE
  DG 10/1 160g") plus the taxonomy leaf vocabulary (``kava.kapsule`` inc:
  kapsule/kapsula/nespresso/dolce gusto/tassimo/caffitaly/jastucici/pods).
  "dg" is context-gated (Luna FIX round 2 on PR #426): it counts only when
  the same text also carries a coffee-context token (kava/caffe/latte — all
  attested by the fixture listings that attest "dg"), so "SOK DG"/"MLEKO
  DG"/bare "DG" are not capsules. Descriptors in the product name OR in any
  of its chain-listing names count
  (the BIJE. KAVA 160 g row's own name carries no capsule token, but its
  chains do). Non-food capsule rows (laundry/dishwasher pods — taxonomy
  ``kava.kapsule`` exc: pranje/deterdzent/perilica/tablete) get no leaf.
- ready-to-drink phrases (&go / to go / ledena / limenka / cold brew /
  napitak) -> ``kava.napitak``;
- everything else kava -> ``kava.mljevena``. Instant rows fold into
  ``kava.mljevena`` deliberately: the fixed assignment for the kava/Đakovo
  sweep has no instant leaf (24 mljevena / 2 zrno / 2 napitak / 2 no-leaf).

Brand resolution (``brand_key``): product.brand when set (authoritative), else
the folded majority of the chain-row brands (placeholders dropped, legal
suffixes stripped). A direct brand never hides a conflict: the chain candidates
are still collected and returned with it, so ``brand_conflict`` reflects the
full candidate set (rule 5). A candidate is NAME-ATTESTED when every token of it appears in the
product name (exact, or prefix with a >= 3-char token on either side —
"glori" attests "gloria", "anam" attests "anamaria"/"anamarija"). When any
candidate is name-attested, the majority is taken among attested candidates
only — the product's own name outranks noisy chain brand fields (Gloria 250 g
is sold under a franck/gloria chain tie but is named Gloria; "KAVA GLORI
400 g" is chain-majority franck but is named GLORI). With no attestation the
plain chain majority wins; ties break on exact standalone name tokens, then
lexicographically — deterministic, never random.

Variant: a deliberately minimal fixed vocabulary of product-line tokens.
Currently ``jubilarna`` only (Franck's line, prior art
``service/category_search.py`` "franck jubilarna"). "crema", "maxi" and
"klasik" are pack-style descriptors, NOT variants: the owner's example cards
pin them into the brand card (Barcaffe MAXI 600 g is a chip of the barcaffe
card, Franck Crema 175/250 g is one card). Adding a token splits a card, so
a token ships only with a test pinning the split.

Rows with no resolved brand (NO BRAND placeholders) never group, and neither
do rows with no resolved leaf (Luna finding on PR #426: brand-only grouping
presented unrelated no-leaf products — e.g. multiple SONAX "Sprej kava"
sprays — as one pack-size card; unclassified rows stay in ``products`` and
simply form no card). Only groups with 2+ members are returned — a single
row is already a card. Group order follows the first member's rank in
``products``.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Mapping
from typing import Any

# ---------------------------------------------------------------------------
# folding — NFKD, strip combining marks, Croatian đ→d, collapse spaces, lowercase
# ---------------------------------------------------------------------------


def _fold(text: str | None) -> str:
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    stripped = stripped.replace("đ", "d").replace("Đ", "D")
    return re.sub(r"\s+", " ", stripped.lower()).strip()


def _tokens(folded: str) -> list[str]:
    """Punctuation-stripped word tokens ("kava," -> "kava", "&go" kept)."""
    return [tok for tok in re.findall(r"[a-z0-9&]+", folded) if tok]


# ---------------------------------------------------------------------------
# leaf classification (name-driven; see module docstring for the rule order)
# ---------------------------------------------------------------------------

_SCENT_TOKENS = {"sonax", "sprej", "osvezivac", "osvjezivac", "miris"}
_ZRNO_TOKENS = {"zrno", "zrnu", "zrna", "zrn"}
# Capsule descriptor set (Luna FIX on PR #426, issue #410) — evidence-based,
# never invented: the fixture chain listings attest "kaps" and "dg"
# ("KAVA KAPS CAFFE LATTE 160 G PERFETTO DG", "KAVA PERFETTO LATTE DG 10/1
# 160g"); the rest is the existing taxonomy vocabulary for the kava.kapsule
# leaf (service/data/taxonomy_v1_leaves.json inc: kapsule/kapsula/nespresso/
# dolce gusto/tassimo/caffitaly/jastucici kava/pods).
_KAPSULA_TOKENS = {
    "kapsula",
    "kapsule",
    "kapsul",
    "kaps",
    "capsule",
    "capsules",
    "nespresso",
    "tassimo",
    "caffitaly",
    "pods",
}
# Luna FIX round 2 on PR #426 (issue #410): "dg" (Dolce Gusto) is NOT a
# standalone descriptor — bare "dg" over-matched any row containing "DG"
# ("SOK DG" juice, "MLEKO DG" milk, a bare "DG" all classified
# kava.kapsule). "dg" counts only when the SAME text also carries a coffee-
# context token; the context tokens are attested by the very fixture chain
# listings that attest "dg" ("KAVA PERFETTO LATTE DG ...", "KAVA KAPS CAFFE
# LATTE ... PERFETTO DG") — no invented vocabulary.
_COFFEE_CONTEXT_TOKENS = {"kava", "caffe", "latte"}
_KAPSULA_PHRASES = ("dolce gusto", "jastucici kava")
# taxonomy kava.kapsule exc: non-food capsule rows are not beverage rows
_NON_FOOD_CAPSULE_TOKENS = {"pranje", "deterdzent", "perilica", "tablete"}
_NAPITAK_PHRASES = (
    "&go",
    "to go",
    "& go",
    "ledena kava",
    "ledena",
    "limenka",
    "cold brew",
    "iced coffee",
)
_NAPITAK_TOKENS = {"napitak"}


def _chain_listing_names(chains: Any) -> list[str]:
    """Folded listing names from a product row's ``chains`` field.

    Chain entries are mappings with a ``name`` key in the /v2/search shape;
    bare strings are accepted too (test helpers). Entries without a name are
    skipped — an unnamed chain listing attests nothing.
    """
    names: list[str] = []
    for chain in chains or ():
        if isinstance(chain, dict):
            names.append(_fold(chain.get("name")))
        elif isinstance(chain, str):
            names.append(_fold(chain))
    return [n for n in names if n]


def _has_capsule_descriptor(texts: list[str]) -> bool:
    """True when any folded text carries a capsule descriptor (token or phrase).

    "dg" is context-gated (Luna FIX round 2 on PR #426): it counts only when
    the same text also carries a coffee-context token, so "SOK DG"/"MLEKO
    DG"/bare "DG" are not capsules while "KAVA DG" and the fixture listings
    ("KAVA PERFETTO LATTE DG ...", "KAVA KAPS CAFFE LATTE ... DG") are.
    """
    for folded in texts:
        tokens = set(_tokens(folded))
        if tokens & _KAPSULA_TOKENS:
            return True
        if "dg" in tokens and tokens & _COFFEE_CONTEXT_TOKENS:
            return True
        if any(phrase in folded for phrase in _KAPSULA_PHRASES):
            return True
    return False


def classify_kava_leaf(
    name: str | None, unit: str | None, chains: Any = None
) -> str | None:
    """Return the kava-family leaf id for a product name, or None if not kava.

    Name-driven (the ``unit`` argument is accepted for the contract signature
    but the leaf comes from the name, in the category_search house style).
    ``chains`` carries the row's chain listings (Luna FIX on PR #426): a
    capsule descriptor in ANY chain-listing name identifies a capsule row even
    when the product's own name does not carry one ("KAVA BARCAFFE BIJE. KAVA
    160 g" is listed by its chains as "KAVA PERFETTO LATTE DG ..." / "KAVA
    KAPS CAFFE LATTE ... PERFETTO DG"). Non-kava rows (soup, SONAX spray,
    laundry pods) return None; ``group_search_cards`` skips them (Luna
    finding on PR #426 — brand alone cannot confirm two rows are the same
    product), and they stay in ``products`` (never dropped).
    """
    folded = _fold(name)
    if not folded and not chains:
        return None
    tokens = set(_tokens(folded))
    # Capsule descriptors first, ahead of the "kava" gate: a capsule row is a
    # capsule row even when its own name lacks the "kava" token. Evidence may
    # come from the product name OR from any chain listing name.
    all_texts = [folded] + _chain_listing_names(chains)
    if _has_capsule_descriptor(all_texts):
        if any(set(_tokens(t)) & _NON_FOOD_CAPSULE_TOKENS for t in all_texts):
            # laundry/dishwasher pods (taxonomy kava.kapsule exc) are not
            # beverage rows — never guess a leaf for them
            return None
        return "kava.kapsule"
    if not folded:
        return None
    if "kava" not in tokens:
        return None
    if tokens & _SCENT_TOKENS:
        return None
    if "gastro" in tokens:
        # catering rows are ground coffee; wholesale is a separate flag (rule 4)
        return "kava.mljevena"
    if tokens & _ZRNO_TOKENS:
        return "kava.zrno"
    if tokens & _NAPITAK_TOKENS or any(phrase in folded for phrase in _NAPITAK_PHRASES):
        return "kava.napitak"
    return "kava.mljevena"


# ---------------------------------------------------------------------------
# brand folding — placeholders dropped, legal suffixes stripped
# ---------------------------------------------------------------------------

_PLACEHOLDER_BRANDS = {
    "no brand",
    "neto neto uvjeti",
    "company",
    "d.o.o.",
    "d.d.",
    "doo",
    "dd",
    "n/a",
    "-",
}
_COMPANY_SUFFIXES = (" d.o.o.", " d.d.", " company", " doo.", " dd.", " d.o.o", " d.d")


def _normalize_brand(brand: str | None) -> str | None:
    folded = _fold(brand).replace("-", " ")
    folded = re.sub(r"\s+", " ", folded).strip()
    if not folded or folded in _PLACEHOLDER_BRANDS:
        return None
    changed = True
    while changed:
        changed = False
        for suffix in _COMPANY_SUFFIXES:
            if folded.endswith(suffix):
                folded = folded[: -len(suffix)].strip()
                changed = True
    if not folded or folded in _PLACEHOLDER_BRANDS:
        return None
    return folded


def _common_prefix_len(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n


def _name_supports(candidate: str, name_tokens: frozenset[str]) -> bool:
    """True when every token of ``candidate`` is attested by the product name.

    Exact token match, or a common prefix of at least 3 chars ("glori"
    attests "gloria", "anam" attests "anamaria"/"anamarija" — the latter two
    only attest each other through their 7-char shared prefix "anamari", so
    the -ia/-ija spelling variants of a brand vouch for one another).
    Single-/double-char tokens never attest, so "500 g" cannot vouch for a
    brand and "frck" does not attest "franck".
    """
    for token in candidate.split():
        if token in name_tokens:
            continue
        if not any(_common_prefix_len(token, other) >= 3 for other in name_tokens):
            return False
    return True


def _resolve_brand(product: dict[str, Any]) -> tuple[str | None, list[str]]:
    """Resolve one product row's brand: (brand, all folded candidates).

    product.brand first (authoritative), else the chain-row majority with name
    attestation (rule 5: ties and minority candidates are visible, never
    guessed). A direct brand never HIDES a conflict: the chain candidates are
    still collected and returned alongside it, so ``brand_conflict`` is set
    from the full candidate set (rule 5).
    """
    direct = _normalize_brand(product.get("brand"))
    votes: Counter[str] = Counter()
    for chain in product.get("chains") or []:
        if not isinstance(chain, Mapping):
            # A non-mapping chain entry (bare string, test-helper shape)
            # carries no brand to vote on — it attests nothing (issue #469,
            # guide edge case 4: _chain_listing_names accepts bare strings).
            # Any Mapping votes, not just ``dict`` (Luna finding, PR #471):
            # production may hand us Mapping subclasses or proxies.
            continue
        normalized = _normalize_brand(chain.get("brand"))
        if normalized is not None:
            votes[normalized] += 1
    if direct is not None:
        # direct brand is the authoritative key, but chain disagreements stay
        # visible: expose every chain candidate plus the direct one.
        return direct, sorted(set(votes) | {direct})
    if not votes:
        return None, []
    name_tokens = frozenset(_tokens(_fold(product.get("name"))))
    attested = {
        candidate for candidate in votes if _name_supports(candidate, name_tokens)
    }
    pool = attested or set(votes)
    top = max(votes[candidate] for candidate in pool)
    tied = sorted(candidate for candidate in pool if votes[candidate] == top)
    if len(tied) > 1:
        exact = [candidate for candidate in tied if candidate in name_tokens]
        if exact:
            tied = exact
    return tied[0], sorted(votes)


def brand_key(product: dict[str, Any]) -> str | None:
    """Folded majority brand for a product row, or None when unknown/placeholder.

    Chain-majority with name attestation; deterministic tie-breaks.
    """
    return _resolve_brand(product)[0]


# ---------------------------------------------------------------------------
# variant vocabulary (deliberately minimal — see module docstring)
# ---------------------------------------------------------------------------

_VARIANT_TOKENS = ("jubilarna",)


def _variant_of(folded_name: str) -> str:
    tokens = set(_tokens(folded_name))
    for token in _VARIANT_TOKENS:
        if token in tokens:
            return token
    return ""


# ---------------------------------------------------------------------------
# unit family (rule 4 / rule 6: never mixes, always part of the key)
# ---------------------------------------------------------------------------

_UNIT_FAMILIES = {
    "kg": "kg",
    "kilogram": "kg",
    "g": "kg",
    "gram": "kg",
    "dag": "kg",
    "l": "l",
    "lt": "l",
    "ml": "l",
    "kom": "kom",
    "ko": "kom",
    "komad": "kom",
    "kos": "kom",
    "pcs": "kom",
    "par": "kom",
}


def _unit_family(unit: str | None) -> str:
    folded = _fold(unit)
    return _UNIT_FAMILIES.get(folded, folded or "unknown")


# ---------------------------------------------------------------------------
# grouping
# ---------------------------------------------------------------------------


def _is_wholesale(folded_name: str, chains: Any = None) -> bool:
    """True when the row is wholesale (GASTRO): product name OR any chain
    listing name carries the "gastro" token (issue #469, option (a) FIX).

    Scanning the chain listings mirrors ``classify_kava_leaf``, which already
    folds ``[folded] + _chain_listing_names(chains)`` into its evidence set;
    name-only detection let a row whose chain listing marks it wholesale
    (e.g. "TRGOVINA NA VELIKO GASTRO") but whose own name lacks the token
    leak into a retail card. Existing helpers only — ``_chain_listing_names``
    (skips unnamed listings, accepts bare strings) and ``_tokens``; no new
    vocabulary. Rows with no chains keep name-only detection.
    """
    if "gastro" in _tokens(folded_name):
        return True
    return any("gastro" in _tokens(listing) for listing in _chain_listing_names(chains))


def group_search_cards(products: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group search product rows by (leaf, brand, variant, unit family, wholesale).

    Read-only presentation view: ``products`` is never mutated. Rows with no
    resolved leaf never group (Luna finding on PR #426): unclassified rows
    stay in ``products`` and form no card. Only groups with at least two
    members are returned (a single row is already a card). Group order
    follows the first member's rank in ``products``; ``sizes`` are the
    distinct, ascending ``base_quantity`` values of the member rows, collected
    per member while building each bucket (never re-derived by matching EANs
    against all of ``products``, which would leak sizes across groups when rows
    share an EAN). Every group carries rule-5 visibility: ``brand_conflict``
    and ``brand_candidates``.
    """
    if not products:
        return []
    buckets: dict[tuple[Any, ...], dict[str, Any]] = {}
    for index, product in enumerate(products):
        leaf = classify_kava_leaf(
            product.get("name"), product.get("unit"), product.get("chains")
        )
        if leaf is None:
            # UNCLASSIFIED rows never group (Luna finding on PR #426): with no
            # resolved leaf, grouping by brand alone would present unrelated
            # products (e.g. multiple SONAX "Sprej kava" sprays) as one
            # pack-size card. They stay in ``products`` — grouping is
            # additive — and simply form no card.
            continue
        brand, candidates = _resolve_brand(product)
        if brand is None:
            # NO BRAND rows never group (rule 5: never guess); they stay in
            # ``products`` and simply form no card.
            continue
        folded_name = _fold(product.get("name"))
        key = (
            leaf,
            brand,
            _variant_of(folded_name),
            _unit_family(product.get("unit")),
            _is_wholesale(folded_name, product.get("chains")),
        )
        bucket = buckets.setdefault(
            key,
            {
                "members": [],
                "quantities": [],
                "candidates": set(candidates),
                "first_index": index,
            },
        )
        bucket["members"].append(product.get("ean"))
        bucket["candidates"].update(candidates)
        # Collect each member's OWN quantity while building the bucket. Do NOT
        # recover sizes later by re-scanning ``products`` for rows whose EAN is
        # a member EAN: rows can SHARE an EAN across different groups (Luna FIX
        # on PR #426), and such a re-scan leaks the foreign group's quantities
        # into this group's ``sizes``.
        quantity = product.get("base_quantity")
        if quantity is not None:
            bucket["quantities"].append(quantity)
    result: list[dict[str, Any]] = []
    for key, bucket in buckets.items():
        if len(bucket["members"]) < 2:
            continue
        leaf, brand, variant, unit_family, wholesale = key
        sizes = sorted(set(bucket["quantities"]))
        candidates = sorted(bucket["candidates"])
        result.append(
            {
                "leaf": leaf,
                "brand": brand,
                "variant": variant,
                "sizes": sizes,
                "members": bucket["members"],
                "count": len(bucket["members"]),
                "wholesale": wholesale,
                "unit_family": unit_family,
                "brand_conflict": len(candidates) > 1,
                "brand_candidates": candidates,
                "first_index": bucket["first_index"],
            }
        )
    result.sort(key=lambda group: group["first_index"])
    for group in result:
        group.pop("first_index", None)
    return result
