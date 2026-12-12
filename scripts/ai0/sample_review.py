"""AI0-ENRICH#4 (cjena-crawler#332): review-sample packet + ≥98 % gate.

The deterministic validator (#331, ``scripts/ai0/validate.py``) decides,
per item, whether a proposal passes every contract rule. This module is
the HUMAN-REVIEW layer on top of it:

- :func:`make_packet` builds the cross-family review packet per
  chain×category stratum: a ``rate`` (default 2 %) random sample of the
  stratum PLUS EVERY item with confidence in the 0.8–0.9 band (the items
  the validator is least sure about). Output is markdown + JSONL, with a
  sha256 fingerprint of the JSONL bytes — review approval binds to the
  exact artifact (amendment [B25]): a changed byte voids approval.
- :func:`gate` publishes a stratum only if ≥98 % of its reviewed items
  are accepted (exact rational arithmetic at the boundary: 97.9 % does
  NOT publish, 98.0 % MUST) AND every decision is bound to the trusted
  digest: rejected items never publish, and a decision voided by a
  changed (or missing) artifact digest voids its WHOLE stratum's
  publication (Luna finding on #394, head 33694d9) — a stratum can
  never publish without every item validly reviewed. The trusted
  packet's stratum→identity map (``packet_items``) is MANDATORY (Luna
  findings on #394, heads 5d8e62c and 192911b): the decisions must
  cover EXACTLY those items before the threshold is applied — a partial
  set of decisions never publishes a stratum, and a gate call without
  the map fails closed (missing argument / ``None`` → ``ValueError``).
  The map is caller-supplied; the MANDATORY ``packet_jsonl`` artifact
  (Luna finding on #394, head e0fb58fd) binds and verifies it against
  the trusted packet: the gate re-hashes the JSONL and derives the map
  from the artifact — a mismatch fails closed. With the artifact
  mandatory there is NO path that publishes a stratum on an unverified
  map (the omitted-artifact path that once trusted the caller's map
  unverified is closed).

Amendment [B25] (overrides the spec where they differ)
------------------------------------------------------
Publishable fields are a CLOSED allowlist (:data:`PUBLISHABLE_FIELDS`),
projected at TWO levels (Luna finding 2 on #394): top-level keys are
filtered against the allowlist, AND nested structures are projected
against their own closed schemas read from ``scripts/ai0/schema.json``
(``pack`` keeps only qty/unit/multipack; ``variant`` keeps only its
schema keys; list fields keep only entries passing the field's token/
vocabulary rules — Luna finding on #394, head f6ac0be; scalar fields
keep only in-vocabulary strings). Prose or unapproved fields nested INSIDE an allowed
field are dropped — a self-consistent ``pack`` cannot smuggle a
``notes`` key through. Free-text notes and Croatian prose are NOT
publishable. ``branch_names`` is SUSPENDED from the allowlist until an
authoritative approved-branch registry exists (Luna review FIX on #394,
head c52d0c9): the branch-mode pipeline derives names from the
crawler's ACTUAL store rows, so the previous 3-element hard-coded
registry (seeded from fixtures) dropped every valid store-derived
branch; no authoritative registry exists in the repo (searched:
scripts/, service/, data/, tests/, schema.json, the git remote,
enrichment/stores.csv — store codes, not branch slugs), so the safe
default is to drop the field, never to invent a registry. Branch
proposals are still generated and validated upstream (enrich_batch
branch mode, validate.py rule 10) — only this projection stops
carrying the field.

Review approval binds to the exact artifact (amendment [B25], Luna
finding 1 on #394): the binding is NOT self-reported. ``gate`` takes the
TRUSTED packet digest (``packet_sha256``, the ``Packet.sha256`` of the
packet the reviewer actually saw) and compares every ``bound_sha256``
decision against it. A decision whose bound digest differs from the
trusted digest — or a bound decision when no trusted digest was
supplied — is VOID (fail-closed). A changed byte voids approval, and an
approval cannot survive a changed artifact by supplying the new digest
in its own fields. A VOID decision is rejected from the gate input and
voids its WHOLE stratum's publication (Luna finding on #394, head
33694d9): every decision must be bound to the trusted digest before the
stratum is counted, so a stratum can never publish without every item
validly reviewed.

Determinism: ``make_packet(..., seed=s)`` is a pure function of its
inputs — same seed → same packet bytes (JSONL, markdown, sha256). With
``seed=None`` the sample is random (operator runs). No DB, no network,
no clock anywhere in this module.

Input shapes
------------
``validated`` is an iterable of mappings, one per validated item (the
shape ``validate()`` + the #329 row produce): required keys ``chain``,
``category``, ``confidence`` (or nested under ``proposal``), a routing
verdict (``route``/``verdict``/``status``) and an identity (``work_key``
or ``key``). ``raw_name`` and ``proposal`` are optional review context.
Malformed entries raise ``ValueError`` — fail-closed, never silently
dropped.

``decisions`` is an iterable of mappings with ``stratum`` (the
unambiguous JSON-tuple key ``[chain, category]`` :func:`make_packet`
emits — Luna round-6 finding on #394, head 889e7891), a boolean
``accepted``, a non-empty ``identity`` (the reviewed item's key, unique
within a stratum — Luna finding on #394) and a ``bound_sha256`` — the
digest of the packet artifact the approval was granted against. Amendment
[B25] binding (Luna findings on #394, tightened at head 12a23bf): EVERY
decision must be bound — :func:`gate` takes the TRUSTED packet digest
(``packet_sha256``) and voids any decision whose ``bound_sha256``
differs from it, or that carries no binding at all (fail-closed; the
earlier "unbound legacy decisions stand" contract is retired). An
invalidly bound decision voids its WHOLE stratum's publication (Luna
finding on #394, head 33694d9). The decision's own fields are never
trusted as the binding target.
"""

from __future__ import annotations

import json
import math
import random
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from scripts.ai0.validate import VALID_UNITS, batch_sha256

__all__ = [
    "DEFAULT_RATE",
    "GATE_THRESHOLD",
    "LOW_CONFIDENCE_BAND",
    "PUBLISHABLE_FIELDS",
    "SAMPLE_REVIEW_VERSION",
    "Packet",
    "gate",
    "make_packet",
]

