"""Product taxonomy v1 loader — crawler issue #403 (CAT-1, epic #305 AI-0).

Loads ``data/taxonomy.yaml`` (the v1 taxonomy committed verbatim from the
2026-12-11 categories job), validates it on load, and exposes minimal
lookups. Pure module: no database, no network, no clock — the only I/O is
reading the YAML file.

The taxonomy is the source of truth for product categories (contract:
``docs/contracts/categories.md``). Leaf ids are stable; renaming one needs
a migration of ``product_category``.

Contract rules enforced by :func:`load_taxonomy` (the validator tests in
``tests/test_taxonomy.py`` pin the same rules against the committed file):

* ``version`` is 1;
* parent ids are unique and every leaf's ``parent`` exists among them;
* leaf ids are unique;
* every ``unit`` is in :data:`ALLOWED_UNITS`;
* every leaf has a non-empty ``inc`` EXCEPT the catch-all leaf ``ostalo``
  (empty ``inc`` by design — it is the Qwen/manual fallback);
* ``inc_and`` (optional) is a list of non-empty GROUPS of non-empty
  phrases: a leaf matches when ``inc`` matches OR every ``inc_and`` group
  has at least one matching phrase (the compound rule — e.g. ``alk.pivo_bez``
  requires a beer signal AND a zero-alcohol marker);
* no YAML anchors or aliases anywhere in the raw text (the ``'&go'`` leaf
  phrase is quoted; an unquoted ``&`` or ``*`` outside quotes/comments is a
  failure — see :func:`assert_no_yaml_anchors`).

PyYAML is an undeclared-but-pinned transitive dependency: it arrives via
``fastapi[standard]`` (uvicorn's ``standard`` extra) and is locked at 6.0.2
in ``uv.lock``. ``pyproject.toml`` is owned by the dep-bump lane, so the
direct declaration is a deliberate follow-up, not this ticket.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml

# Repo root = the parent of the service/ package directory.
_REPO_ROOT = Path(__file__).resolve().parent.parent
TAXONOMY_PATH = _REPO_ROOT / "data" / "taxonomy.yaml"

# The default comparison units (contract: docs/contracts/categories.md,
# deferring the unit-price semantics to team F's pack-unit contract).
ALLOWED_UNITS: frozenset[str] = frozenset({"kg", "l", "kom", "pranje", "list", "m"})

# Leaf flags (contract + taxonomy header comment).
ALLOWED_FLAGS: frozenset[str] = frozenset({"non_food", "scented"})

# The catch-all leaf: empty `inc` by design (Qwen/manual fallback).
CATCH_ALL_LEAF_ID = "ostalo"

_TAXONOMY_VERSION = 1


class TaxonomyError(ValueError):
    """Raised when data/taxonomy.yaml violates the categories contract."""


@dataclass(frozen=True)
class Parent:
    id: str
    name: str


@dataclass(frozen=True)
class Leaf:
    id: str
    name: str
    parent: str
    unit: str
    inc: tuple[str, ...]
    exc: tuple[str, ...]
    flags: frozenset[str]
    # Compound rule (Luna FIX, PR #414, finding 1 on head a11cb96): a list
    # of phrase groups; the leaf matches when EVERY group has at least one
    # matching phrase, as an alternative to a plain `inc` match. Empty by
    # default (no compound requirement).
    inc_and: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class Taxonomy:
    version: int
    parents: dict[str, Parent]
    leaves: dict[str, Leaf]

    def get_leaf(self, leaf_id: str) -> Leaf | None:
        """The leaf with this id, or None when unknown."""
        return self.leaves.get(leaf_id)

    def all_leaves(self) -> tuple[Leaf, ...]:
        """All leaves in file order."""
        return tuple(self.leaves.values())

    def leaves_for_parent(self, parent_id: str) -> tuple[Leaf, ...]:
        """All leaves whose ``parent`` is ``parent_id``, in file order."""
        return tuple(leaf for leaf in self.leaves.values() if leaf.parent == parent_id)


def assert_no_yaml_anchors(text: str) -> None:
    """Fail when the RAW text carries an unquoted ``&`` (anchor) or ``*``
    (alias) outside quotes and comments.

    ``safe_load`` happily resolves anchors, so the no-anchors rule needs a
    raw-text scan: walk the text tracking quote state (single and double,
    including YAML's ``''`` escape inside single quotes and ``\\`` inside
    double quotes) and ``#``-to-end-of-line comments. Any ``&`` or ``*``
    character seen outside quotes and comments raises :class:`TaxonomyError`.
    """
    i = 0
    n = len(text)
    quote: str | None = None
    while i < n:
        ch = text[i]
        if quote is not None:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                # '' is an escaped single quote inside a single-quoted scalar.
                if quote == "'" and i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            continue
        if ch == "#":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch in "&*":
            kind = "anchor" if ch == "&" else "alias"
            line = text.count("\n", 0, i) + 1
            raise TaxonomyError(
                f"unquoted YAML {kind} character {ch!r} at line {line} "
                "(the taxonomy forbids anchors/aliases; quote phrases like '&go')"
            )
        i += 1


def _require_mapping(value: object, where: str) -> dict:
    if not isinstance(value, dict):
        raise TaxonomyError(f"{where}: expected a mapping, got {type(value).__name__}")
    return value


def _require_str(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TaxonomyError(f"{where}: expected a non-empty string, got {value!r}")
    return value


def validate_taxonomy(data: object) -> None:
    """Validate a parsed taxonomy document against the contract rules.

    Raises :class:`TaxonomyError` on the first violation; returns None when
    the document is valid.
    """
    doc = _require_mapping(data, "taxonomy")
    version = doc.get("version")
    if version != _TAXONOMY_VERSION:
        raise TaxonomyError(f"version: expected {_TAXONOMY_VERSION}, got {version!r}")

    raw_parents = doc.get("parents")
    raw_leaves = doc.get("leaves")
    if not isinstance(raw_parents, list) or not isinstance(raw_leaves, list):
        raise TaxonomyError("parents and leaves must both be lists")

    parents: dict[str, Parent] = {}
    for idx, entry in enumerate(raw_parents):
        where = f"parents[{idx}]"
        row = _require_mapping(entry, where)
        pid = _require_str(row.get("id"), f"{where}.id")
        if pid in parents:
            raise TaxonomyError(f"duplicate parent id {pid!r} ({where})")
        parents[pid] = Parent(
            id=pid, name=_require_str(row.get("name"), f"{where}.name")
        )

    leaves: dict[str, Leaf] = {}
    for idx, entry in enumerate(raw_leaves):
        where = f"leaves[{idx}]"
        row = _require_mapping(entry, where)
        lid = _require_str(row.get("id"), f"{where}.id")
        if lid in leaves:
            raise TaxonomyError(f"duplicate leaf id {lid!r} ({where})")
        parent_id = _require_str(row.get("parent"), f"{where}.parent")
        if parent_id not in parents:
            raise TaxonomyError(
                f"leaf {lid!r}: parent {parent_id!r} is not a declared parent"
            )
        unit = _require_str(row.get("unit"), f"{where}.unit")
        if unit not in ALLOWED_UNITS:
            raise TaxonomyError(
                f"leaf {lid!r}: unit {unit!r} not in {sorted(ALLOWED_UNITS)}"
            )
        inc = row.get("inc")
        exc = row.get("exc")
        if not isinstance(inc, list) or not all(
            isinstance(p, str) and p.strip() for p in inc
        ):
            raise TaxonomyError(
                f"leaf {lid!r}: inc must be a list of non-empty strings"
            )
        if not isinstance(exc, list) or not all(
            isinstance(p, str) and p.strip() for p in exc
        ):
            raise TaxonomyError(
                f"leaf {lid!r}: exc must be a list of non-empty strings"
            )
        # Contract: every leaf has a non-empty inc EXCEPT the catch-all.
        if not inc and lid != CATCH_ALL_LEAF_ID:
            raise TaxonomyError(
                f"leaf {lid!r}: inc is empty (only {CATCH_ALL_LEAF_ID!r} may be)"
            )
        # Compound rule (optional): a list of non-empty groups of non-empty
        # phrases; the leaf matches when every group has a hit (see
        # matches_leaf/classify_name).
        inc_and_raw = row.get("inc_and", [])
        if not isinstance(inc_and_raw, list) or not all(
            isinstance(group, list)
            and group
            and all(isinstance(p, str) and p.strip() for p in group)
            for group in inc_and_raw
        ):
            raise TaxonomyError(
                f"leaf {lid!r}: inc_and must be a list of non-empty groups "
                "of non-empty strings"
            )
        flags_raw = row.get("flags", [])
        if not isinstance(flags_raw, list) or not all(
            isinstance(f, str) for f in flags_raw
        ):
            raise TaxonomyError(f"leaf {lid!r}: flags must be a list of strings")
        unknown = set(flags_raw) - ALLOWED_FLAGS
        if unknown:
            raise TaxonomyError(f"leaf {lid!r}: unknown flags {sorted(unknown)}")
        # Catch-all contract (Luna review, PR #414 finding 1): the leaf
        # `ostalo` is self-parented and non_food by design; any other
        # parent/flag combination is a contract violation.
        if lid == CATCH_ALL_LEAF_ID:
            if parent_id != CATCH_ALL_LEAF_ID:
                raise TaxonomyError(
                    f"leaf {lid!r}: catch-all parent must be {CATCH_ALL_LEAF_ID!r}, "
                    f"got {parent_id!r}"
                )
            if "non_food" not in flags_raw:
                raise TaxonomyError(
                    f"leaf {lid!r}: catch-all must carry the non_food flag"
                )
        leaves[lid] = Leaf(
            id=lid,
            name=_require_str(row.get("name"), f"{where}.name"),
            parent=parent_id,
            unit=unit,
            inc=tuple(inc),
            exc=tuple(exc),
            flags=frozenset(flags_raw),
            inc_and=tuple(tuple(group) for group in inc_and_raw),
        )


def load_taxonomy(path: Path = TAXONOMY_PATH) -> Taxonomy:
    """Load and validate the taxonomy file. No network, no database.

    Raises :class:`TaxonomyError` (or :class:`OSError` when the file is
    missing/unreadable) on any contract violation.
    """
    text = path.read_text(encoding="utf-8")
    assert_no_yaml_anchors(text)
    data = yaml.safe_load(text)
    validate_taxonomy(data)
    # Re-derive the typed view (validate_taxonomy checked the raw document).
    parents = {
        p["id"]: Parent(id=p["id"], name=p["name"])
        for p in data["parents"]  # type: ignore[index]
    }
    leaves: dict[str, Leaf] = {}
    for row in data["leaves"]:  # type: ignore[union-attr]
        leaves[row["id"]] = Leaf(
            id=row["id"],
            name=row["name"],
            parent=row["parent"],
            unit=row["unit"],
            inc=tuple(row["inc"]),
            exc=tuple(row["exc"]),
            flags=frozenset(row.get("flags", [])),
            inc_and=tuple(tuple(g) for g in row.get("inc_and", [])),
        )
    return Taxonomy(version=data["version"], parents=parents, leaves=leaves)


_DEFAULT: Taxonomy | None = None


def get_taxonomy() -> Taxonomy:
    """The default (repo-root) taxonomy, loaded once and cached."""
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = load_taxonomy()
    return _DEFAULT


def get_leaf(leaf_id: str) -> Leaf | None:
    """Module-level lookup: the leaf with this id, or None."""
    return get_taxonomy().get_leaf(leaf_id)


def all_leaves() -> tuple[Leaf, ...]:
    """Module-level lookup: every leaf, in file order."""
    return get_taxonomy().all_leaves()


def leaves_for_parent(parent_id: str) -> tuple[Leaf, ...]:
    """Module-level lookup: every leaf under this parent, in file order."""
    return get_taxonomy().leaves_for_parent(parent_id)


# ---------------------------------------------------------------------------
# Hard food/non-food gate (contract docs/contracts/categories.md, Luna
# review PR #414 round-8 finding 2): the retailer coarse category decides
# food vs non-food; a leaf on the other side of the gate is rejected. The
# category sets are the measured ones from the prototype
# (scripts-cat/classify.py), compared after fold_name (so "PIĆE" → "pice",
# "ČIŠĆENJE" → "ciscenje"). A list on both sides, or on neither, leaves the
# gate open.
# ---------------------------------------------------------------------------

FOOD_RETAILER_CATEGORIES = frozenset(
    {
        "hrana",
        "pice",
        "pakirana hrana i pice",
        # Luna round-9 finding 1: the retailer emits both the plural
        # "SVJEŽI ODJELI" and the singular "SVJEŽI ODJEL"; both are food-side.
        "svjezi odjeli",
        "svjezi odjel",
        "hladeno i smrznuto",
    }
)
NON_FOOD_RETAILER_CATEGORIES = frozenset(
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


def _retailer_gate(
    retailer_categories: Sequence[str] | None,
) -> str | None:
    """Return "food", "non_food", or None (gate open) for a retailer coarse
    category list. None/empty input leaves the gate open. Each element may be
    a single coarse category or the retailer's raw ";"-delimited compound
    string (e.g. "HRANA;Hrana;PAKIRANA HRANA I PIĆE"); every ";"-separated
    token is folded and tested, mirroring the measured prototype
    (scripts-cat/classify.py)."""
    if not retailer_categories:
        return None
    folded: set[str] = set()
    for c in retailer_categories:
        for part in (c or "").split(";"):
            f = fold_name(part)
            if f:
                folded.add(f)
    non_food = bool(folded & NON_FOOD_RETAILER_CATEGORIES)
    food = bool(folded & FOOD_RETAILER_CATEGORIES)
    if non_food and not food:
        return "non_food"
    if food and not non_food:
        return "food"
    return None


# ---------------------------------------------------------------------------
# Phrase-aware matching (Luna review, PR #414 round-7 finding 2 and round-8
# finding 1). The generic inc phrase "sok" on pice.sok would otherwise claim
# cosmetic names like "SOK ZA KOSU"; the exc veto plus word-boundary matching
# prevents that. Semantics mirror the measured prototype
# (scripts-cat/classify.py): lowercase, NFKD diacritic-fold (combining marks
# stripped, đ→d), and collapse every run of characters outside
# [a-z0-9&%.,] to a single space. A phrase matches when it occurs at a word
# boundary — start of string or after a space — AND the phrase is followed by
# a trailing word boundary: end of string, a non-alphanumeric character, the
# phrase's own last character is punctuation (a self-contained annotation
# like "0.0%", which may be followed by anything, e.g. "0.0%ALC"), or the
# remainder of the word is a curated Croatian inflection ending (round-8
# finding 1: a leading-only boundary let short incs prefix-match unrelated
# words — "med" in "medvjed", "voda" in "vodafone" — while the Croatian
# morphological tolerance "sok" in "sokovi" must be preserved). exc phrases
# are vetoes and use the same matching.
# ---------------------------------------------------------------------------

_FOLD_KEEP = re.compile(r"[^a-z0-9&%.,]+")

# Curated Croatian inflection endings tolerated after an inc phrase. Kept
# deliberately small: a multi-letter remainder that is not an ending
# ("medvjed" after "med", "vodafone" after "voda") must NOT match. Single
# vowels cover feminine/genitive/dative endings and adjective agreement;
# "om"/"ama"/"ima"/"ovima" cover the instrumental and plural locative;
# "ovi" covers the masculine plural ("sok" + "ovi" = "sokovi").
_INFLECTION_SUFFIXES = frozenset(
    {"a", "e", "i", "o", "u", "om", "ovima", "ama", "ima", "ovi"}
)

# Inflection vowels: the stem-final vowel a Croatian noun replaces when it
# declines. Used for the lemmatised stem matching below (Luna round-9
# finding 2): "voda" declines to "vode"/"vodi"/"vodom" by changing its
# stem-final vowel, which an appended-suffix rule cannot reach because
# "voda" is not a prefix of "vode".
_INFLECTION_VOWELS = frozenset({"a", "e", "i", "o", "u"})


def fold_name(text: str) -> str:
    """Fold a product name or phrase to the matching alphabet."""
    s = unicodedata.normalize("NFKD", (text or "").lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.replace("đ", "d")
    return _FOLD_KEEP.sub(" ", s).strip()


def _prefix_at_word_boundary(prefix: str, folded_name: str) -> bool:
    """True when `prefix` occurs in `folded_name` at a word boundary (string
    start or after a space) AND is followed by a trailing word boundary: end
    of string, a non-alphanumeric character, or a curated Croatian inflection
    ending (see _INFLECTION_SUFFIXES)."""
    if not prefix:
        return False
    for m in re.finditer(r"(?:^| )" + re.escape(prefix), folded_name):
        end = m.end()
        if end == len(folded_name):
            return True
        rest = folded_name[end:]
        if not rest[0].isalnum():
            return True
        if rest.split(" ", 1)[0] in _INFLECTION_SUFFIXES:
            return True
    return False


def _phrase_at_word_boundary(phrase: str, folded_name: str) -> bool:
    """True when the folded phrase occurs in the folded name at a word
    boundary (string start or after a space) AND has a trailing word
    boundary. Croatian inflection is handled two ways:
      * appended endings — the phrase is a word-initial prefix and the word
        remainder is a curated inflection ending ("sok" + "ovi" = "sokovi");
      * lemmatised stem matching (Luna round-9 finding 2) — for a single-word
        phrase ending in an inflection vowel, the phrase's stem (final vowel
        stripped) is also tried, because Croatian declension can change the
        stem-final vowel instead of appending an ending ("voda" -> "vode":
        "voda" is not a prefix of "vode"). This is the taxonomy's declared
        lemmatised matching (data/taxonomy.yaml header). The stem is guarded
        to single words with a stem of at least three characters so unrelated
        words are not prefix-matched ("vodafone", "medvjed" stay rejected).
    A phrase whose own last character is punctuation ("0.0%") is a
    self-contained annotation that may be followed by anything ("%alc")."""
    folded_phrase = fold_name(phrase)
    if not folded_phrase:
        return False
    # A phrase ending in punctuation ("0.0%") is a self-contained annotation:
    # anything may follow ("%alc", "% alc").
    if not folded_phrase[-1].isalnum():
        return re.search(r"(?:^| )" + re.escape(folded_phrase), folded_name) is not None
    # Full phrase first (appended-endings rule).
    if _prefix_at_word_boundary(folded_phrase, folded_name):
        return True
    # Lemmatised stem: single-word phrases ending in an inflection vowel also
    # match via their stem, so "voda" reaches "vode"/"vodi"/"vodom".
    if " " not in folded_phrase and folded_phrase[-1] in _INFLECTION_VOWELS:
        stem = folded_phrase[:-1]
        if len(stem) >= 3 and _prefix_at_word_boundary(stem, folded_name):
            return True
    return False


def _matches_compound(leaf: Leaf, folded: str) -> bool:
    """True when every group in ``leaf.inc_and`` has at least one phrase
    matching at a word boundary (the compound rule). A leaf without
    ``inc_and`` groups never matches the compound path."""
    return bool(leaf.inc_and) and all(
        any(_phrase_at_word_boundary(p, folded) for p in group)
        for group in leaf.inc_and
    )


def matches_leaf(leaf: Leaf, name: str) -> bool:
    """True when `name` matches `leaf`: at least one inc phrase at a word
    boundary AND no exc phrase at a word boundary (exc = veto). A leaf
    carrying ``inc_and`` groups may also match via the compound rule: at
    least one phrase from EVERY group (Luna FIX, PR #414, finding 1)."""
    folded = fold_name(name)
    if any(_phrase_at_word_boundary(p, folded) for p in leaf.exc):
        return False
    if any(_phrase_at_word_boundary(p, folded) for p in leaf.inc):
        return True
    return _matches_compound(leaf, folded)


def classify_name(name: str, retailer_categories: Sequence[str] | None = None) -> str:
    """Best leaf for a product name: the longest matched inc phrase wins
    (taxonomy header: "longer match wins"); ties break to file order.
    When no other leaf matches, the catch-all `ostalo` is returned
    REGARDLESS of the food/non-food gate (owner ruling, crawler#403: ostalo
    is the designated residue bucket, not a wrong leaf — contract
    docs/contracts/categories.md "Catch-all"). Its empty `inc` means it is
    never selected inside the loop; it is the no-match residue.

    `retailer_categories` (the retailer coarse category list) applies the
    contract's hard food/non-food gate (docs/contracts/categories.md): a
    leaf on the other side of the gate is rejected. Food coarse categories
    vs non-food coarse categories decide the side; a list on both sides (or
    on neither) leaves the gate open. Without retailer categories the gate
    is open (pre-round-8 behaviour)."""
    gate = _retailer_gate(retailer_categories)
    folded = fold_name(name)
    best: tuple[int, int] | None = None
    best_id: str | None = None
    for order, leaf in enumerate(get_taxonomy().all_leaves()):
        # Hard gate: reject leaves on the wrong side of food vs non-food.
        if gate == "food" and "non_food" in leaf.flags:
            continue
        if gate == "non_food" and "non_food" not in leaf.flags:
            continue
        # exc = veto: any exc phrase at a word boundary rejects the leaf.
        if any(_phrase_at_word_boundary(p, folded) for p in leaf.exc):
            continue
        hits = [
            len(fold_name(p)) for p in leaf.inc if _phrase_at_word_boundary(p, folded)
        ]
        if hits:
            best_len = max(hits)
        elif _matches_compound(leaf, folded):
            # Compound path (leaf field `inc_and`): score by the longest
            # matched phrase across all groups, same "longest match wins"
            # rule as the inc path. _matches_compound guarantees every
            # group contributed at least one hit.
            best_len = max(
                len(fold_name(p))
                for group in leaf.inc_and
                for p in group
                if _phrase_at_word_boundary(p, folded)
            )
        else:
            continue
        key = (-best_len, order)
        if best is None or key < best:
            best, best_id = key, leaf.id
    # Gate-exempt residue: no surviving leaf -> the catch-all (ruling 1).
    return best_id if best_id is not None else CATCH_ALL_LEAF_ID
