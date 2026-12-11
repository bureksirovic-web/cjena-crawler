"""AI0-ENRICH#3 (cjena-crawler#331): deterministic validators for AI-0
enrichment proposals — the gate BETWEEN an AI proposal and publication.

Qwen output is a PROPOSAL only (cjena-crawler#330). ``enrich_batch.py``
already does schema/type validation (product_kind enum, bucket tag,
confidence range, nested pack/variant shape). This module is the
DETERMINISTIC SEMANTIC cross-check against the RAW source row: a proposal
PASSES only if EVERY contract rule holds. Pure data in, pure verdict out —
no database, no network, no clock.

Contract rules (all must hold; a proposal passes only if all hold)
------------------------------------------------------------------
1. pack agrees with :func:`service.pack_size.canonicalise_pack` on the raw
   row; disagreement => reason ``pack_conflict`` (routes to the RC3
   report, NOT published). Fail-closed: an untrusted canonical pack cannot
   confirm an asserted pack.
2. EAN checksum valid (standard mod-10 / GTIN check digit; 8/13/14 digits).
   The row's ``ean`` field may be a comma-joined aggregate (#329): EVERY
   part must validate.
3. unit ∈ {kg, l, kom} with a sane qty (positive, finite, within the
   plausible retail range per unit; ``kom`` quantities are whole).
4. normalised_name tokens are ALL derivable from the raw tokens via case
   folding, diacritic restoration and the reviewed abbreviation table
   (crawler#294, ``service/product_names_tables.py``). ANY new word — or a
   dropped raw word — => reject. Qwen never authors Croatian prose.
5. brand appears in the raw name or the chain brand field.
6. confidence ≥ 0.8.
7. count attributes (washes/sheets/pieces) agree with numbers actually
   present in the raw name.
8. bucket tag exists in the registry (the fixed ``staple_bucket_tag`` enum
   in ``scripts/ai0/schema.json``); product_kind is from the fixed closed
   list — ``ambiguous`` => quarantine, never publish.
9. synonyms/aliases are short tokens (≤3 words), never sentences, and
   (amendment [B25]) every token must be present in the source names or a
   reviewed dictionary.
10. clean branch names keep every address token of the raw store row
    (reformatting only) and are valid slugs.

Amendment [B25]
---------------
Publishable fields are a CLOSED allowlist: the schema fields plus
``provenance``. No free-text notes or Croatian prose are publishable — any
extra field => ``field_not_in_allowlist``. Review approval binds to the
exact artifact: :func:`batch_sha256` fingerprints the batch file; a changed
byte voids approval.

Owner final-review additions
----------------------------
- Negative classification: product_kind comes from the fixed closed list;
  ``ambiguous`` => quarantine, never publish.
- ``search_exclusions``: data-only token list (single tokens, never prose).
- Provenance + review status on every published attribute: ``source``,
  ``batch_id``, ``model_id``, ``prompt_version``, ``validator_version``,
  ``review_status``, ``reviewed_by``, ``reviewed_at`` — validated enums;
  a ``reviewed`` status binds to a reviewer and a timestamp.

Reasons are collected, not short-circuited: every violated rule is
reported. Routing: ``pack_conflict`` => RC3 report; any other failure =>
quarantine; all rules hold => publish candidate.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from service.pack_size import canonicalise_pack
from service.product_names_tables import load_tables

__all__ = [
    "ROUTE_PUBLISH_CANDIDATE",
    "ROUTE_QUARANTINE",
    "ROUTE_RC3_REPORT",
    "VALIDATOR_VERSION",
    "Verdict",
    "batch_sha256",
    "ean_checksum_ok",
    "name_is_reformat",
    "validate",
]

#: Stamp recorded on every verdict-bearing batch (mirrors #330's stamps).
VALIDATOR_VERSION = "1"

# Routing destinations (data only — this module never publishes).
ROUTE_PUBLISH_CANDIDATE = "publish_candidate"
ROUTE_QUARANTINE = "quarantined"
ROUTE_RC3_REPORT = "rc3_report"

_SCHEMA_PATH = Path(__file__).resolve().parent / "schema.json"

# Rule 3: the closed unit set and the plausible retail maximum per unit
# (mirrors service/pack_size.py's plausible quantity ranges).
VALID_UNITS: frozenset[str] = frozenset({"kg", "l", "kom"})
_UNIT_QTY_MAX: dict[str, Decimal] = {
    "kg": Decimal(200),
    "l": Decimal(500),
    "kom": Decimal(10000),
}
# Rule 1: agreement tolerance for pack sizes (same 1% relative tolerance
# service/pack_size.py uses for its own disagreement checks).
_PACK_AGREE_TOL = Decimal("0.01")
# Rule 6.
_MIN_CONFIDENCE = 0.8

# Owner final review: provenance fields on every published attribute.
PROVENANCE_FIELDS: tuple[str, ...] = (
    "source",
    "batch_id",
    "model_id",
    "prompt_version",
    "validator_version",
    "review_status",
    "reviewed_by",
    "reviewed_at",
)
PROVENANCE_SOURCES: frozenset[str] = frozenset(
    {"retailer_raw", "rule", "ai_proposal", "human"}
)
REVIEW_STATUSES: frozenset[str] = frozenset(
    {
        "proposed",
        "auto_validated",
        "reviewed",
        "quarantined",
        "rejected",
        "rolled_back",
    }
)

# Word tokens: numbers (optionally with a trailing %) or letter runs
# (Unicode letters, diacritics included). Punctuation separates tokens.
_WORD_RE = re.compile(r"\d+(?:[.,]\d+)?%?|[^\W\d_]+")
_NUMBER_RE = re.compile(r"\d+(?:[.,][0-9]+)?")
_BRANCH_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

_SCHEMA_CACHE: dict[str, Any] | None = None


def _schema() -> dict[str, Any]:
    """Read scripts/ai0/schema.json — the single source of truth (cached)."""
    global _SCHEMA_CACHE
    if _SCHEMA_CACHE is None:
        _SCHEMA_CACHE = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    return _SCHEMA_CACHE


@dataclass(frozen=True, slots=True)
class Verdict:
    """The deterministic verdict for ONE proposal against its raw row.

    ``ok`` is True only when EVERY contract rule holds. ``reasons`` are the
    violated rule codes (empty when ok); ``details`` are human-readable
    strings parallel to ``reasons``. ``route`` is where the item goes:
    ``publish_candidate`` (all rules hold), ``rc3_report`` (a
    ``pack_conflict`` — routes to the RC3 report, NOT published) or
    ``quarantined`` (any other failure — a human decides).
    """

    ok: bool
    reasons: tuple[str, ...]
    details: tuple[str, ...]
    route: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fold(text: str) -> str:
    """Case-fold and strip diacritics (the equivalence the #294 tables
    express: ``šećer`` ≡ ``secer``). ``đ`` has no canonical decomposition,
    so it is mapped explicitly."""
    decomposed = unicodedata.normalize("NFD", text.casefold())
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.replace("đ", "d")


def _folded_tokens(text: str) -> list[str]:
    """The word tokens of ``text``, folded (Luna finding 2 on #389: brand
    matching works on token SEQUENCES, not one folded string)."""
    return [_fold(token) for token in _WORD_RE.findall(text)]


def _sequence_in(haystack: list[str], needle: list[str]) -> bool:
    """True when ``needle`` occurs as a contiguous ordered subsequence of
    ``haystack`` (an empty needle never matches — fail-closed)."""
    length = len(needle)
    if length == 0 or length > len(haystack):
        return False
    return any(
        haystack[index : index + length] == needle
        for index in range(len(haystack) - length + 1)
    )


def ean_checksum_ok(ean: object) -> bool:
    """True only for a valid GTIN check digit (standard mod-10).

    Accepts 8, 13 or 14 digit EANs/GTINs. Non-string, non-digit or wrong
    length input is False — never guessed.
    """
    if not isinstance(ean, str):
        return False
    text = ean.strip()
    if not text.isdigit() or len(text) not in (8, 13, 14):
        return False
    body, check = text[:-1], text[-1]
    total = sum(
        int(digit) * (3 if index % 2 == 0 else 1)
        for index, digit in enumerate(reversed(body))
    )
    return (10 - total % 10) % 10 == int(check)


def _raw_numbers(raw_name: object) -> set[Decimal]:
    """The numbers actually present in a raw name (decimal comma/dot)."""
    if not isinstance(raw_name, str):
        return set()
    numbers: set[Decimal] = set()
    for token in _NUMBER_RE.findall(raw_name):
        try:
            numbers.add(Decimal(token.replace(",", ".")))
        except InvalidOperation:
            continue
    return numbers


def _row_brands(row: dict[str, Any]) -> list[str]:
    """The chain brand field's folded WORD TOKENS (#329 aggregates brands
    with ','), empty entries dropped.

    Luna finding 2 on #389 (round 3): token sources must be folded tokens,
    not whole folded brand strings — a single-word alias of a MULTIWORD
    row brand (or a casing difference) has to trace to the brand's tokens.
    """
    raw = row.get("brand")
    if raw is None:
        return []
    if not isinstance(raw, str):
        raw = str(raw)
    tokens: list[str] = []
    for part in raw.split(","):
        tokens.extend(_folded_tokens(part))
    return tokens


def name_is_reformat(
    raw: object, normalised: object, abbrev_table: Mapping[str, str] | None
) -> bool:
    """True only when ``normalised`` is a pure reformatting of ``raw``.

    Every word token must be derivable from a raw word token via case
    folding, diacritic restoration (fold equivalence covers the #294
    diacritics table in both directions) or the reviewed abbreviation
    table (crawler#294): a token that is an abbreviation key expands to
    its reviewed expansion, in EITHER direction (``MLIJ`` ≡ ``mlijeko``).
    Numbers must match exactly. The token MULTISETS must be equal: no new
    word and no dropped raw word — reformatting only. Non-string input,
    or any mismatch, is False (fail-closed).
    """
    if not isinstance(raw, str) or not isinstance(normalised, str):
        return False
    if abbrev_table is not None and not isinstance(abbrev_table, Mapping):
        return False
    expansions: dict[str, str] = {}
    if isinstance(abbrev_table, Mapping):
        for key, expansion in abbrev_table.items():
            if isinstance(key, str) and isinstance(expansion, str):
                folded_key = _fold(key.strip("."))
                if folded_key:
                    expansions[folded_key] = _fold(expansion)

    def canonical(token: str) -> str:
        folded = _fold(token)
        return expansions.get(folded, folded)

    raw_tokens = sorted(canonical(token) for token in _WORD_RE.findall(raw))
    normalised_tokens = sorted(
        canonical(token) for token in _WORD_RE.findall(normalised)
    )
    return raw_tokens == normalised_tokens


def batch_sha256(data: bytes | str) -> str:
    """sha256 hex digest of a batch artifact (amendment [B25]).

    Review approval binds to the exact artifact: a changed byte voids the
    approval, because the digest changes.
    """
    if isinstance(data, str):
        data = data.encode("utf-8")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"batch data must be bytes or str, got {type(data).__name__}")
    return hashlib.sha256(bytes(data)).hexdigest()


# ---------------------------------------------------------------------------
# Rule checks — each returns a list of (reason_code, detail) findings
# ---------------------------------------------------------------------------


def _check_allowlist(proposal: dict[str, Any]) -> list[tuple[str, str]]:
    """[B25]: publishable fields are a CLOSED allowlist — the schema's
    fields plus ``provenance``. Free-text notes / Croatian prose are not
    publishable.

    Luna finding 1 on #389: the allowlist is built from ALL schema
    property names (not only ``required``), so a valid OPTIONAL schema
    field added by a future schema revision is not rejected; anything
    outside the schema + provenance still is.
    """
    allowed = set(_schema()["properties"]) | {"provenance"}
    extra = sorted(key for key in proposal if key not in allowed)
    if extra:
        return [
            (
                "field_not_in_allowlist",
                f"unexpected publishable fields: {extra} — [B25] allowlist "
                "only (schema fields + provenance); no free-text notes",
            )
        ]
    return []


def _check_pack(proposal: dict[str, Any], row: dict[str, Any]) -> list[tuple[str, str]]:
    """Rule 1: pack agrees with canonicalise_pack on the raw row; rule 3:
    unit ∈ {kg, l, kom} with a sane qty."""
    findings: list[tuple[str, str]] = []
    pack = proposal.get("pack")
    if not isinstance(pack, dict):
        findings.append(
            (
                "pack_conflict",
                f"pack must be an object, got {type(pack).__name__}: "
                f"{pack!r} — cannot confirm against the raw row",
            )
        )
        pack = {}
    qty = pack.get("qty")
    unit = pack.get("unit")
    multipack = pack.get("multipack")

    # Rule 3 first: the unit set and qty sanity, independent of the row.
    if not isinstance(unit, str) or _fold(unit) not in VALID_UNITS:
        findings.append(("unit_invalid", f"unit must be one of kg/l/kom, got {unit!r}"))
    else:
        folded_unit = _fold(unit)
        if isinstance(qty, bool) or not isinstance(qty, (int, float)):
            findings.append(("qty_invalid", f"qty must be a number, got {qty!r}"))
        else:
            try:
                quantity = Decimal(str(qty))
            except InvalidOperation:
                quantity = None
            if quantity is None or not quantity.is_finite() or quantity <= 0:
                findings.append(("qty_invalid", f"qty must be positive, got {qty!r}"))
            elif quantity > _UNIT_QTY_MAX[folded_unit]:
                findings.append(
                    (
                        "qty_invalid",
                        f"qty {qty!r} exceeds the plausible retail maximum "
                        f"for {folded_unit} ({_UNIT_QTY_MAX[folded_unit]})",
                    )
                )
            elif folded_unit == "kom" and quantity != quantity.to_integral_value():
                findings.append(("qty_invalid", f"kom qty must be whole, got {qty!r}"))
    if multipack is not None and (
        isinstance(multipack, bool) or not isinstance(multipack, int) or multipack < 1
    ):
        findings.append(
            (
                "multipack_invalid",
                f"multipack must be a positive integer or null, got {multipack!r}",
            )
        )

    # Rule 1: the raw row's canonical pack must AGREE with the asserted
    # pack (fail-closed: an untrusted canonical pack confirms nothing).
    try:
        canonical = canonicalise_pack(
            row.get("raw_name"),
            row.get("quantity"),
            row.get("unit"),
            chain_code=row.get("chain"),
            context=row.get("chain"),
        )
    except Exception as exc:  # canonicalise_pack must never crash the gate
        findings.append(
            (
                "pack_conflict",
                f"canonicalise_pack raised {type(exc).__name__}: {exc} — "
                "cannot confirm the pack against the raw row",
            )
        )
        return findings
    if not canonical.trusted:
        if qty is not None or unit is not None or multipack is not None:
            findings.append(
                (
                    "pack_conflict",
                    "raw row carries no pack evidence "
                    f"(canonical pack untrusted: {canonical!r}) but the "
                    "proposal asserts a pack — fail-closed",
                )
            )
        return findings
    if isinstance(unit, str) and _fold(unit) != canonical.unit_base:
        findings.append(
            (
                "pack_conflict",
                f"unit {unit!r} disagrees with the canonical base unit "
                f"{canonical.unit_base!r} for the raw row",
            )
        )
    if isinstance(qty, (int, float)) and not isinstance(qty, bool):
        try:
            asserted = Decimal(str(qty))
            if multipack is not None and isinstance(multipack, int):
                asserted *= multipack
            size = canonical.size
            if size is not None:
                biggest = max(abs(asserted), abs(size))
                if abs(asserted - size) > biggest * _PACK_AGREE_TOL:
                    findings.append(
                        (
                            "pack_conflict",
                            f"asserted pack total {asserted} disagrees with "
                            f"the canonical pack size {size} of the raw row",
                        )
                    )
        except InvalidOperation:
            findings.append(("pack_conflict", f"unparseable asserted qty {qty!r}"))
    return findings


def _check_ean(row: dict[str, Any]) -> list[tuple[str, str]]:
    """Rule 2: EAN checksum valid (mod-10 / GTIN). The #329 aggregate may
    join distinct EANs with ',' — EVERY part must validate."""
    ean = row.get("ean")
    if ean is None or (isinstance(ean, str) and not ean.strip()):
        return [("ean_missing", "raw row carries no EAN")]
    if not isinstance(ean, str):
        return [("ean_checksum", f"ean must be a string, got {ean!r}")]
    parts = [part.strip() for part in ean.split(",")]
    bad = [part for part in parts if not ean_checksum_ok(part)]
    if bad:
        return [
            (
                "ean_checksum",
                f"EAN check digit invalid for {bad} (full field {ean!r})",
            )
        ]
    return []


def _check_name(proposal: dict[str, Any], row: dict[str, Any]) -> list[tuple[str, str]]:
    """Rule 4: normalised_name tokens ALL derivable from the raw tokens
    (case folding, diacritic restoration, reviewed abbreviation table).
    ANY new word — or dropped word — => reject."""
    normalised = proposal.get("normalised_name")
    tables = load_tables()
    if not name_is_reformat(row.get("raw_name"), normalised, tables.abbrev):
        return [
            (
                "name_not_reformat",
                f"normalised_name {normalised!r} is not a pure reformatting "
                f"of the raw name {row.get('raw_name')!r} — new, dropped or "
                "changed words are not derivable (Qwen never authors "
                "Croatian prose)",
            )
        ]
    return []


def _row_brand_parts(row: dict[str, Any]) -> list[str]:
    """The chain brand field's raw parts (#329 aggregates brands with
    ','), whitespace-stripped; empty entries dropped."""
    raw = row.get("brand")
    if raw is None:
        return []
    if not isinstance(raw, str):
        return [str(raw)]
    return [part.strip() for part in raw.split(",") if part.strip()]


def _check_brand(
    proposal: dict[str, Any], row: dict[str, Any]
) -> list[tuple[str, str]]:
    """Rule 5: brand appears in the raw name or the chain brand field.

    Luna finding 2 on #389: the brand is compared as a token SEQUENCE
    (contiguous, ordered, folded) against the raw name's tokens and
    against each part of the chain brand field — a valid MULTIWORD brand
    present in the source is not rejected, while a hallucinated brand
    still is. Reordered tokens do not match (a brand name is a fixed
    phrase — the conservative reading).
    """
    brand = proposal.get("brand")
    row_brands = _row_brand_parts(row)
    if brand is None:
        if row_brands:
            return [
                (
                    "brand_missing",
                    f"raw row carries brand(s) {row_brands} but the "
                    "proposal dropped it",
                )
            ]
        return []
    if not isinstance(brand, str) or not brand.strip():
        return [("brand_not_in_source", f"brand {brand!r} is not a usable name")]
    brand_tokens = _folded_tokens(brand)
    if not brand_tokens:
        return [
            (
                "brand_not_in_source",
                f"brand {brand!r} carries no word tokens",
            )
        ]
    if _sequence_in(_folded_tokens(str(row.get("raw_name") or "")), brand_tokens):
        return []
    if any(_sequence_in(_folded_tokens(part), brand_tokens) for part in row_brands):
        return []
    return [
        (
            "brand_not_in_source",
            f"brand {brand!r} appears neither in the raw name nor in the "
            "chain brand field — possible hallucination",
        )
    ]


def _check_confidence(proposal: dict[str, Any]) -> list[tuple[str, str]]:
    """Rule 6: confidence ≥ 0.8 (and inside [0, 1])."""
    confidence = proposal.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        return [("low_confidence", f"confidence must be a number, got {confidence!r}")]
    if not (0.0 <= float(confidence) <= 1.0):
        return [
            (
                "low_confidence",
                f"confidence out of range [0, 1]: {confidence!r}",
            )
        ]
    if float(confidence) < _MIN_CONFIDENCE:
        return [
            (
                "low_confidence",
                f"confidence {confidence!r} below the {_MIN_CONFIDENCE} floor",
            )
        ]
    return []


def _check_variant(
    proposal: dict[str, Any], row: dict[str, Any]
) -> list[tuple[str, str]]:
    """Rule 7: count attributes (washes/sheets/pieces) agree with numbers
    actually present in the raw name."""
    variant = proposal.get("variant")
    if not isinstance(variant, dict):
        return [
            (
                "variant_invalid",
                f"variant must be an object, got {type(variant).__name__}",
            )
        ]
    numbers = _raw_numbers(row.get("raw_name"))
    findings: list[tuple[str, str]] = []
    for field in ("washes", "sheets", "pieces"):
        value = variant.get(field)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            findings.append(
                (
                    "count_not_in_raw",
                    f"variant.{field} must be a non-negative integer, got {value!r}",
                )
            )
            continue
        if Decimal(value) not in numbers:
            findings.append(
                (
                    "count_not_in_raw",
                    f"variant.{field}={value} — the number {value} does not "
                    "appear in the raw name",
                )
            )
    return findings


def _check_kind_and_tag(proposal: dict[str, Any]) -> list[tuple[str, str]]:
    """Rule 8 + owner final review 10.12: bucket tag exists in the
    registry; product_kind is from the fixed closed list — ``ambiguous``
    => quarantine, never publish."""
    schema = _schema()
    findings: list[tuple[str, str]] = []
    tags = {tag for tag in schema["properties"]["staple_bucket_tag"]["enum"] if tag}
    tag = proposal.get("staple_bucket_tag")
    # Luna finding 4 on #389: guard the field type before the membership
    # test — an unhashable value must quarantine, never raise.
    if tag is not None and (not isinstance(tag, str) or tag not in tags):
        findings.append(
            ("unknown_bucket_tag", f"staple_bucket_tag {tag!r} not in the registry")
        )
    kinds = set(schema["properties"]["product_kind"]["enum"])
    kind = proposal.get("product_kind")
    if not isinstance(kind, str) or kind not in kinds:
        findings.append(
            ("unknown_product_kind", f"product_kind {kind!r} not in the fixed list")
        )
    elif kind == "ambiguous":
        findings.append(
            (
                "ambiguous_product_kind",
                "ambiguous product kind — quarantine, never publish",
            )
        )
    return findings


def _dictionary_tokens() -> set[str]:
    """The reviewed dictionary: abbreviation keys AND expansions, diacritic
    table keys AND values, keep_case tokens — all folded."""
    tables = load_tables()
    tokens: set[str] = set()
    for mapping in (tables.abbrev, tables.diacritics, tables.chain_tags):
        for key, value in mapping.items():
            tokens.add(_fold(key))
            tokens.add(_fold(value))
    for token in tables.keep_case:
        tokens.add(_fold(token))
    return tokens


def _check_tokens(
    field: str, values: object, row: dict[str, Any], max_words: int
) -> list[tuple[str, str]]:
    """Rule 9 + [B25]: each value is a short token (≤ max_words words),
    never a sentence, and every word is present in the source names or a
    reviewed dictionary; embedded numbers must appear in the raw name.

    Contract rule 9 covers "synonyms/aliases" as ONE rule, so every token
    violation carries the ``synonym_invalid`` code; the ``field`` name only
    refines the human-readable detail.
    """
    if not isinstance(values, list):
        return [("synonym_invalid", f"{field} must be a list of strings")]
    dictionary = _dictionary_tokens()
    raw_tokens = {
        _fold(token) for token in _WORD_RE.findall(str(row.get("raw_name") or ""))
    }
    raw_tokens.update(_row_brands(row))
    numbers = _raw_numbers(row.get("raw_name"))
    findings: list[tuple[str, str]] = []
    for value in values:
        if not isinstance(value, str) or not value.strip():
            findings.append(
                ("synonym_invalid", f"{field} entry {value!r} is not a usable token")
            )
            continue
        words = value.split()
        if len(words) > max_words:
            findings.append(
                (
                    "synonym_invalid",
                    f"{field} entry {value!r} has {len(words)} words (> "
                    f"{max_words}) — a sentence is not publishable",
                )
            )
            continue
        for word in words:
            bare = word.strip(".,%")
            if _NUMBER_RE.fullmatch(bare):
                try:
                    number = Decimal(bare.replace(",", "."))
                except InvalidOperation:
                    number = None
                if number is None or number not in numbers:
                    findings.append(
                        (
                            "synonym_invalid",
                            f"{field} entry {value!r}: number {bare!r} does "
                            "not appear in the raw name",
                        )
                    )
                continue
            folded = _fold(bare)
            if folded and folded not in raw_tokens and folded not in dictionary:
                findings.append(
                    (
                        "synonym_invalid",
                        f"{field} entry {value!r}: token {bare!r} is neither "
                        "in the source names nor in a reviewed dictionary",
                    )
                )
    return findings


def _check_search_exclusions(
    proposal: dict[str, Any], row: dict[str, Any]
) -> list[tuple[str, str]]:
    """Owner final review: search_exclusions is data only — single tokens,
    never prose.

    Luna finding 3 on #389: a single token is not enough — an invented
    product claim must not slip through. Every token must be traceable to
    one of: the source names (raw name tokens, folded), the reviewed
    dictionary (abbreviation keys/expansions, diacritics table,
    keep_case), or the product-kind class list (the fixed ``product_kind``
    enum — the schema describes exclusions as product-kind
    CLASSES/tokens). The schema's illustrative tokens (juice/flavoured/
    scented) are not traceable under the current tables and are
    rejected until a reviewed dictionary addition makes them so (the
    conservative reading).
    """
    values = proposal.get("search_exclusions")
    if not isinstance(values, list):
        return [("search_exclusions_invalid", "search_exclusions must be a list")]
    kinds = {
        _fold(kind)
        for kind in _schema()["properties"]["product_kind"]["enum"]
        if isinstance(kind, str)
    }
    dictionary = _dictionary_tokens()
    source = {
        token for token in _folded_tokens(str(row.get("raw_name") or "")) if token
    }
    source.update(_row_brands(row))
    findings: list[tuple[str, str]] = []
    for value in values:
        if not isinstance(value, str) or not value.strip() or len(value.split()) != 1:
            findings.append(
                (
                    "search_exclusions_invalid",
                    f"search_exclusions entry {value!r} must be a single "
                    "non-empty token",
                )
            )
            continue
        folded = _fold(value.strip(".,%"))
        if folded not in source and folded not in dictionary and folded not in kinds:
            findings.append(
                (
                    "search_exclusions_invalid",
                    f"search_exclusions entry {value!r} is not traceable to "
                    "the source names, the reviewed dictionary or the "
                    "product-kind class list — an invented claim is not "
                    "publishable",
                )
            )
    return findings


def _check_provenance(proposal: dict[str, Any]) -> list[tuple[str, str]]:
    """Owner final review: provenance + review status on every published
    attribute, with fixed enums; ``reviewed`` binds to a reviewer and a
    timestamp."""
    provenance = proposal.get("provenance")
    if not isinstance(provenance, dict):
        return [
            (
                "provenance_invalid",
                f"provenance must be an object, got {type(provenance).__name__}",
            )
        ]
    findings: list[tuple[str, str]] = []
    missing = [key for key in PROVENANCE_FIELDS if key not in provenance]
    if missing:
        findings.append(("provenance_invalid", f"provenance missing fields: {missing}"))
        return findings
    # Luna finding 1 on #389 (round 3): the closed allowlist covers
    # provenance keys too — a free-text key inside provenance is not
    # publishable ([B25] reading extended to the nested object).
    allowed_keys = set(PROVENANCE_FIELDS)
    extra = sorted(key for key in provenance if key not in allowed_keys)
    if extra:
        findings.append(
            (
                "provenance_invalid",
                f"provenance keys outside the closed allowlist: {extra} — "
                "no free-text notes inside provenance",
            )
        )
        return findings
    source = provenance["source"]
    # Luna finding 4 on #389: isinstance guard before the set membership
    # test (unhashable values must quarantine, never raise).
    if not isinstance(source, str) or source not in PROVENANCE_SOURCES:
        findings.append(
            (
                "provenance_invalid",
                f"provenance.source {source!r} not in {sorted(PROVENANCE_SOURCES)}",
            )
        )
    status = provenance["review_status"]
    if not isinstance(status, str) or status not in REVIEW_STATUSES:
        findings.append(
            (
                "provenance_invalid",
                f"provenance.review_status {status!r} not in {sorted(REVIEW_STATUSES)}",
            )
        )
    for key in ("batch_id", "model_id", "prompt_version", "validator_version"):
        value = provenance[key]
        if not isinstance(value, str) or not value.strip():
            findings.append(
                ("provenance_invalid", f"provenance.{key} must be a non-empty string")
            )
    if status == "reviewed":
        for key in ("reviewed_by", "reviewed_at"):
            value = provenance[key]
            if not isinstance(value, str) or not value.strip():
                findings.append(
                    (
                        "provenance_invalid",
                        f"review_status 'reviewed' requires {key}, got {value!r}",
                    )
                )
    return findings


def _check_branch(
    proposal: dict[str, Any], row: dict[str, Any]
) -> list[tuple[str, str]]:
    """Rule 10: clean branch names keep every address token of the raw
    store row (reformatting only) and are valid slugs. Provenance is
    REQUIRED and validated on every branch proposal too (Luna FIX on
    #389): a branch proposal without it must not reach publish_candidate."""
    findings: list[tuple[str, str]] = []
    allowed = {"branch_names", "provenance"}
    extra = sorted(key for key in proposal if key not in allowed)
    if extra:
        findings.append(
            (
                "field_not_in_allowlist",
                f"unexpected fields: {extra} — branch proposals carry only "
                "branch_names (+ provenance)",
            )
        )
    names = proposal.get("branch_names")
    if not isinstance(names, list) or not names:
        return findings + [
            ("branch_slug_invalid", "branch_names must be a non-empty array")
        ]
    address_tokens = {
        _fold(token)
        for token in re.split(r"[^0-9A-Za-zÀ-ž]+", str(row.get("address") or ""))
        if token
    }
    for name in names:
        if not isinstance(name, str) or not _BRANCH_SLUG_RE.match(name):
            findings.append(("branch_slug_invalid", f"invalid branch name: {name!r}"))
            continue
        slug_tokens = {_fold(part) for part in name.split("-")}
        lost = sorted(address_tokens - slug_tokens)
        if lost:
            findings.append(
                (
                    "branch_tokens_lost",
                    f"branch name {name!r} drops address tokens {lost} — "
                    "reformatting only, every address token must survive",
                )
            )
    if "provenance" not in proposal:
        findings.append(
            (
                "provenance_invalid",
                "branch proposal carries no provenance — provenance + "
                "review status are required on EVERY published attribute "
                "(owner final review; Luna FIX on #389)",
            )
        )
    else:
        findings.extend(_check_provenance(proposal))
    return findings


def _check_product(
    proposal: dict[str, Any], row: dict[str, Any]
) -> list[tuple[str, str]]:
    """Every product-mode contract rule, in order."""
    findings: list[tuple[str, str]] = []
    findings.extend(_check_allowlist(proposal))
    findings.extend(_check_pack(proposal, row))
    findings.extend(_check_ean(row))
    findings.extend(_check_name(proposal, row))
    findings.extend(_check_brand(proposal, row))
    findings.extend(_check_confidence(proposal))
    findings.extend(_check_variant(proposal, row))
    findings.extend(_check_kind_and_tag(proposal))
    findings.extend(_check_tokens("synonym", proposal.get("synonyms"), row, 3))
    findings.extend(_check_tokens("brand_alias", proposal.get("brand_aliases"), row, 3))
    findings.extend(_check_search_exclusions(proposal, row))
    findings.extend(_check_provenance(proposal))
    return findings


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def validate(proposal: object, row: object) -> Verdict:
    """The deterministic verdict for ONE AI proposal against its raw row.

    ``proposal`` is the model's JSON object (product schema, or
    ``{"branch_names": [...]}`` for store rows); ``row`` is the raw queue
    row (#329 shape). A proposal PASSES only if EVERY contract rule holds;
    all violated rules are reported (reasons are never short-circuited).
    Routing: ``pack_conflict`` => ``rc3_report`` (NOT published); any other
    failure => ``quarantined`` (a human decides); all hold =>
    ``publish_candidate``. Malformed input fails closed, never raises.
    """
    if not isinstance(proposal, dict):
        return Verdict(
            False,
            ("proposal_invalid",),
            (f"proposal is not a JSON object: {type(proposal).__name__}",),
            ROUTE_QUARANTINE,
        )
    if not isinstance(row, dict):
        return Verdict(
            False,
            ("row_invalid",),
            (f"row is not a JSON object: {type(row).__name__}",),
            ROUTE_QUARANTINE,
        )
    # Luna finding 4 on #389: malformed proposal VALUES must never raise —
    # any exception from a checker becomes a quarantined invalid-input
    # verdict (fail-closed, a human decides).
    try:
        if "branch_names" in proposal:
            findings = _check_branch(proposal, row)
        else:
            findings = _check_product(proposal, row)
    except Exception as exc:  # fail-closed: quarantine, never propagate
        return Verdict(
            False,
            ("proposal_invalid",),
            (
                f"a validator check raised {type(exc).__name__}: {exc} — "
                "malformed proposal input, quarantined for review",
            ),
            ROUTE_QUARANTINE,
        )
    reasons = tuple(code for code, _ in findings)
    details = tuple(detail for _, detail in findings)
    if not findings:
        route = ROUTE_PUBLISH_CANDIDATE
    elif "pack_conflict" in reasons:
        route = ROUTE_RC3_REPORT
    else:
        route = ROUTE_QUARANTINE
    return Verdict(
        ok=not findings,
        reasons=reasons,
        details=details,
        route=route,
    )