#: Stamp recorded on every review packet (approval binds to the artifact).
#: v2: the tightened gate contract — every decision must be bound to the
#: trusted digest before the stratum is counted (Luna finding on #394,
#: head 33694d9); an invalidly bound decision voids the stratum.
#: v3: make_packet rejects duplicate item identities within a stratum
#: before sampling (Luna finding on #394, head c9110ef).
#: v4: the Markdown render escapes untrusted chain/category values
#: (Luna finding on #394, head 3b531aa).
#: v5: ``branch_names`` entries must be members of the approved branch
#: registry (then ``APPROVED_BRANCHES``), not just valid slugs (Luna
#: finding on #394, head d8e48c8). SUPERSEDED by v14: the hard-coded
#: registry dropped valid store-derived branches, so the field is
#: suspended from the allowlist until an authoritative registry exists.
#: v6: ``gate`` requires the decisions to cover EXACTLY the trusted
#: packet's items (``packet_items`` stratum→identity map) before the
#: threshold is applied (Luna finding on #394, head 5d8e62c).
#: v7: ``packet_items`` is MANDATORY for ``gate`` — a stratum can never
#: publish without exact identity coverage of the trusted packet; a
#: missing map fails closed at the signature, ``None`` fails closed
#: with ``ValueError`` (Luna round-5 finding on #394, head 192911b).
#: v8: the stratum key is an unambiguous JSON tuple ``[chain, category]``
#: instead of the ``chain|category`` join — when either value contained
#: ``|`` two DISTINCT strata produced the SAME key and merged, mixing
#: their review decisions (Luna round-6 finding on #394, head 889e7891).
#: The SAME encoding is used consistently in BOTH directions: the packet
#: output (JSONL ``stratum`` field, ``Packet.strata``, markdown summary)
#: and the gate input (decision ``stratum`` and ``packet_items`` keys
#: are compared against the packet's keys — the operator copies them
#: verbatim, so both sides share one encoding).
#: v9: the stratum key preserves the ``category=None`` vs ``category=""``
#: distinction — the former ``category or ""`` coercion merged two
#: DISTINCT strata into one key, mixing their items and review decisions
#: (Luna round-7 finding on #394, head 8db62d7b). JSON encoding naturally
#: keeps ``null`` distinct from ``""``, so the category is encoded as-is.
#: v10: nested numeric schema fields reject non-finite floats — ``NaN`` /
#: ``Infinity`` satisfy the ``number``/``integer`` TYPE but are not valid
#: JSON, so ``json.dumps`` would emit the bare tokens into the packet and
#: publishable data; ``math.isfinite`` rejects them before retention
#: (Luna round-8 finding on #394, head 819712b).
#: v11: ``raw_name`` review context is restricted to string/null and JSONL
#: serialization rejects any non-standard numeric constant (Luna round-9
#: finding on #394, head aba507c).
#: v12: the Markdown render HTML-encodes backticks as ``&#96;`` instead of
#: backslash-escaping them — a backslash does not escape a backtick inside
#: a code span (CommonMark §2.4), so the old backslash escape let untrusted
#: chain/category data close the code span and inject Markdown, including
#: a link (Luna finding on #394, head 3067746). Rendering-only: the JSONL
#: bytes (and thus the approval-bound digest) are unchanged.
#: v13: nested numeric fields are checked against the schema's NUMERIC
#: constraints (``minimum`` / ``exclusiveMinimum`` / ``maximum`` /
#: ``exclusiveMaximum``) before retention — an invalid pack quantity or
#: multipack count (e.g. ``qty=-1``, ``multipack=0``) passes the TYPE
#: check but is semantically wrong and reached ``publishable``,
#: misstating the product units. The bounds are declared in
#: ``scripts/ai0/schema.json`` (the single source of truth), grounded in
#: validate.py rule 3 (qty > 0; multipack >= 1) (Luna finding on #394,
#: issue #332).
#: v14: ``branch_names`` is SUSPENDED from the publishable allowlist
#: until an authoritative approved-branch registry exists (Luna review
#: FIX on #394, head c52d0c9, issue #332). The v5 registry was a 3-
#: element hard-coded set seeded from the pipeline's own fixtures, but
#: branch mode derives names from the crawler's ACTUAL store rows (the
#: queue carries every distinct store — hundreds), so valid branches
#: outside the three disappeared from publishable output. No
#: authoritative registry exists in the repo (verified by search: no
#: approved-branch list in scripts/, service/, data/, tests/,
#: schema.json, the git remote, or enrichment/stores.csv — which holds
#: store codes, not branch slugs), so the field is dropped, not
#: re-seeded: inventing a registry is refused. Branch proposals are
#: still generated and validated upstream; only the packet/gate
#: projection stops carrying the field.
SAMPLE_REVIEW_VERSION = "15"

_SCHEMA_PATH = Path(__file__).resolve().parent / "schema.json"
_SCHEMA_CACHE: dict[str, Any] | None = None

#: Default random-sample rate per stratum: 2 %.
DEFAULT_RATE = 0.02

#: The low-confidence band, INCLUSIVE on both ends: every item with
#: confidence in [0.8, 0.9] is reviewed regardless of the random sample.
LOW_CONFIDENCE_BAND: tuple[float, float] = (0.8, 0.9)

#: The publish gate: a stratum publishes only when ≥98 % of its reviewed
#: items are accepted AND every decision is bound to the trusted digest
#: (an invalidly bound decision voids the stratum — Luna finding on
#: #394, head 33694d9). Exact rational arithmetic — at the boundary
#: 97.9 % does NOT publish, 98.0 % MUST.
GATE_THRESHOLD = Fraction(98, 100)

#: [B25] The CLOSED allowlist of publishable fields. Every entry is a
#: closed-structure field (numbers, registry tags, or token lists the
#: validator has already traced to the source names or a reviewed
#: dictionary). Free-text notes and Croatian prose are NOT publishable.
#: ``branch_names`` is SUSPENDED from the allowlist (Luna review FIX on
#: #394, head c52d0c9, issue #332): the v5 hard-coded 3-element registry
#: dropped valid store-derived branches (branch mode names them from the
#: crawler's ACTUAL store rows), and no authoritative approved-branch
#: registry exists in the repo to validate against. When one becomes
#: available, re-add the field validated against THAT registry — never
#: re-seed a hard-coded list from fixtures.
PUBLISHABLE_FIELDS: frozenset[str] = frozenset(
    {
        "normalised_name",
        "brand",
        "category",
        "pack",
        "variant",
        "staple_bucket_tag",
        "product_kind",
        "synonyms",
        "brand_aliases",
        "search_exclusions",
    }
)


@dataclass(frozen=True, slots=True)
class Packet:
    """One review packet.

    ``jsonl``/``markdown`` are the review artifacts; ``sha256`` is the
    fingerprint of the JSONL bytes (amendment [B25]: approval binds to
    the exact artifact, a changed byte voids approval). ``strata`` are
    the chain×category keys, sorted; ``seed`` is the seed the sample was
    drawn with (None = random).
    """

    markdown: str
    jsonl: str
    sha256: str
    strata: tuple[str, ...]
    seed: int | None


def _stratum_key(chain: str, category: str | None) -> str:
    """The stratum key as an unambiguous JSON tuple ``[chain, category]``
    (Luna round-6 finding on #394, head 889e7891): the former
    ``chain|category`` join collided when either value contained ``|`` —
    chain ``spar|zagreb`` + category ``centar`` and chain ``spar`` +
    category ``zagreb|centar`` both yielded ``spar|zagreb|centar``,
    merging two DISTINCT strata into one and mixing their review
    decisions. A JSON tuple is injective over (chain, category): distinct
    pairs always produce distinct keys, and quotes/newlines/control
    characters inside a value are escaped by ``json.dumps``, so the key
    stays a single unambiguous token. The SAME encoding flows into the
    packet output (JSONL ``stratum`` field, ``Packet.strata``, markdown
    summary) and the gate input (decision ``stratum`` and ``packet_items``
    keys are compared against these keys). ``ensure_ascii=False`` and the
    compact separators match the JSONL record serialization. Luna
    round-7 finding on #394 (head 8db62d7b): the category was coerced
    with ``category or ""``, so ``category=None`` and ``category=""``
    produced the SAME key and their items/review decisions merged across
    two DISTINCT strata. JSON encoding naturally keeps ``null`` distinct
    from ``""``, so the category is encoded as-is and the distinction is
    preserved (a blank ``""`` category is valid per the schema — it is a
    string, not "unknown" — so it is kept, not rejected)."""
    return json.dumps([chain, category], ensure_ascii=False, separators=(",", ":"))


def _markdown_escape(text: str) -> str:
    """Escape an untrusted value for inline Markdown rendering (Luna
    finding on #394, head 3b531aa): backslashes first (so the escapes
    themselves cannot be forged), then ``&``/``<``/``>`` as HTML entities
    (a raw tag cannot render), then backticks as ``&#96;``, then newlines
    as a literal ``\\n`` (cannot break the summary bullet into a new
    injected line). RENDERING ONLY — the JSONL data keeps the raw values.

    Luna finding on #394 (head 3067746): the earlier escape emitted a
    backslash before each backtick, but CommonMark does NOT
    process backslash escapes inside code spans (spec §2.4: "Backslash
    escapes do not work in code blocks, code spans, autolinks, or raw
    HTML"), so the raw backtick still CLOSED the code span and untrusted
    chain/category data could inject Markdown — including a link — into
    the summary outside the span. The backtick is therefore HTML-encoded
    as ``&#96;``: entity/character references are literal text inside code
    spans (spec §2.5), so the encoded form renders inertly and NO raw
    backtick remains in the value — the span cannot be closed by the
    value under any CommonMark-conform renderer. ORDER MATTERS: ``&`` is
    entity-encoded BEFORE the ``&#96;`` entity is introduced, so the
    entity's own ``&`` is not double-encoded."""
    return (
        text.replace("\\", "\\\\")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("`", "&#96;")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def _require_entry(entry: object, index: int) -> Mapping[str, Any]:
    if not isinstance(entry, Mapping):
        raise ValueError(f"validated entry #{index} is not a mapping: {entry!r}")
    return entry


def _entry_field(entry: Mapping[str, Any], name: str) -> Any:
    """A field from the entry, or from its nested ``proposal``."""
    if name in entry:
        return entry[name]
    proposal = entry.get("proposal")
    if isinstance(proposal, Mapping) and name in proposal:
        return proposal[name]
    return None


def _parse_entry(entry: object, index: int) -> dict[str, Any]:
    """Validate one entry and extract its review fields. Fail-closed:
    anything malformed raises ValueError."""
    raw = _require_entry(entry, index)
    chain = raw.get("chain")
    if not isinstance(chain, str) or not chain.strip():
        raise ValueError(f"validated entry #{index}: chain must be a non-empty string")
    category = raw.get("category")
    if category is not None and not isinstance(category, str):
        raise ValueError(f"validated entry #{index}: category must be a string or null")
    confidence = _entry_field(raw, "confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ValueError(
            f"validated entry #{index}: confidence must be a number, got {confidence!r}"
        )
    if not (0.0 <= float(confidence) <= 1.0):
        raise ValueError(
            f"validated entry #{index}: confidence out of range [0, 1]: {confidence!r}"
        )
    identity = raw.get("work_key") or raw.get("key")
    if not isinstance(identity, str) or not identity.strip():
        raise ValueError(
            f"validated entry #{index}: identity (work_key or key) must be "
            "a non-empty string"
        )
    route = raw.get("route")
    if route is None:
        verdict = raw.get("verdict")
        if hasattr(verdict, "route"):  # validate.Verdict
            route = verdict.route
        elif isinstance(verdict, Mapping):
            route = verdict.get("route")
        elif isinstance(verdict, str):
            route = verdict
    if route is None:
        route = raw.get("status")
    if route is None:
        route = "unknown"
    proposal = raw.get("proposal")
    if proposal is not None and not isinstance(proposal, Mapping):
        raise ValueError(
            f"validated entry #{index}: proposal must be a mapping or null"
        )
    raw_name = raw.get("raw_name")
    if raw_name is not None and not isinstance(raw_name, str):
        raise ValueError(f"validated entry #{index}: raw_name must be a string or null")
    return {
        "chain": chain,
        "category": category,
        "confidence": float(confidence),
        "identity": identity,
        "route": str(route),
        "raw_name": raw_name,
        "proposal": proposal,
    }


def _schema() -> dict[str, Any]:
    """Read scripts/ai0/schema.json — the single source of truth for the
    nested closed schemas (same file validate.py reads)."""
    global _SCHEMA_CACHE
    if _SCHEMA_CACHE is None:
        _SCHEMA_CACHE = json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))
    return _SCHEMA_CACHE


# [B25] Luna finding 2 on #394: the allowlist projects at TWO levels.
# Top-level keys are filtered against PUBLISHABLE_FIELDS; nested values
# are filtered against their own closed shapes, read from schema.json:
# ``pack``/``variant`` keep only their schema keys, list fields keep only
# entries passing the field's token/vocabulary rules (Luna finding on
# #394, head f6ac0be), scalar fields keep only in-vocabulary strings (or
# null). Anything
# else nested inside an allowed field is prose and is dropped.
_LIST_FIELDS: frozenset[str] = frozenset(
    {"synonyms", "brand_aliases", "search_exclusions"}
)
_NESTED_DICT_FIELDS: frozenset[str] = frozenset({"pack", "variant"})
_SCALAR_FIELDS: frozenset[str] = frozenset(
    {"normalised_name", "brand", "category", "staple_bucket_tag", "product_kind"}
)

#: Luna finding on #394 (head 052e906): nested values must satisfy their
#: schema TYPE and scalar CONTENT. A JSON-Schema type name maps to the
#: Python check(s) below; ``bool`` is excluded from ``number``/``integer``
#: (JSON Schema treats booleans as their own type, Python does not).
_JSON_TYPE_CHECKS: dict[str, tuple[type, ...]] = {
    "number": (int, float),
    "integer": (int,),
    "string": (str,),
    "boolean": (bool,),
}


def _schema_types(sub_schema: Mapping[str, Any]) -> list[str]:
    """The declared JSON types of a sub-schema as a list (``"string"``
    and ``["string", "null"]`` both supported); an absent/unknown ``type``
    yields an empty list (fail-closed: nothing matches)."""
    types = sub_schema.get("type")
    if isinstance(types, list):
        return list(types)
    return [types] if isinstance(types, str) else []


def _numeric_bounds_ok(value: object, sub_schema: Mapping[str, Any]) -> bool:
    """Luna finding on #394 (issue #332): a nested numeric value must
    ALSO satisfy every numeric constraint the schema declares — the TYPE
    alone is not a bound. ``qty=-1`` passes the ``number`` type but is
    semantically wrong and would reach ``publishable``, misstating the
    product units. The bounds live in ``scripts/ai0/schema.json`` (the
    single source of truth), grounded in validate.py rule 3: ``qty`` must
    be positive (``exclusiveMinimum: 0``) and ``multipack`` a positive
    integer or null (``minimum: 1``). A constraint keyword that is absent
    imposes no limit; a non-numeric constraint value is ignored (the
    schema is a trusted repo file); numeric constraints bind numbers only
    (booleans never count as numbers)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return True  # numeric constraints bind numbers only
    minimum = sub_schema.get("minimum")
    if isinstance(minimum, (int, float)) and not isinstance(minimum, bool):
        if value < minimum:
            return False
    exclusive_minimum = sub_schema.get("exclusiveMinimum")
    if isinstance(exclusive_minimum, (int, float)) and not isinstance(
        exclusive_minimum, bool
    ):
        if value <= exclusive_minimum:
            return False
    maximum = sub_schema.get("maximum")
    if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
        if value > maximum:
            return False
    exclusive_maximum = sub_schema.get("exclusiveMaximum")
    if isinstance(exclusive_maximum, (int, float)) and not isinstance(
        exclusive_maximum, bool
    ):
        if value >= exclusive_maximum:
            return False
    return True


def _nested_value_ok(
    sub_key: str, sub_value: Any, sub_schema: Mapping[str, Any]
) -> bool:
    """True only when ``sub_value`` satisfies EVERY schema constraint of
    the nested field AND its scalar content:

    - type: the value is an instance of at least one listed JSON type
      (``null`` is its own type; booleans never count as numbers);
    - content (numbers): a FINITE number — ``NaN``/``Infinity`` satisfy
      the type but are not valid JSON, so they are rejected before being
      retained (Luna round-8 finding on #394);
    - content (numbers): every numeric constraint the sub-schema declares
      (``minimum`` / ``exclusiveMinimum`` / ``maximum`` /
      ``exclusiveMaximum``) — an out-of-range value (``qty=-1``,
      ``multipack=0``) is rejected before retention (Luna finding on
      #394, issue #332);
    - content (strings): a single token (≤3 words, the contract rule 9
      token rule — a sentence is not publishable) and, for ``unit``, a
      member of the closed unit set {kg, l, kom} (validate.py rule 3).
    """
    if sub_value is None:
        return "null" in _schema_types(sub_schema)
    for json_type in _schema_types(sub_schema):
        py_types = _JSON_TYPE_CHECKS.get(json_type)
        if py_types is None:
            continue  # "null" handled above; unknown types fail-closed
        if isinstance(sub_value, py_types) and not (
            json_type in ("number", "integer") and isinstance(sub_value, bool)
        ):
            # Luna round-8 finding on #394 (head 819712b): a non-finite
            # float (NaN / Infinity) satisfies the number/integer TYPE but
            # is not valid JSON — json.dumps emits the bare tokens NaN /
            # Infinity, which no strict parser accepts. Reject it here so it
            # is never retained in the packet / publishable data.
            if json_type in ("number", "integer") and not math.isfinite(sub_value):
                return False
            # Luna finding on #394 (issue #332): enforce the schema's
            # numeric constraints (minimum/exclusiveMinimum/maximum/
            # exclusiveMaximum) before the value is retained.
            if json_type in ("number", "integer") and not _numeric_bounds_ok(
                sub_value, sub_schema
            ):
                return False
            if json_type == "string":
                # The shared token rule (contract rule 9), then the
                # closed unit set (validate.py rule 3).
                if not _token_ok(sub_value, 3):
                    return False
                if sub_key == "unit" and sub_value not in VALID_UNITS:
                    return False
            return True
    return False


#: Luna finding 1 on #394 (head 301bb6e): scalar fields are validated
#: against their allowed vocabulary/token rules before copying.
#: Markup characters (HTML/markdown/URL syntax) never belong in a
#: publishable name, brand or category.
_MARKUP_CHARS: frozenset[str] = frozenset("<>*_[]{}|`")
#: Word-count caps per scalar field: product names may run a little long,
#: brands and categories are short tokens (the contract rule 9 spirit: a
#: sentence is not publishable).
_SCALAR_WORD_MAX: dict[str, int] = {
    "normalised_name": 8,
    "brand": 3,
    "category": 3,
}
#: Luna finding on #394 (head f6ac0be): LIST entries are validated with
#: the SAME token rules, per field: synonyms/aliases are short tokens
#: (contract rule 9: ≤3 words, never sentences); search_exclusions are
#: data-only SINGLE tokens (owner final review). ``branch_names`` is no
#: longer a publishable list field (suspended until an authoritative
#: approved-branch registry exists — Luna review FIX on #394, head
#: c52d0c9); its slug rule (validate.py rule 10:
#: ``^[a-z0-9]+(?:-[a-z0-9]+)*$``) still applies upstream, in validate.py.
_LIST_WORD_MAX: dict[str, int] = {
    "synonyms": 3,
    "brand_aliases": 3,
    "search_exclusions": 1,
}


def _token_ok(value: object, word_max: int) -> bool:
    """The shared token rule (contract rule 9 / [B25]): a non-empty
    string, free of markup characters (HTML/markdown/URL syntax), within
    ``word_max`` words. Used by scalar fields, nested string values and
    list entries alike — one rule set, applied per field."""
    if not isinstance(value, str) or not value.strip():
        return False
    if any(ch in value for ch in _MARKUP_CHARS) or "://" in value:
        return False
    return len(value.split()) <= word_max


def _list_entry_ok(field: str, entry: object) -> bool:
    """True only when a list entry satisfies its field's rules (Luna
    finding on #394, head f6ac0be): the entry is a token under
    :func:`_token_ok` with the field's word cap. Invalid entries are
    dropped; valid ones stay. (``branch_names`` used to have a registry
    special case; the field is suspended from the allowlist until an
    authoritative approved-branch registry exists — Luna review FIX on
    #394, head c52d0c9 — so no special case remains here.)"""
    word_max = _LIST_WORD_MAX.get(field)
    if word_max is None:
        return False  # an unknown list field fails closed
    return _token_ok(entry, word_max)


def _scalar_value_ok(key: str, value: object, schema: dict[str, Any]) -> bool:
    """True only when a scalar publishable field passes its content
    rules (Luna finding 1 on #394):

    - ``product_kind``: in the schema's closed enum, and NOT
      ``ambiguous`` (validate.py rule 8: ambiguous => quarantine, never
      publish);
    - ``staple_bucket_tag``: in the fixed bucket registry (or null);
    - ``normalised_name``/``brand``/``category``: a non-empty string
      with no markup characters (``<``/``>``/``*``/``_``/backtick/braces/
      ``|``/URL ``://``) and within the field's word cap — prose and
      markup are not publishable.
    """
    if value is None:
        # Null is publishable only where the schema allows it (the
        # registry tag and the optional name/brand/category fields).
        types = schema["properties"][key].get("type")
        if not isinstance(types, list):
            types = [types] if isinstance(types, str) else []
        return "null" in types
    if key == "product_kind":
        if not isinstance(value, str):
            return False
        kinds = schema["properties"]["product_kind"]["enum"]
        return value in kinds and value != "ambiguous"
    if key == "staple_bucket_tag":
        if not isinstance(value, str):
            return False
        tags = schema["properties"]["staple_bucket_tag"]["enum"]
        return value in tags
    cap = _SCALAR_WORD_MAX.get(key)
    if cap is None:
        return False  # an unknown scalar field fails closed
    return _token_ok(value, cap)


def _project_publishable(proposal: Mapping[str, Any] | None) -> dict[str, Any]:
    """[B25]: project a proposal onto the CLOSED allowlist — at BOTH the
    top level and inside nested structures (Luna finding 2 on #394).

    Top level: only :data:`PUBLISHABLE_FIELDS` keys survive. Nested:
    ``pack``/``variant`` keep only their schema.json keys WHOSE VALUES
    satisfy the schema type AND the scalar content rules (Luna finding
    on #394, head 052e906 — a malformed quantity or prose in an allowed
    key is dropped, not copied through) AND the schema's numeric
    constraints (Luna finding on #394, issue #332 — ``qty=-1`` or
    ``multipack=0`` passes the type check but is out of range and is
    dropped, not copied through); list fields keep only entries
    passing the field's token/vocabulary rules (Luna finding on #394,
    head f6ac0be); scalar fields keep only in-vocabulary strings or
    null. ``branch_names`` is suspended from the allowlist until an
    authoritative approved-branch registry exists (Luna review FIX on
    #394, head c52d0c9 — the hard-coded 3-element registry dropped
    valid store-derived branches), so it is never projected.
    Free-text notes or
    Croatian prose nested INSIDE an allowed field are dropped — a
    self-consistent ``pack`` cannot smuggle a ``notes`` key through. A
    field whose value has the wrong shape entirely is dropped too
    (fail-closed): the projection never carries unapproved content.
    """
    if proposal is None:
        return {}
    schema = _schema()
    projected: dict[str, Any] = {}
    for key, value in proposal.items():
        if key not in PUBLISHABLE_FIELDS:
            continue  # top-level free text / unapproved field
        if key in _NESTED_DICT_FIELDS:
            if not isinstance(value, Mapping):
                continue  # wrong shape entirely — drop, fail-closed
            properties = schema["properties"][key]["properties"]
            kept: dict[str, Any] = {}
            for sub, sub_value in value.items():
                sub_schema = properties.get(sub)
                if sub_schema is None:
                    continue  # unapproved nested key
                # Luna finding on #394 (issue #332): the FULL sub-schema is
                # passed so the projection enforces the schema's numeric
                # constraints (minimum/exclusiveMinimum/maximum/
                # exclusiveMaximum) as well as the type — the schema is the
                # single source of truth and is actually applied.
                if _nested_value_ok(sub, sub_value, sub_schema):
                    kept[sub] = sub_value
            projected[key] = kept
        elif key in _LIST_FIELDS:
            if not isinstance(value, list):
                continue
            # Luna finding on #394 (head f6ac0be): each entry is validated
            # against the field's token/vocabulary rules; invalid entries
            # are dropped (fail-closed), valid ones stay.
            entries = [entry for entry in value if _list_entry_ok(key, entry)]
            if entries:
                projected[key] = entries
        elif key in _SCALAR_FIELDS:
            if _scalar_value_ok(key, value, schema):
                projected[key] = value
        # A PUBLISHABLE_FIELDS key with an unrecognised shape is dropped.
    return projected


def _in_band(confidence: float) -> bool:
    low, high = LOW_CONFIDENCE_BAND
    return low <= confidence <= high


def make_packet(
    validated: Iterable[object],
    rate: float = DEFAULT_RATE,
    seed: int | None = None,
) -> Packet:
    """Build the review packet: per chain×category stratum, a ``rate``
    random sample PLUS every item with confidence in the 0.8–0.9 band.

    The random sample size per stratum is ``max(1, floor(rate * n))`` —
    every non-empty stratum contributes at least one random item. With
    ``seed`` set the selection (and therefore the packet bytes) is
    deterministic: same seed → same bytes. Returns a :class:`Packet`
    whose ``sha256`` fingerprints the JSONL bytes.

    Item identities must be UNIQUE within a stratum (Luna finding on
    #394, head c9110ef): a duplicate identity inside one stratum raises
    ``ValueError`` BEFORE sampling — sampling by identity would collapse
    duplicates and the packet could carry duplicate review items. The
    same identity in two DIFFERENT strata is allowed (two distinct
    reviews; mirrors the gate's per-stratum uniqueness contract).
    """
    if isinstance(rate, bool) or not isinstance(rate, (int, float)):
        raise ValueError(f"rate must be a number, got {rate!r}")
    if not (0.0 < float(rate) <= 1.0):
        raise ValueError(f"rate must be in (0, 1], got {rate!r}")
    if seed is not None and (isinstance(seed, bool) or not isinstance(seed, int)):
        raise ValueError(f"seed must be an integer or null, got {seed!r}")

    entries = [_parse_entry(entry, index) for index, entry in enumerate(validated)]
    rng = random.Random(seed)

    strata: dict[str, list[dict[str, Any]]] = {}
    seen_identities: dict[str, set[str]] = {}
    for entry in entries:
        key = _stratum_key(entry["chain"], entry["category"])
        # Luna finding on #394 (head c9110ef): identity uniqueness is
        # validated WITHIN each stratum BEFORE sampling — sampling by
        # identity collapses duplicates in ``selected_ids`` (keyed by
        # identity), so one sampled identity could include multiple rows
        # and the packet would carry duplicate review items. Fail-closed:
        # a duplicate inside one stratum raises ValueError. The SAME
        # identity in two DIFFERENT strata is two distinct reviews (the
        # gate's per-stratum uniqueness contract applies here too).
        identities = seen_identities.setdefault(key, set())
        if entry["identity"] in identities:
            raise ValueError(
                f"validated entry: duplicate identity {entry['identity']!r} in "
                f"stratum {key!r} — items must be DISTINCT within a stratum; "
                "duplicates are rejected before sampling"
            )
        identities.add(entry["identity"])
        strata.setdefault(key, []).append(entry)

    jsonl_lines: list[str] = []
    stratum_summary: list[str] = []
    for key in sorted(strata):
        items = sorted(strata[key], key=lambda item: item["identity"])
        n = len(items)
        sample_size = max(1, math.floor(float(rate) * n))
        sampled_ids = {item["identity"] for item in rng.sample(items, sample_size)}
        selected_ids: dict[str, list[str]] = {}
        for item in items:
            reasons: list[str] = []
            if item["identity"] in sampled_ids:
                reasons.append("random")
            if _in_band(item["confidence"]):
                reasons.append("low_confidence")
            if reasons:
                selected_ids[item["identity"]] = reasons
        for item in items:
            if item["identity"] not in selected_ids:
                continue
            reasons = selected_ids[item["identity"]]
            record = {
                "stratum": key,
                "chain": item["chain"],
                "category": item["category"],
                "identity": item["identity"],
                "confidence": item["confidence"],
                "route": item["route"],
                "selected_by": reasons,
                "review_context": {"raw_name": item["raw_name"]},
                "publishable": _project_publishable(item["proposal"]),
            }
            jsonl_lines.append(
                json.dumps(
                    record,
                    sort_keys=True,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                )
            )
        stratum_summary.append(
            # Luna finding on #394 (head 3b531aa): the stratum key is
            # untrusted (chain/category come from the data) — escape it
            # for the Markdown render; the JSONL keeps the raw key.
            f"- `{_markdown_escape(key)}`: {n} validated, {len(selected_ids)} selected "
            f"({len(sampled_ids)} random, "
            f"{sum(1 for i in items if _in_band(i['confidence']))} low-confidence)"
        )

    jsonl = "".join(line + "\n" for line in jsonl_lines)
    digest = batch_sha256(jsonl.encode("utf-8"))
    markdown = "\n".join(
        [
            f"# AI-0 review packet (sample_review v{SAMPLE_REVIEW_VERSION})",
            "",
            f"- rate: {rate} (random sample per stratum)",
            f"- low-confidence band: {LOW_CONFIDENCE_BAND[0]}–{LOW_CONFIDENCE_BAND[1]} (inclusive)",
            f"- seed: {seed if seed is not None else 'none (random run)'}",
            f"- strata: {len(strata)}; items selected: {len(jsonl_lines)}",
            f"- artifact sha256 (JSONL bytes): {digest}",
            f"- publish gate: a stratum publishes only at ≥{float(GATE_THRESHOLD):.0%} "
            "accepted AND every decision bound to this digest — an "
            "invalidly bound (or unbound) decision voids the stratum",
            "- [B25]: approval binds to the exact artifact — a changed byte voids it",
            "",
            *stratum_summary,
            "",
        ]
    )
    return Packet(
        markdown=markdown,
        jsonl=jsonl,
        sha256=digest,
        strata=tuple(sorted(strata)),
        seed=seed,
    )


def _decision_binding_ok(
    decision: Mapping[str, Any], trusted_digest: str | None
) -> bool:
    """[B25] Luna finding on #394 (head 12a23bf): EVERY decision must be
    bound to the trusted artifact digest. A decision is valid only when
    it carries a ``bound_sha256`` and the TRUSTED packet digest passed
    into :func:`gate` equals it. An UNBOUND decision (no ``bound_sha256``
    at all) VOIDs — an approval never bound to an artifact can survive a
    changed packet; the earlier round's "unbound legacy decisions stand"
    contract is tightened here. A bound decision that differs from the
    trusted digest, or that arrives with no trusted digest to check
    against, voids as before (fail-closed) — and, per Luna finding on
    #394 (head 33694d9), an invalidly bound decision is rejected from
    the gate input: it voids its WHOLE stratum's publication, so a
    stratum can never publish without every item validly reviewed."""
    bound = decision.get("bound_sha256")
    return (
        isinstance(bound, str)
        and bound != ""
        and isinstance(trusted_digest, str)
        and trusted_digest != ""
        and bound == trusted_digest
    )


#: Luna finding 2 on #394 (head 301bb6e): the gate's published record
#: carries ONLY these explicitly approved fields (plus ``publishable``
#: when the decision carries a proposal, projected through the same
#: closed allowlist make_packet uses). Free-text notes, reviewer extras
#: and unapproved proposals never ride along AS-IS.
_APPROVED_DECISION_FIELDS: tuple[str, ...] = (
    "stratum",
    "identity",
    "accepted",
    "bound_sha256",
)


def _published_decision(item: Mapping[str, Any]) -> dict[str, Any]:
    """Project one accepted, binding-valid decision onto the approved
    fields (Luna finding 2 on #394). ``bound_sha256`` is present by
    construction (the binding check requires it); a ``proposal`` is
    projected through the closed allowlist into ``publishable``."""
    record = {key: item[key] for key in _APPROVED_DECISION_FIELDS if key in item}
    if "proposal" in item:
        record["publishable"] = _project_publishable(item["proposal"])
    return record


def _reject_json_constant(name: str) -> float:
    """``json.loads`` ``parse_constant`` handler (Luna finding 3 on
    #394, re-review of head 9cdb6dee): the artifact parse must be STRICT
    JSON. Python's ``json.loads`` defaults ACCEPT the non-standard
    constants ``NaN``/``Infinity``/``-Infinity``; a packet carrying them
    is not strict JSON, so any such constant fails closed with
    ``ValueError`` instead of being parsed leniently."""
    raise ValueError(
        f"packet_jsonl: non-standard JSON constant {name!r} — the "
        "artifact must be strict JSON (NaN/Infinity/-Infinity are not)"
    )


def gate(
    decisions: Iterable[Mapping[str, Any]],
    packet_sha256: str | None = None,
    *,
    packet_items: Mapping[str, Iterable[str]],
    packet_jsonl: str,
) -> dict[str, list[dict[str, Any]]]:
    """The ≥98 % stratum publish gate.

    Every decision MUST carry a non-empty ``identity`` (the reviewed
    item's key) and identities MUST be unique WITHIN a stratum (Luna
    finding on #394, head cf32138): a duplicated accepted decision would
    otherwise inflate the rate — e.g. 49 accepted decisions of which two
    are the same item plus 1 rejected reads as 49/50 = 98 % under a naive
    count, while only 48 distinct items were reviewed (97.96 % < 98 %).
    A missing identity or a duplicate inside one stratum raises
    ``ValueError`` — duplicates are rejected BEFORE the rate is
    calculated, never silently counted. The same identity in two
    DIFFERENT strata is two distinct reviews and is allowed.

    ``packet_sha256`` is the TRUSTED digest of the review packet the
    decisions were made against (``Packet.sha256``). Amendment [B25]
    (Luna findings on #394): EVERY decision must carry a ``bound_sha256``
    equal to this trusted digest — a self-reported pair of matching
    fields on the decision itself proves nothing, and an UNBOUND
    decision voids too (the earlier "unbound legacy stands" contract is
    tightened: an approval never bound to an artifact can survive a
    changed packet). A decision whose bound digest differs from the
    trusted digest, or that arrives with no trusted digest at all, is
    VOID — and, per Luna finding on #394 (head 33694d9), a VOID decision
    is rejected from the gate input and voids its WHOLE stratum's
    publication: every decision must be bound to the trusted digest
    before the stratum is counted, so a stratum can never publish without
    every item validly reviewed (counting an invalidly bound decision in
    the denominator would publish a stratum at 98 % even though the
    remaining items were never validly reviewed).

    ``packet_items`` is the TRUSTED packet's stratum→identity map (Luna
    finding on #394, head 5d8e62c) and is MANDATORY (Luna round-5
    finding on #394, head 192911b): it was once OPTIONAL, so the gate
    could publish a stratum from a PARTIAL set of decisions — a single
    bound acceptance would publish even if the packet carried many
    unreviewed items. Now a stratum publishes only when its decision
    identities match the trusted map's identities for that stratum
    EXACTLY (no packet item without a decision, no decision for an item
    the packet does not carry, no stratum missing from the map) — the
    exact match is required BEFORE the ≥98 % threshold is applied
    (fail-closed). Omitting ``packet_items`` fails closed at the
    signature (missing required argument); passing ``None`` fails closed
    with ``ValueError`` — a stratum can never publish without exact
    identity coverage of the trusted packet. The map itself is validated
    fail-closed: a non-mapping (``None`` included), a non-string or
    blank stratum key, a non-iterable identity collection (strings
    included) or a non-string/blank identity raises ``ValueError``.

    ``packet_jsonl`` is the TRUSTED JSONL artifact itself and is
    MANDATORY (Luna finding on #394, head e0fb58fd): ``packet_items`` is
    caller-supplied, and while the artifact was optional the gate could
    only TRUST it — a caller could omit ``packet_jsonl``, supply a
    minimal one-item map plus one matching accepted decision, and publish
    that stratum even though the REAL packet carries more unreviewed
    items. The artifact is now REQUIRED, so the gate ALWAYS BINDS the map
    to it: it recomputes ``batch_sha256(packet_jsonl)`` and requires it
    equal to ``packet_sha256``, and derives the stratum→identity map FROM
    the artifact, requiring it equal to the caller's ``packet_items`` — a
    digest mismatch, a malformed record (non-object line, missing/blank
    ``stratum`` or ``identity``, non-standard JSON constants such as
    ``NaN``/``Infinity``, a duplicated ``(stratum, identity)`` pair), a
    non-string artifact (``None`` included), or a map mismatch fails
    closed with ``ValueError`` before any decision is counted, so a
    stratum can never publish on coverage the artifact does not carry.
    Omitting ``packet_jsonl`` fails closed at the signature (the missing
    required argument — never a publishable stratum). ``packet_jsonl``
    requires ``packet_sha256`` (the artifact alone cannot anchor the
    trusted digest): with the artifact mandatory, the trusted digest is
    effectively mandatory too — there is NO path that publishes without
    a verified artifact.

    Returns ``publishable_strata``: a mapping (sorted by stratum key) of
    the strata that pass the gate to the list of their ACCEPTED, binding-
    valid decisions — rejected items never publish, and a stratum
    containing ANY voided approval never publishes either (Luna findings
    on #394). Each published record
    carries ONLY the explicitly approved fields (``stratum``,
    ``identity``, ``accepted``, ``bound_sha256``); a decision's
    ``proposal`` is projected through the SAME closed allowlist
    ``make_packet`` uses into ``publishable`` — free-text notes, reviewer
    extras and unapproved proposals never ride along as-is. The
    comparison is exact rational arithmetic:
    a stratum publishes only when ``accepted / total >= 98/100`` — at
    the boundary 97.9 % does NOT publish and 98.0 % MUST. A stratum with
    no reviewed items cannot publish (fail-closed). Malformed decisions
    raise ``ValueError``.
    """
    if packet_sha256 is not None and (
        not isinstance(packet_sha256, str) or not packet_sha256.strip()
    ):
        raise ValueError(
            f"packet_sha256 must be a non-empty string or null, got {packet_sha256!r}"
        )
    # Luna round-5 finding on #394 (head 192911b): ``packet_items`` is
    # MANDATORY — without the trusted packet's identity coverage a
    # stratum must never publish, so a missing map fails closed at the
    # signature (TypeError) and an explicit None fails closed here
    # (None is not a Mapping -> ValueError below): a stratum can never
    # publish without exact identity coverage of the trusted packet.
    # Luna finding on #394 (head 5d8e62c): validate the trusted
    # stratum→identity map fail-closed BEFORE any decision is counted.
    if not isinstance(packet_items, Mapping):
        raise ValueError(
            f"packet_items must be a mapping stratum -> identities, "
            f"got {packet_items!r}"
        )
    expected: dict[str, frozenset[str]] = {}
    for stratum, identities in packet_items.items():
        if not isinstance(stratum, str) or not stratum.strip():
            raise ValueError(
                f"packet_items: stratum key must be a non-empty string, got {stratum!r}"
            )
        if isinstance(identities, (str, bytes)) or not isinstance(identities, Iterable):
            raise ValueError(
                f"packet_items[{stratum!r}]: identities must be an "
                f"iterable of strings, got {identities!r}"
            )
        checked = frozenset(identities)
        for identity in checked:
            if not isinstance(identity, str) or not identity.strip():
                raise ValueError(
                    f"packet_items[{stratum!r}]: identity must be a "
                    f"non-empty string, got {identity!r}"
                )
        expected[stratum] = checked
    # Luna finding on #394 (head e0fb58fd): ``packet_items`` is
    # CALLER-SUPPLIED and — while the artifact was optional — was never
    # verified against the packet whose digest is ``packet_sha256``: a
    # caller could pass a ONE-ITEM map plus one matching accepted
    # decision and publish a stratum even though the real packet carries
    # more items. The trusted JSONL artifact (``packet_jsonl``) is now
    # MANDATORY, so the gate ALWAYS BINDS the map to it: the artifact's
    # bytes must hash to the trusted digest, and the stratum→identity
    # map DERIVED FROM THE ARTIFACT must equal the caller's map — any
    # mismatch fails closed (``ValueError``) before a decision is
    # counted, so coverage can never be claimed that the artifact does
    # not carry. There is NO path that publishes on an unverified map:
    # omitting the artifact fails at the signature (TypeError), an
    # explicit ``None`` (or any non-string) fails here, and a missing
    # trusted digest fails here too.
    if not isinstance(packet_jsonl, str):
        raise ValueError(
            f"packet_jsonl must be a string — the trusted artifact is "
            f"mandatory (None is not accepted), got {packet_jsonl!r}"
        )
    if packet_sha256 is None:
        raise ValueError(
            "packet_sha256 is required when packet_jsonl is supplied — "
            "the artifact alone cannot anchor the trusted digest"
        )
    actual_digest = batch_sha256(packet_jsonl)
    if actual_digest != packet_sha256:
        raise ValueError(
            f"packet_jsonl does not match packet_sha256: the artifact "
            f"hashes to {actual_digest!r}, expected {packet_sha256!r} — "
            "a changed byte voids the approval binding"
        )
    derived: dict[str, set[str]] = {}
    seen_pairs: set[tuple[str, str]] = set()
    for lineno, line in enumerate(packet_jsonl.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            # Luna finding 3 on #394 (re-review of 9cdb6dee): the
            # parse must be STRICT JSON — ``json.loads`` defaults
            # accept the non-standard constants NaN/Infinity/
            # -Infinity, so a packet carrying them is not strict
            # JSON. ``parse_constant`` raises fail-closed instead.
            record = json.loads(line, parse_constant=_reject_json_constant)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"packet_jsonl line {lineno}: not valid JSON: {exc}"
            ) from exc
        if not isinstance(record, Mapping):
            raise ValueError(
                f"packet_jsonl line {lineno}: record must be a JSON "
                f"object, got {record!r}"
            )
        rec_stratum = record.get("stratum")
        rec_identity = record.get("identity")
        if not isinstance(rec_stratum, str) or not rec_stratum.strip():
            raise ValueError(
                f"packet_jsonl line {lineno}: stratum must be a "
                f"non-empty string, got {rec_stratum!r}"
            )
        if not isinstance(rec_identity, str) or not rec_identity.strip():
            raise ValueError(
                f"packet_jsonl line {lineno}: identity must be a "
                f"non-empty string, got {rec_identity!r}"
            )
        # Luna finding 2 on #394 (re-review of 9cdb6dee): the derived
        # map must NOT silently collapse a duplicated (stratum,
        # identity) row — the gate rejects duplicate identities in
        # DECISIONS, so the artifact derivation rejects them too
        # (fail-closed): a hand-crafted or tampered JSONL carrying
        # the same item twice cannot pass the map check.
        pair = (rec_stratum, rec_identity)
        if pair in seen_pairs:
            raise ValueError(
                f"packet_jsonl line {lineno}: duplicate (stratum, "
                f"identity) pair {(rec_stratum, rec_identity)!r} — "
                "artifact items must be DISTINCT within a stratum"
            )
        seen_pairs.add(pair)
        derived.setdefault(rec_stratum, set()).add(rec_identity)
    derived_expected = {
        stratum_key: frozenset(stratum_identities)
        for stratum_key, stratum_identities in derived.items()
    }
    if derived_expected != expected:
        raise ValueError(
            "packet_items does not match the artifact: the caller's map "
            "must equal the stratum→identity map derived from "
            "packet_jsonl (fail-closed)"
        )
    grouped: dict[str, list[dict[str, Any]]] = {}
    seen: dict[str, set[str]] = {}
    for index, decision in enumerate(decisions):
        if not isinstance(decision, Mapping):
            raise ValueError(f"decision #{index} is not a mapping: {decision!r}")
        stratum = decision.get("stratum")
        if not isinstance(stratum, str) or not stratum.strip():
            raise ValueError(f"decision #{index}: stratum must be a non-empty string")
        identity = decision.get("identity")
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError(
                f"decision #{index}: identity must be a non-empty string — "
                "every decision must identify the reviewed item"
            )
        accepted = decision.get("accepted")
        if not isinstance(accepted, bool):
            raise ValueError(
                f"decision #{index}: accepted must be a boolean, got {accepted!r}"
            )
        if "proposal" in decision and not isinstance(decision["proposal"], Mapping):
            raise ValueError(
                f"decision #{index}: proposal must be a mapping — it is "
                "projected through the closed allowlist before publishing"
            )
        identities = seen.setdefault(stratum, set())
        if identity in identities:
            raise ValueError(
                f"decision #{index}: duplicate identity {identity!r} in "
                f"stratum {stratum!r} — decisions must be DISTINCT reviewed "
                "items; duplicates are rejected before the rate is calculated"
            )
        identities.add(identity)
        grouped.setdefault(stratum, []).append(dict(decision))

    publishable: dict[str, list[dict[str, Any]]] = {}
    for stratum in sorted(grouped):
        items = grouped[stratum]
        total = len(items)
        # Luna finding on #394 (head 33694d9): EVERY decision must be
        # bound to the trusted digest BEFORE the stratum is counted. An
        # invalidly bound decision is rejected from the gate input and
        # voids the stratum's publication (fail-closed): counting it in
        # the denominator would let a stratum publish at 98 % even though
        # the invalidly bound items were never validly reviewed —
        # contradicting "voided approvals never publish" and "a stratum
        # cannot publish without reviewing all items".
        if not all(_decision_binding_ok(item, packet_sha256) for item in items):
            continue
        # Luna finding on #394 (head 5d8e62c) + Luna round-5 finding on
        # #394 (head 192911b): ``packet_items`` is MANDATORY, so the
        # decisions must cover EXACTLY the trusted packet's items for
        # this stratum BEFORE the threshold is applied — a partial set
        # (packet items without a decision, a decision for an item the
        # packet does not carry, or a stratum missing from the trusted
        # map) cannot publish: one bound acceptance must never publish a
        # stratum whose other items were never reviewed (fail-closed).
        packet_identities = expected.get(stratum)
        if packet_identities is None:
            continue  # stratum not in the trusted packet — fail closed
        if {item["identity"] for item in items} != packet_identities:
            continue  # not an exact identity match — fail closed
        valid = [item for item in items if item["accepted"] is True]
        if total > 0 and Fraction(len(valid), total) >= GATE_THRESHOLD:
            publishable[stratum] = [_published_decision(item) for item in valid]
    return publishable
