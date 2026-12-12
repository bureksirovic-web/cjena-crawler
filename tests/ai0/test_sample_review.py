"""Tests for scripts/ai0/sample_review.py — cjena-crawler#332 (AI0-ENRICH#4).

AI0-ENRICH#4 builds the cross-family REVIEW packet on top of the
deterministic validator (#331): per chain×category stratum a 2 % random
sample PLUS every item with confidence in the 0.8–0.9 band, written as
markdown + JSONL; and the publish gate — a stratum publishes only if
≥98 % of its reviewed items are accepted AND every decision is bound to
the trusted digest: rejected items never publish, and a decision voided
by a changed (or missing) artifact digest voids its whole stratum's
publication (Luna finding on #394, head 33694d9).

Amendment [B25] (overrides the spec where they differ): publishable
fields are a CLOSED allowlist (pack/unit/multipack/count numbers, bucket
tag from the fixed registry, clean branch name, synonyms/aliases each
validated as a token set); NO free-text notes or Croatian prose are
publishable. Review approval binds to the exact artifact (sha256 of the
batch file); a changed byte voids approval.

``branch_names`` is SUSPENDED from the allowlist until an authoritative
approved-branch registry exists (Luna review FIX on PR #394, head
c52d0c9, issue #332): the previous 3-element hard-coded registry kept
only fixture-seeded names, so valid store-derived branches (the branch
mode derives names from the crawler's actual store rows) disappeared
from the publishable output; no authoritative registry exists anywhere
in the repo, so the safe default is to drop the field, not to invent a
registry. Branch proposals are still generated (enrich_batch branch
mode) and still validated (validate.py rule 10) upstream — only the
packet/gate projection stops carrying the field.

Required ticket fixtures pinned here:
* sampling determinism with a seed — same seed → same packet bytes;
* gate math at exactly 97.9 % (must NOT publish) and 98.0 % (MUST
  publish) — the boundary;
* a rejected item is excluded from publishable output.

Pure data in, pure data out — no DB, no network, no clock.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from fractions import Fraction
from typing import Any, cast

import pytest

from scripts.ai0.sample_review import (
    GATE_THRESHOLD,
    PUBLISHABLE_FIELDS,
    SAMPLE_REVIEW_VERSION,
    gate,
    make_packet,
)
from scripts.ai0.validate import batch_sha256


def make_entry(
    chain: str,
    category: str | None,
    confidence: float,
    key: str,
    proposal: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One validated entry in the shape ``validate()`` (#331) produces:
    chain/category stratum fields, a confidence, a routing verdict and
    the proposal being reviewed."""
    return {
        "chain": chain,
        "category": category,
        "confidence": confidence,
        "route": "publish_candidate",
        "work_key": key,
        "raw_name": f"PROIZVOD {key} 1L",
        "proposal": proposal
        if proposal is not None
        else {
            "normalised_name": f"proizvod {key}",
            "pack": {"qty": 1, "unit": "l", "multipack": None},
            "staple_bucket_tag": None,
            "product_kind": "dairy",
            "synonyms": [],
            "brand_aliases": [],
            "variant": {},
        },
    }


def stratum(n: int, confidence: float = 0.95, chain: str = "konzum") -> list[dict]:
    """``n`` entries in ONE stratum, all high-confidence (no band items)."""
    return [
        make_entry(chain, "mliječni proizvodi", confidence, f"key-{i:04d}")
        for i in range(n)
    ]


# ---------------------------------------------------------------------------
# make_packet — sampling, determinism, [B25] projection
# ---------------------------------------------------------------------------


def test_packet_is_deterministic_with_same_seed() -> None:
    """Same seed → same packet bytes (JSONL, markdown, sha256)."""
    validated = stratum(200)
    first = make_packet(validated, rate=0.02, seed=42)
    second = make_packet(validated, rate=0.02, seed=42)
    assert first.jsonl == second.jsonl
    assert first.markdown == second.markdown
    assert first.sha256 == second.sha256
    assert first.sha256 == batch_sha256(first.jsonl.encode("utf-8"))


def test_packet_includes_every_low_confidence_item() -> None:
    """Every item with confidence in 0.8–0.9 is in the packet, whatever
    the random sample rate is."""
    band = [
        make_entry("konzum", "mliječni proizvodi", conf, f"band-{i}")
        for i, conf in enumerate((0.8, 0.85, 0.9))
    ]
    high = stratum(10)  # rate 0.02 -> max(1, floor(0.2)) = 1 random item
    packet = make_packet(band + high, rate=0.02, seed=7)
    body = packet.jsonl
    for entry in band:
        assert entry["work_key"] in body, (
            f"low-confidence item {entry['work_key']} missing from packet"
        )


def test_packet_rate_one_selects_everything() -> None:
    """rate=1.0 selects every item of every stratum."""
    validated = stratum(15)
    packet = make_packet(validated, rate=1.0, seed=1)
    for entry in validated:
        assert entry["work_key"] in packet.jsonl


def test_packet_groups_by_chain_and_category() -> None:
    """Strata are chain×category: two chains, one category, two packets'
    strata are kept apart."""
    validated = [
        make_entry("konzum", "mliječni proizvodi", 0.95, "k-1"),
        make_entry("spar", "mliječni proizvodi", 0.95, "s-1"),
    ]
    packet = make_packet(validated, rate=1.0, seed=3)
    assert packet.strata == (
        '["konzum","mliječni proizvodi"]',
        '["spar","mliječni proizvodi"]',
    )


def test_packet_strata_do_not_collide_when_chain_or_category_contains_pipe() -> None:
    """Luna round-6 finding on #394 (head 889e7891): the stratum key was
    built as the ``chain|category`` join, so two DISTINCT strata can
    produce the SAME key when either value contains ``|`` — chain
    ``spar|zagreb`` + category ``centar`` and chain ``spar`` + category
    ``zagreb|centar`` both yield ``spar|zagreb|centar`` — merging the two
    strata into one and mixing their review decisions. The key encoding
    must be unambiguous (a JSON tuple), so distinct (chain, category)
    pairs always get distinct keys in the packet output."""
    entries = [
        make_entry("spar|zagreb", "centar", 0.95, "k-1"),
        make_entry("spar", "zagreb|centar", 0.95, "s-1"),
    ]
    packet = make_packet(entries, rate=1.0, seed=1)
    # RED on head 889e7891: both strata collapse to the single key
    # "spar|zagreb|centar" -> len(packet.strata) == 1.
    assert len(packet.strata) == 2
    records = {record["identity"]: record for record in _jsonl_records(packet)}
    assert records["k-1"]["stratum"] != records["s-1"]["stratum"]


def test_packet_strata_keep_null_and_empty_category_distinct() -> None:
    """Luna round-7 finding on #394 (head 8db62d7b): ``_stratum_key``
    coerced the category with ``category or ""``, so ``category=None``
    and ``category=""`` produced the SAME stratum key — items of two
    DISTINCT strata merged into one and their review decisions mixed.
    JSON encoding naturally keeps ``null`` distinct from ``""``, so the
    key must preserve the distinction."""
    entries = [
        make_entry("konzum", None, 0.95, "n-1"),  # category=None
        make_entry("konzum", "", 0.95, "e-1"),  # category=""
    ]
    packet = make_packet(entries, rate=1.0, seed=1)
    # RED on head 8db62d7b: both coerce to "" -> ONE merged stratum key,
    # so len(packet.strata) == 1 and the two records share a stratum.
    assert len(packet.strata) == 2
    records = {record["identity"]: record for record in _jsonl_records(packet)}
    assert records["n-1"]["stratum"] != records["e-1"]["stratum"]


def test_packet_projection_drops_free_text() -> None:
    """[B25]: a free-text note in the proposal is NOT publishable — the
    packet's publishable projection carries only the closed allowlist."""
    proposal = {
        "normalised_name": "mlijeko",
        "pack": {"qty": 1, "unit": "l", "multipack": None},
        "staple_bucket_tag": None,
        "product_kind": "dairy",
        "synonyms": ["mlijeko"],
        "brand_aliases": [],
        "variant": {},
        "notes": "odličan proizvod, preporučamo",  # Croatian prose — banned
        "reviewer_note": "looks fine to me",  # free text — banned
    }
    entry = make_entry("konzum", "mliječni proizvodi", 0.95, "x-1", proposal=proposal)
    packet = make_packet([entry], rate=1.0, seed=5)
    assert "odličan" not in packet.jsonl.split('"publishable"')[1]
    assert "publishable" in packet.jsonl
    # The allowlist itself is closed and contains no prose field.
    assert "notes" not in PUBLISHABLE_FIELDS
    assert "reviewer_note" not in PUBLISHABLE_FIELDS


def test_packet_drops_nested_prose_in_allowed_fields() -> None:
    """Luna finding 2 on #394: the allowlist must project NESTED
    structures against their own closed schemas. Prose nested inside an
    allowed field (pack.notes, variant.komentar) or a non-string list
    entry must be dropped — the publishable projection may not carry
    unapproved nested keys."""
    proposal = {
        "normalised_name": "mlijeko",
        "pack": {
            "qty": 1,
            "unit": "l",
            "multipack": None,
            "notes": "odličan proizvod",  # nested prose — banned
        },
        "variant": {"washes": 3, "komentar": "divan"},  # nested prose — banned
        "staple_bucket_tag": None,
        "product_kind": "dairy",
        "synonyms": ["mlijeko", {"nested": "prose"}],  # non-string — banned
        "brand_aliases": [],
    }
    entry = make_entry("konzum", "mliječni proizvodi", 0.95, "x-2", proposal=proposal)
    packet = make_packet([entry], rate=1.0, seed=5)
    record = json.loads(packet.jsonl)
    pub = record["publishable"]
    assert set(pub["pack"]) == {"qty", "unit", "multipack"}
    assert set(pub["variant"]) == {"washes"}
    assert pub["synonyms"] == ["mlijeko"]
    assert "odličan" not in json.dumps(pub, ensure_ascii=False)
    assert "divan" not in json.dumps(pub, ensure_ascii=False)


def test_packet_drops_malformed_nested_values() -> None:
    """Luna finding on #394 (head 052e906): nested ``pack``/``variant``
    values must be validated against their schema TYPES and scalar
    CONTENT — a malformed quantity or prose in an allowed key must be
    dropped, not copied through."""
    proposal = {
        "pack": {
            "qty": "odličan",  # string where the schema wants number|null
            "unit": {"nested": "prose"},  # dict where the schema wants string|null
            "multipack": 1.5,  # float where the schema wants integer|null
        },
        "variant": {
            "washes": "tri",  # string where the schema wants integer|null
            "uht": "yes",  # string where the schema wants boolean|null
            "fat_pct": 2.8,  # valid number — keep
            "size": "0,9L",  # valid string token — keep
        },
    }
    entry = make_entry("konzum", "mliječni proizvodi", 0.95, "x-3", proposal=proposal)
    packet = make_packet([entry], rate=1.0, seed=5)
    record = json.loads(packet.jsonl)
    pub = record["publishable"]
    # Every nested value failed its schema type -> the whole keys drop.
    assert pub["pack"] == {}
    assert pub["variant"] == {"fat_pct": 2.8, "size": "0,9L"}
    assert "odličan" not in json.dumps(pub, ensure_ascii=False)
    assert "yes" not in json.dumps(pub, ensure_ascii=False)


def test_packet_drops_nonfinite_numbers() -> None:
    """Luna round-8 finding on #394 (head 819712b): a numeric schema
    field carrying a non-finite float (``NaN`` / ``Infinity``) must be
    REJECTED, not retained. ``_nested_value_ok`` accepted them because
    they satisfy the ``number`` TYPE, but ``json.dumps`` then emits the
    non-standard bare tokens ``NaN`` / ``Infinity`` into the packet and
    the publishable data — which no strict JSON parser accepts. A
    non-finite number is rejected with ``math.isfinite`` before it is
    retained; finite numbers and integers are kept."""
    proposal = {
        "pack": {
            "qty": float("nan"),  # non-finite number — must drop
            "unit": "l",
            "multipack": None,
        },
        "variant": {
            "fat_pct": float("inf"),  # non-finite number — must drop
            "washes": 3,  # finite integer — keep
        },
    }
    entry = make_entry("konzum", "mliječni proizvodi", 0.95, "x-nf", proposal=proposal)
    packet = make_packet([entry], rate=1.0, seed=5)
    pub = json.loads(packet.jsonl)["publishable"]
    assert "qty" not in pub["pack"]  # NaN dropped, not retained
    assert "fat_pct" not in pub["variant"]  # Infinity dropped, not retained
    assert pub["variant"] == {"washes": 3}  # finite value kept

    # The emitted packet must be strict JSON: no bare NaN/Infinity tokens.
    def _reject_constant(name: str) -> None:
        raise ValueError(f"non-standard JSON constant in packet: {name}")

    json.loads(packet.jsonl, parse_constant=_reject_constant)


def test_packet_drops_out_of_range_pack_numbers() -> None:
    """Luna finding on #394 (issue #332): the projection checked nested
    values' TYPES but skipped the schema's NUMERIC constraints, so an
    invalid pack quantity or multipack count (``qty=-1``, ``multipack=0``)
    passed the type check and reached ``publishable``, misstating the
    product units. ``scripts/ai0/schema.json`` now declares the validate.py
    rule 3 bounds — ``qty`` must be POSITIVE (``exclusiveMinimum: 0``) and
    ``multipack`` a positive integer or null (``minimum: 1``) — and the
    projection enforces them before retention (fail-closed): out-of-range
    values are dropped; in-range values and nulls are kept."""
    # qty=-1 (negative), multipack=0 (validate.py: "multipack must be a
    # positive integer or null") — both must drop; the valid unit stays.
    proposal = {
        "pack": {"qty": -1, "unit": "l", "multipack": 0},
        "variant": {},
    }
    entry = make_entry("konzum", "mliječni proizvodi", 0.95, "x-neg", proposal=proposal)
    packet = make_packet([entry], rate=1.0, seed=5)
    pub = json.loads(packet.jsonl)["publishable"]
    assert "qty" not in pub["pack"]  # qty=-1 dropped, not retained
    assert "multipack" not in pub["pack"]  # multipack=0 dropped, not retained
    assert pub["pack"] == {"unit": "l"}

    # qty=0 is dropped too — the bound is qty > 0, not qty >= 0
    # (validate.py rule 3: "qty must be positive").
    proposal0 = {
        "pack": {"qty": 0, "unit": "l", "multipack": None},
        "variant": {},
    }
    entry0 = make_entry(
        "konzum", "mliječni proizvodi", 0.95, "x-zero", proposal=proposal0
    )
    packet0 = make_packet([entry0], rate=1.0, seed=5)
    pub0 = json.loads(packet0.jsonl)["publishable"]
    assert "qty" not in pub0["pack"]  # qty=0 dropped (bound: qty > 0)
    assert pub0["pack"] == {"unit": "l", "multipack": None}

    # Positive control — in-range fixture-grounded values are NOT
    # regressed: qty 1.5 and multipack 6 (the existing well-typed fixture
    # values) and nulls stay.
    proposal_ok = {
        "pack": {"qty": 1.5, "unit": "kg", "multipack": 6},
        "variant": {},
    }
    entry_ok = make_entry(
        "konzum", "mliječni proizvodi", 0.95, "x-ok", proposal=proposal_ok
    )
    packet_ok = make_packet([entry_ok], rate=1.0, seed=5)
    pub_ok = json.loads(packet_ok.jsonl)["publishable"]
    assert pub_ok["pack"] == {"qty": 1.5, "unit": "kg", "multipack": 6}


@pytest.mark.parametrize("raw_name", [float("nan"), float("inf"), -float("inf")])
def test_packet_rejects_non_string_raw_name(raw_name: object) -> None:
    """Luna round-9 finding on #394 (head aba507c): raw review context
    must be a string or null. A non-finite float would otherwise bypass
    projection and make ``json.dumps`` emit non-standard JSON."""
    entry = make_entry("konzum", "mliječni proizvodi", 0.95, "x-raw")
    entry["raw_name"] = raw_name

    with pytest.raises(ValueError, match="raw_name must be a string or null"):
        make_packet([entry], rate=1.0, seed=5)


def test_packet_drops_prose_in_allowed_nested_string_key() -> None:
    """A schema-valid TYPE can still be prose: ``unit`` is a string per
    schema, but a multi-word sentence is not a publishable token (the
    ≤3-word token rule of contract rule 9 / [B25]), and ``unit`` must be
    one of the closed unit set {kg, l, kom} (validate.py rule 3). Prose
    or non-unit strings in allowed nested keys are dropped."""
    proposal = {
        "pack": {
            "qty": 1,
            "unit": "odličan proizvod za cijelu obitelj",  # 5 words — prose
            "multipack": None,
        },
        "variant": {"size": "savršena za cijelu obitelj", "count": 3},
    }
    entry = make_entry("konzum", "mliječni proizvodi", 0.95, "x-4", proposal=proposal)
    # A single word that is NOT a closed-set unit ("ilitar") is also prose.
    entry2 = make_entry(
        "konzum",
        "mliječni proizvodi",
        0.95,
        "x-6",
        proposal={"pack": {"qty": 2, "unit": "ilitar", "multipack": None}},
    )
    packet = make_packet([entry, entry2], rate=1.0, seed=5)
    records = [json.loads(line) for line in packet.jsonl.splitlines()]
    pubs = {r["identity"]: r["publishable"] for r in records}
    assert pubs["x-4"]["pack"] == {"qty": 1, "multipack": None}  # prose unit dropped
    assert pubs["x-4"]["variant"] == {"count": 3}  # prose size dropped
    assert pubs["x-6"]["pack"] == {"qty": 2, "multipack": None}  # non-unit dropped
    assert "odličan" not in json.dumps(pubs, ensure_ascii=False)
    assert "ilitar" not in json.dumps(pubs, ensure_ascii=False)


def test_packet_keeps_well_typed_nested_values() -> None:
    """Positive control: well-typed nested values survive the projection
    (numbers, registry-consistent units, booleans, integer counts)."""
    proposal = {
        "pack": {"qty": 1.5, "unit": "kg", "multipack": 6},
        "variant": {"uht": True, "washes": 3, "fat_pct": None},
    }
    entry = make_entry("konzum", "mliječni proizvodi", 0.95, "x-5", proposal=proposal)
    packet = make_packet([entry], rate=1.0, seed=5)
    record = json.loads(packet.jsonl)
    pub = record["publishable"]
    assert pub["pack"] == {"qty": 1.5, "unit": "kg", "multipack": 6}
    assert pub["variant"] == {"uht": True, "washes": 3, "fat_pct": None}


def test_packet_drops_prose_or_markup_in_scalar_fields() -> None:
    """Luna finding 1 on #394 (head 301bb6e): normalised_name, brand,
    category and product_kind are copied without content checks — prose,
    markup or out-of-vocabulary values must be dropped, not published."""
    proposal = {
        "normalised_name": "<b>mlijeko</b> je超 odličan",  # markup + prose
        "brand": "Dalekovo d.o.o. za distribuciju i prodaju",  # 7 words
        "category": "mliječni proizvodi",  # 2 words — valid
        "product_kind": "mlijeko",  # not in the closed enum
        "staple_bucket_tag": "syrup",  # not in the bucket registry
    }
    entry = make_entry("konzum", "mliječni proizvodi", 0.95, "x-7", proposal=proposal)
    packet = make_packet([entry], rate=1.0, seed=5)
    record = json.loads(packet.jsonl)
    pub = record["publishable"]
    assert "normalised_name" not in pub  # markup/prose dropped
    assert "brand" not in pub  # too many words — prose
    assert pub["category"] == "mliječni proizvodi"  # valid — kept
    assert "product_kind" not in pub  # not in the closed enum
    assert "staple_bucket_tag" not in pub  # not in the registry
    assert "odličan" not in json.dumps(pub, ensure_ascii=False)
    assert "<b>" not in json.dumps(pub, ensure_ascii=False)


def test_packet_drops_ambiguous_product_kind() -> None:
    """validate.py rule 8: ``ambiguous`` => quarantine, never publish —
    the projection must not carry it."""
    entry = make_entry(
        "konzum",
        "mliječni proizvodi",
        0.95,
        "x-8",
        proposal={"product_kind": "ambiguous", "staple_bucket_tag": "milk"},
    )
    packet = make_packet([entry], rate=1.0, seed=5)
    pub = json.loads(packet.jsonl)["publishable"]
    assert "product_kind" not in pub
    assert pub["staple_bucket_tag"] == "milk"  # registry value — kept


def test_packet_keeps_valid_scalar_fields() -> None:
    """Positive control: clean in-vocabulary values survive."""
    entry = make_entry(
        "konzum",
        "mliječni proizvodi",
        0.95,
        "x-9",
        proposal={
            "normalised_name": "mlijeko cijelo 2,8 % 1L",
            "brand": "Dalekovo",
            "product_kind": "dairy",
            "staple_bucket_tag": "milk",
        },
    )
    packet = make_packet([entry], rate=1.0, seed=5)
    pub = json.loads(packet.jsonl)["publishable"]
    assert pub["normalised_name"] == "mlijeko cijelo 2,8 % 1L"
    assert pub["brand"] == "Dalekovo"
    assert pub["product_kind"] == "dairy"
    assert pub["staple_bucket_tag"] == "milk"


def test_packet_drops_invalid_list_entries() -> None:
    """Luna finding on #394 (head f6ac0be): list fields copied any string
    unchanged — prose/markup entries in synonyms, brand_aliases or
    search_exclusions must be dropped per-entry (the same token/
    vocabulary rules as the scalar fields), keeping the valid ones.
    ``branch_names`` is suspended from the allowlist entirely (Luna
    review FIX on PR #394, head c52d0c9 — no authoritative branch
    registry exists in the repo), so it never reaches ``publishable``,
    valid slug or not."""
    proposal = {
        "synonyms": [
            "veš",  # valid single token
            "trajno",  # valid single token
            "odličan proizvod za cijelu obitelj",  # 5 words — prose, drop
            "<b>mlijeko</b>",  # markup — drop
            42,  # non-string — drop
        ],
        "brand_aliases": ["Dalekovo", "dalekovo d.o.o. za uvoz i izvoz"],  # 2nd: prose
        "search_exclusions": ["sok", "okusni sok za cijelu obitelj"],  # 2nd: 5 words
        "branch_names": [
            "zagreb-travnjak-12",  # valid slug — still NOT publishable
            "Zagreb Travnjak",  # not a slug
            "zagreb//travnjak",  # invalid slug chars
        ],
    }
    entry = make_entry("konzum", "mliječni proizvodi", 0.95, "x-10", proposal=proposal)
    packet = make_packet([entry], rate=1.0, seed=5)
    pub = json.loads(packet.jsonl)["publishable"]
    assert pub["synonyms"] == ["veš", "trajno"]
    assert pub["brand_aliases"] == ["Dalekovo"]
    assert pub["search_exclusions"] == ["sok"]
    assert "branch_names" not in pub
    assert "odličan" not in json.dumps(pub, ensure_ascii=False)
    assert "<b>" not in json.dumps(pub, ensure_ascii=False)


def test_packet_drops_whole_list_when_all_entries_invalid() -> None:
    """A list whose every entry fails drops out entirely (fail-closed)."""
    entry = make_entry(
        "konzum",
        "mliječni proizvodi",
        0.95,
        "x-11",
        proposal={"synonyms": ["savršena fraza za obitelj", "<i>x</i>"]},
    )
    packet = make_packet([entry], rate=1.0, seed=5)
    pub = json.loads(packet.jsonl)["publishable"]
    assert "synonyms" not in pub


def test_branch_names_never_publishable_until_registry_available() -> None:
    """Luna review FIX on PR #394, head c52d0c9 (issue #332): the
    previous fix validated ``branch_names`` against a 3-element
    hard-coded registry, but branch-mode derives names from the
    crawler's ACTUAL store rows (hundreds of stores) — every valid
    branch outside the fixture-seeded three disappeared from the
    publishable output. No authoritative branch registry exists anywhere
    in the repo (verified by search: no approved-branch list in
    scripts/, service/, data/, tests/, schema.json, the git remote, or
    enrichment/stores.csv, which holds store codes, not branch slugs),
    so the field is SUSPENDED from the allowlist until one is available
    (Luna option b — the safe default; inventing a registry is refused).
    A valid slug that the OLD registry would have kept must now be gone
    from ``publishable`` too: no entry of any status survives."""
    proposal = {
        "branch_names": [
            "zagreb-travnjak-12",  # old registry: APPROVED — now dropped with the field
            "split-vukovar-3",  # old registry: not in it — also dropped
            "rijeka-korzo-10",  # old registry: not in it — also dropped
        ],
    }
    entry = make_entry("konzum", "mliječni proizvodi", 0.95, "x-12", proposal=proposal)
    packet = make_packet([entry], rate=1.0, seed=5)
    pub = json.loads(packet.jsonl)["publishable"]
    assert "branch_names" not in pub
    dumped = json.dumps(pub, ensure_ascii=False)
    assert "zagreb-travnjak-12" not in dumped
    assert "split-vukovar-3" not in dumped
    assert "rijeka-korzo-10" not in dumped


def test_packet_drops_whole_branch_names_list_when_none_approved() -> None:
    """A ``branch_names`` list drops out entirely — fail-closed, the same
    contract as an all-invalid token list. Since the field is suspended
    from the allowlist (Luna review FIX on PR #394, head c52d0c9), this
    holds for EVERY list content: no partial residue of the field ever
    reaches ``publishable``, whichever entries it carries."""
    entry = make_entry(
        "konzum",
        "mliječni proizvodi",
        0.95,
        "x-13",
        proposal={"branch_names": ["split-vukovar-3", " Rijeka Korzo 10 "]},
    )
    packet = make_packet([entry], rate=1.0, seed=5)
    pub = json.loads(packet.jsonl)["publishable"]
    assert "branch_names" not in pub


def test_publishable_allowlist_is_a_closed_string_set_without_branch_names() -> None:
    """The publishable allowlist stays a CLOSED set of non-empty strings
    (the [B25] closed-vocabulary contract, same shape as the bucket-tag
    registry): extending it is an explicit code change, never silent.
    ``branch_names`` is NOT a member until an authoritative approved-
    branch registry exists (Luna review FIX on PR #394, head c52d0c9 —
    the 3-element hard-coded registry dropped valid store-derived
    branches; no authoritative registry exists in the repo, so the field
    is suspended, not re-seeded)."""
    assert isinstance(PUBLISHABLE_FIELDS, frozenset)
    assert all(isinstance(name, str) and name.strip() for name in PUBLISHABLE_FIELDS)
    assert "branch_names" not in PUBLISHABLE_FIELDS


def test_packet_malformed_entry_fails_closed() -> None:
    """An entry without a stratum or confidence is a ValueError, never a
    silently dropped item."""
    with pytest.raises(ValueError):
        make_packet([{"chain": "konzum", "category": "x"}], rate=0.02, seed=1)
    with pytest.raises(ValueError):
        make_packet([{"confidence": 0.9}], rate=0.02, seed=1)


def test_packet_rejects_duplicate_identity_within_stratum() -> None:
    """Luna finding on #394 (head c9110ef): ``make_packet`` must reject
    duplicate item identities WITHIN a stratum. Sampling by identity then
    collapses duplicates in ``selected_ids`` (the dict is keyed by
    identity), so one sampled identity can include multiple rows and
    produce a packet with duplicate review items — a reviewer would see
    the same item twice, and the packet's own gate would then count
    duplicates. Identity uniqueness is validated BEFORE sampling: a
    duplicate inside one stratum raises ValueError (fail-closed, same
    contract as the gate's duplicate check)."""
    entries = stratum(3)
    entries[1]["work_key"] = entries[0]["work_key"]  # duplicate in ONE stratum
    with pytest.raises(ValueError, match="duplicate"):
        make_packet(entries, rate=0.02, seed=1)


def test_packet_allows_duplicate_identity_across_strata() -> None:
    """Positive control (mirrors the gate's per-stratum uniqueness): the
    SAME identity in two DIFFERENT strata is two distinct reviews and
    must not raise — the packet builds normally."""
    first = make_entry("konzum", "mliječni proizvodi", 0.95, "shared-key")
    second = make_entry("spar", "mliječni proizvodi", 0.95, "shared-key")
    packet = make_packet([first, second], rate=1.0, seed=2)
    assert len(packet.jsonl.strip().splitlines()) == 2
    assert {d["identity"] for d in _jsonl_records(packet)} == {"shared-key"}


def _jsonl_records(packet: Any) -> list[dict[str, Any]]:
    return [json.loads(line) for line in packet.jsonl.strip().splitlines()]


def test_packet_escapes_untrusted_chain_and_category_in_markdown() -> None:
    """Luna finding on #394 (head 3b531aa): untrusted ``chain``/``category``
    values are inserted into the packet's Markdown inside backticks without
    escaping. A value containing a newline or Markdown/HTML can inject
    content into the review packet — a stray bullet, bold text, or an HTML
    tag rendered by the packet viewer. The values are escaped/encoded
    before rendering the summary; the JSONL data keeps the RAW values
    (escaping is for rendering only, never for data)."""
    entries = stratum(3)
    entries[0]["chain"] = "evil`chain` injected"
    entries[0]["category"] = "x\n**FAKE PUBLISHED** <script>alert(1)</script>"
    packet = make_packet(entries, rate=1.0, seed=1)
    md = packet.markdown
    # No raw HTML tag rides into the markdown.
    assert "<script>" not in md
    assert "&lt;script&gt;" in md
    # The newline cannot break the summary bullet into a new injected line.
    assert not any(ln.lstrip().startswith("**FAKE") for ln in md.splitlines())
    # Backticks are encoded so the inline code span cannot break out.
    # The v4 escape put a backslash before each backtick, but CommonMark
    # does NOT process backslash escapes inside code spans (spec §2.4:
    # "Backslash escapes do not work in code blocks, code spans, autolinks,
    # or raw HTML"), so the raw backtick still closed the span (Luna finding
    # on #394, head 3067746). The backtick is now HTML-encoded as ``&#96;``
    # (entities are literal text inside code spans, spec §2.5), so no raw
    # backtick remains in the value.
    assert "evil&#96;chain&#96; injected" in md
    # The JSONL keeps the RAW values — escaping is rendering-only.
    assert "evil`chain` injected" in packet.jsonl


def test_packet_backtick_in_untrusted_value_cannot_break_code_span() -> None:
    """Luna finding on #394 (head 3067746): the v4 escape backslash-escaped
    backticks, but a backslash does not escape a backtick INSIDE a Markdown
    code span (CommonMark spec §2.4: backslash escapes do not work in code
    spans), so a chain/category containing a backtick still closed the code
    span and injected Markdown — including a link — into the summary outside
    the span. The encoding must leave NO raw backtick in the rendered value,
    so the span cannot be closed by the value under any CommonMark-conform
    renderer. Structural invariant: the summary bullet carries exactly the
    two delimiter backticks (opening + closing), and the whole encoded key
    sits between them as inert code-span text."""
    entries = stratum(3)
    entries[0]["chain"] = "evil`[x](http://evil.example)"
    entries[0]["category"] = None
    packet = make_packet(entries, rate=1.0, seed=1)
    line = next(ln for ln in packet.markdown.splitlines() if '"evil' in ln)
    # Exactly two backticks on the line: the code span's delimiters. Any
    # extra backtick came from the untrusted value and could close the span
    # early (the v4 backslash escape leaves a raw backtick behind).
    parts = line.split("`")
    assert len(parts) == 3, f"code span broken by untrusted value: {line!r}"
    # The link rides INSIDE the code span as inert text: the span content
    # is the fully encoded key, backtick included.
    assert parts[1] == '["evil&#96;[x](http://evil.example)",null]'
    # Nothing from the value leaks past the closing delimiter.
    assert "[x](" not in parts[2]
    assert parts[2].startswith(": ")
    # The JSONL keeps the RAW values — escaping is rendering-only.
    assert "evil`[x](http://evil.example)" in packet.jsonl


def test_packet_backtick_runs_cannot_break_code_span() -> None:
    """Runs of backticks in an untrusted value (one, two and three
    consecutive) are encoded the same way: no run length can close the
    code span, because the encoded content carries no raw backtick at all
    (Luna finding on #394, head 3067746)."""
    entries = stratum(3)
    entries[0]["chain"] = "a``b```c"
    packet = make_packet(entries, rate=1.0, seed=1)
    line = next(ln for ln in packet.markdown.splitlines() if '"a' in ln)
    parts = line.split("`")
    assert len(parts) == 3, f"code span broken by untrusted value: {line!r}"
    assert parts[1] == '["a&#96;&#96;b&#96;&#96;&#96;c","mliječni proizvodi"]'
    assert "a``b```c" in packet.jsonl


def test_packet_has_version_stamp() -> None:
    """The packet stamps its own version (approval binds to the artifact)."""
    packet = make_packet(stratum(3), rate=1.0, seed=9)
    assert SAMPLE_REVIEW_VERSION in packet.markdown
    assert packet.sha256 in packet.markdown  # binds approval to the bytes


# ---------------------------------------------------------------------------
# gate — the ≥98 % stratum publish gate, boundaries, rejected items
# ---------------------------------------------------------------------------


def decisions_for(
    accepted: int, rejected: int, st: str = '["konzum","x"]', digest: str | None = None
) -> list[dict]:
    """Decisions for a stratum. ``digest`` binds every decision to a
    trusted artifact digest (required by the tightened [B25] contract:
    unbound decisions void — Luna finding on #394, head 12a23bf)."""
    out = [
        {"stratum": st, "accepted": True, "identity": f"acc-{i}"}
        for i in range(accepted)
    ]
    out += [
        {"stratum": st, "accepted": False, "identity": f"rej-{i}"}
        for i in range(rejected)
    ]
    if digest is not None:
        for decision in out:
            decision["bound_sha256"] = digest
    return out


def trusted_items_for(decisions: Iterable[Mapping[str, Any]]) -> dict[str, set[str]]:
    """The trusted packet's stratum→identity map for ``decisions``' OWN
    identities — i.e. FULL coverage of the decisions at hand.

    ``packet_items`` is MANDATORY for ``gate`` (Luna round-5 finding on
    #394, head 192911b): tests that are not ABOUT coverage use this so
    the exact-identity check does not block them; the coverage-specific
    tests below pass explicit partial/foreign maps instead."""
    out: dict[str, set[str]] = {}
    for decision in decisions:
        out.setdefault(decision["stratum"], set()).add(decision["identity"])
    return out


def trusted_artifact(items: Mapping[str, Iterable[str]]) -> tuple[str, str]:
    """Build the TRUSTED JSONL artifact for ``items`` and return
    ``(jsonl, digest)`` with ``digest = batch_sha256(jsonl)``.

    ``packet_jsonl`` is MANDATORY for ``gate`` (Luna finding on #394,
    head e0fb58fd): the gate recomputes ``batch_sha256(packet_jsonl)``
    (must equal ``packet_sha256``) and derives the stratum→identity map
    FROM the artifact (must equal ``packet_items``). This helper emits
    exactly one ``{"stratum", "identity"}`` record per pair in ``items``
    (identities deduplicated, matching the gate's frozenset coverage), so
    the returned triple ``(jsonl, digest, items)`` is consistent by
    construction and satisfies the mandatory artifact binding. Callers
    bind the decisions they intend to COUNT to ``digest``; decisions meant
    to void stay bound to a different (or absent) digest."""
    lines = []
    for stratum_key in sorted(items):
        for identity in sorted(set(items[stratum_key])):
            lines.append(
                json.dumps(
                    {"stratum": stratum_key, "identity": identity},
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
    jsonl = "".join(line + "\n" for line in lines)
    return jsonl, batch_sha256(jsonl)


def bind_all(decisions: list[dict], digest: str) -> None:
    """Bind EVERY decision's ``bound_sha256`` to ``digest`` in place.

    The tightened [B25] contract requires every counted decision to be
    bound to the trusted digest; since the artifact is now mandatory the
    trusted digest is the artifact's own ``batch_sha256``, so tests that
    intend every decision to stand re-bind all decisions to it."""
    for decision in decisions:
        decision["bound_sha256"] = digest


def test_gate_boundary_979_percent_does_not_publish() -> None:
    """979/1000 = 97.9 % < 98 % → the stratum must NOT publish."""
    dec = decisions_for(979, 21)
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    bind_all(dec, digest)
    result = gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl)
    assert result == {}
    # The gate constant is exactly 98 % (rational, not binary float).
    assert GATE_THRESHOLD == Fraction(98, 100)
    assert float(GATE_THRESHOLD) == 0.98


def test_gate_boundary_980_percent_publishes() -> None:
    """98/100 = 98.0 % ≥ 98 % → the stratum MUST publish. Positive
    control for the mandatory-``packet_items`` contract: with FULL
    identity coverage the gate still publishes at the boundary."""
    dec = decisions_for(98, 2)
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    bind_all(dec, digest)
    result = gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl)
    assert list(result) == ['["konzum","x"]']
    assert len(result['["konzum","x"]']) == 98


def test_gate_rejected_items_never_publish() -> None:
    """A publishable stratum's output contains ONLY accepted decisions —
    the 2 rejected items are excluded."""
    dec = decisions_for(98, 2)
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    bind_all(dec, digest)
    result = gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl)
    published = result['["konzum","x"]']
    assert len(published) == 98
    assert all(d["accepted"] for d in published)


def test_gate_keeps_publishable_and_nonpublishable_strata_apart() -> None:
    """One stratum at 100 %, one at 50 %: only the first publishes."""
    dec = [
        {
            "stratum": '["konzum","x"]',
            "accepted": True,
            "identity": "k-1",
            "bound_sha256": "d" * 64,
        },
        {
            "stratum": '["spar","y"]',
            "accepted": True,
            "identity": "s-1",
            "bound_sha256": "d" * 64,
        },
        {
            "stratum": '["spar","y"]',
            "accepted": False,
            "identity": "s-2",
            "bound_sha256": "d" * 64,
        },
    ]
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    bind_all(dec, digest)
    result = gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl)
    assert list(result) == ['["konzum","x"]']


def test_gate_voids_approval_when_artifact_bytes_changed() -> None:
    """[B25]: approval binds to the exact artifact sha256. A decision
    whose bound digest no longer matches the trusted packet digest is
    VOID. Luna finding on #394 (head 33694d9) tightened this: a VOID
    decision is rejected from the gate input and voids its WHOLE
    stratum's publication — 98 accepted but 1 voided approval plus 1
    unbound rejection in a 100-item stratum no longer publish at 98 %:
    the two items were never validly reviewed, so the stratum's review
    coverage is incomplete (the voided item is not in the publishable
    output either way)."""
    dec = [
        {
            "stratum": '["konzum","x"]',
            "accepted": True,
            "identity": f"acc-{i}",
        }
        for i in range(98)
    ]
    dec.append(
        {
            "stratum": '["konzum","x"]',
            "accepted": True,
            "identity": "voided-1",
            "bound_sha256": "a" * 64,  # approved against old bytes
        }
    )
    dec.append({"stratum": '["konzum","x"]', "accepted": False, "identity": "rej-1"})
    # Build the trusted artifact from the FULL identity coverage and use
    # its real digest as the trusted digest; bind the 98 valid accepts to
    # it. The voided approval (bound to old bytes) and the unbound
    # rejection stay invalidly bound.
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    for decision in dec[:98]:
        decision["bound_sha256"] = digest
    # 98 valid accepts + 1 voided + 1 unbound rejection: the two
    # never-validly-reviewed items void the stratum (Luna finding on
    # #394, head 33694d9) — no publish, even at the old 98/100 count.
    result = gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl)
    assert result == {}


def test_gate_voids_self_reported_digest_pair() -> None:
    """Luna finding 1 on #394: a digest binding must not be
    self-reported. A decision whose ``bound_sha256`` and ``artifact_sha256``
    match EACH OTHER but differ from the trusted packet digest must be
    VOIDED — otherwise an approval survives a changed artifact by simply
    supplying the new digest in both fields."""
    dec = [
        {
            "stratum": '["konzum","x"]',
            "accepted": True,
            "identity": f"acc-{i}",
        }
        for i in range(97)
    ]
    dec.append(
        {
            "stratum": '["konzum","x"]',
            "accepted": True,
            "identity": "selfreport-1",
            "bound_sha256": "a" * 64,  # self-reported pair, matches itself
            "artifact_sha256": "a" * 64,  # but NOT the trusted packet digest
        }
    )
    dec.append(
        {
            "stratum": '["konzum","x"]',
            "accepted": False,
            "identity": "rej-1",
        }
    )
    dec.append(
        {
            "stratum": '["konzum","x"]',
            "accepted": False,
            "identity": "rej-2",
        }
    )
    # Build the trusted artifact from the FULL identity coverage and use
    # its real digest; bind the 97 valid accepts and the 2 rejections to
    # it. The self-reported decision stays bound to "a"*64 (not the
    # trusted digest).
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    for idx in list(range(97)) + [98, 99]:
        dec[idx]["bound_sha256"] = digest
    # 97 valid + 1 voided self-report + 2 rejected = 97/100 < 98 % -> no publish.
    assert gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl) == {}
    # Positive control: the SAME bound decision with bound == trusted
    # digest stands (98/100 = 98 % -> publishes). Every decision must be
    # bound for the stratum to be counted (Luna finding on #394, head
    # 33694d9) — the two rejections above carry the trusted binding.
    dec[97]["bound_sha256"] = digest
    dec[97]["artifact_sha256"] = digest
    result = gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl)
    assert list(result) == ['["konzum","x"]']
    assert len(result['["konzum","x"]']) == 98


def test_gate_bound_approval_without_trusted_digest_voids() -> None:
    """[B25] fail-closed: a bound approval whose ``bound_sha256`` does not
    match the TRUSTED packet digest cannot be verified -> VOID. With the
    artifact now MANDATORY (Luna finding on #394, head e0fb58fd), the
    trusted digest is always the artifact's own ``batch_sha256``; a
    decision bound to any OTHER digest (here ``"c" * 64``) mismatches it
    and voids its whole stratum."""
    dec = [
        {"stratum": '["s","x"]', "accepted": True, "identity": f"acc-{i}"}
        for i in range(97)
    ]
    dec.append(
        {
            "stratum": '["s","x"]',
            "accepted": True,
            "identity": "bound-1",
            "bound_sha256": "c" * 64,
        }
    )
    dec.append({"stratum": '["s","x"]', "accepted": False, "identity": "rej-1"})
    dec.append({"stratum": '["s","x"]', "accepted": False, "identity": "rej-2"})
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    # The artifact's real digest is the trusted digest; the bound decision
    # carries "c" * 64 (a different digest), and the rest are unbound — so
    # every decision fails the binding check and the stratum voids.
    assert gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl) == {}


def test_gate_voids_unbound_approvals() -> None:
    """Luna finding on #394 (head 12a23bf): EVERY decision must be bound
    to the trusted packet digest. An otherwise-publishable stratum whose
    approvals carry NO ``bound_sha256`` must NOT publish — an approval
    never bound to an artifact can survive a changed packet.

    CONTRACT CHANGE (tightens the earlier round): unbound legacy
    decisions no longer "stand"; they void. The former
    ``test_gate_unbound_legacy_approvals_still_stand`` is replaced by
    this test plus the positive control below.
    """
    dec = [
        {"stratum": '["s","x"]', "accepted": True, "identity": f"acc-{i}"}
        for i in range(98)
    ]
    dec.append({"stratum": '["s","x"]', "accepted": False, "identity": "rej-1"})
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    # Under the old contract this published (98/100 = 98 %). Under the
    # tightened contract every unbound decision voids -> 0/100 -> no.
    assert gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl) == {}


def test_gate_publishes_when_every_decision_is_bound_to_trusted_digest() -> None:
    """Positive control of the tightened contract: with every decision
    carrying ``bound_sha256`` == the trusted packet digest, the stratum
    publishes at exactly 98 % as before."""
    dec = [
        {"stratum": '["s","x"]', "accepted": True, "identity": f"acc-{i}"}
        for i in range(98)
    ]
    dec.append(
        {
            "stratum": '["s","x"]',
            "accepted": False,
            "identity": "rej-1",
        }
    )
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    # every decision bound — per this test's contract: an unbound
    # rejection would void the stratum (Luna finding on #394, head
    # 33694d9).
    bind_all(dec, digest)
    result = gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl)
    assert list(result) == ['["s","x"]']
    assert len(result['["s","x"]']) == 98


def test_gate_artifact_without_trusted_digest_fails_closed() -> None:
    """Fail-closed: the artifact is MANDATORY (Luna finding on #394, head
    e0fb58fd) and the artifact alone cannot anchor the trusted digest — so
    supplying ``packet_jsonl`` WITHOUT ``packet_sha256`` fails closed with
    ``ValueError`` (nothing publishes). Under the old optional-artifact
    contract this returned ``{}``; the digest is now effectively mandatory
    whenever an artifact is present, and there is no path that publishes
    on unbound decisions without a verified artifact."""
    dec = [
        {"stratum": '["s","x"]', "accepted": True, "identity": f"acc-{i}"}
        for i in range(98)
    ]
    dec.append({"stratum": '["s","x"]', "accepted": False, "identity": "rej-1"})
    items = trusted_items_for(dec)
    jsonl, _digest = trusted_artifact(items)
    # packet_jsonl supplied but NO packet_sha256 -> fail closed.
    with pytest.raises(ValueError):
        gate(dec, packet_items=items, packet_jsonl=jsonl)


def test_gate_voided_decision_blocks_whole_stratum_publish() -> None:
    """Luna finding on #394 (head 33694d9): a rejected or artifact-voided
    decision still counted in the DENOMINATOR, so 98 valid accepts among
    100 decisions published 98 % even though the remaining two were never
    validly reviewed — contradicting the gate's claim that voided approvals
    never publish and that a stratum cannot publish without reviewing ALL
    items.

    New contract: EVERY decision must be bound to the trusted digest BEFORE
    the stratum is counted. An invalidly bound decision is rejected from
    the gate input and voids its whole stratum: 98 valid accepts + 1
    approval voided by a changed artifact + 1 unbound rejection must NOT
    publish (the old 98/100 = 98 % count treated the two never-validly-
    reviewed items as if they were)."""
    dec = [
        {
            "stratum": '["konzum","x"]',
            "accepted": True,
            "identity": f"acc-{i}",
        }
        for i in range(98)
    ]
    dec.append(
        {
            "stratum": '["konzum","x"]',
            "accepted": True,
            "identity": "voided-1",
            "bound_sha256": "a" * 64,  # approved against old bytes — void
        }
    )
    dec.append({"stratum": '["konzum","x"]', "accepted": False, "identity": "rej-1"})
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    # Bind the 98 valid accepts to the artifact's real trusted digest; the
    # voided approval (old bytes) and the unbound rejection stay invalid.
    for decision in dec[:98]:
        decision["bound_sha256"] = digest
    assert gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl) == {}


def test_gate_invalid_binding_not_rescued_by_exclusion() -> None:
    """The invalidly bound decision is rejected from the gate input — but
    exclusion alone must NOT rescue the stratum: 99 valid accepts + 1
    approval voided by a changed artifact must not publish even though the
    remaining 99 are 100 % valid accepts (the voided item was never
    validly reviewed, so the stratum's review coverage is incomplete).
    Positive control: once the voided decision is re-bound to the trusted
    digest (re-reviewed against the current artifact), the stratum
    publishes."""
    dec = [
        {
            "stratum": '["s","x"]',
            "accepted": True,
            "identity": f"acc-{i}",
        }
        for i in range(99)
    ]
    dec.append(
        {
            "stratum": '["s","x"]',
            "accepted": True,
            "identity": "voided-1",
            "bound_sha256": "a" * 64,  # old bytes — invalidly bound
        }
    )
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    # Bind the 99 valid accepts to the artifact's real trusted digest; the
    # voided approval stays bound to old bytes.
    for decision in dec[:99]:
        decision["bound_sha256"] = digest
    assert gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl) == {}
    # Positive control: re-bound to the trusted digest -> 100/100 publishes.
    dec[-1]["bound_sha256"] = digest
    result = gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl)
    assert list(result) == ['["s","x"]']
    assert len(result['["s","x"]']) == 100


def test_gate_unbound_rejection_blocks_stratum_publish() -> None:
    """An UNBOUND (or empty-binding) rejection was never validly reviewed
    — no binding to the trusted artifact — so it voids its stratum: 99
    valid accepts + 1 unbound rejection must NOT publish (the old count
    published at 99/100 = 99 %). A BOUND rejection is a valid negative
    review and does NOT void the stratum: 99 accepts + 1 bound rejection
    = 99 % -> publishes."""
    dec = [
        {
            "stratum": '["s","x"]',
            "accepted": True,
            "identity": f"acc-{i}",
        }
        for i in range(99)
    ]
    dec.append({"stratum": '["s","x"]', "accepted": False, "identity": "rej-1"})
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    # Bind the 99 valid accepts to the artifact's real trusted digest; the
    # rejection stays unbound.
    for decision in dec[:99]:
        decision["bound_sha256"] = digest
    assert gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl) == {}
    # A bound rejection is a VALID negative review — it does not void.
    dec[-1]["bound_sha256"] = digest
    result = gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl)
    assert list(result) == ['["s","x"]']
    assert len(result['["s","x"]']) == 99


def test_gate_strips_unapproved_fields_from_published_decisions() -> None:
    """Luna finding 2 on #394 (head 301bb6e): gate returned each accepted
    decision AS-IS, so extra fields (free-text notes, an unapproved
    proposal) bypassed the packet's projection. The published record must
    carry ONLY the explicitly approved fields."""
    dec = [
        {
            "stratum": '["s","x"]',
            "accepted": True,
            "identity": f"a-{i}",
            "notes": "odličan proizvod, preporučamo",  # free text — banned
            "reviewer": "luna",  # unapproved extra field
        }
        for i in range(98)
    ]
    dec += [
        {
            "stratum": '["s","x"]',
            "accepted": False,
            "identity": f"r-{i}",
        }
        for i in range(2)
    ]
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    bind_all(dec, digest)
    result = gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl)
    published = result['["s","x"]'][0]
    assert set(published) == {"stratum", "identity", "accepted", "bound_sha256"}
    assert "odličan" not in json.dumps(published, ensure_ascii=False)
    assert "luna" not in json.dumps(published, ensure_ascii=False)


def test_gate_projects_a_decision_proposal_through_the_closed_allowlist() -> None:
    """Luna finding 2 on #394: when a decision carries a ``proposal``,
    gate applies the SAME closed projection make_packet uses — approved
    fields survive as ``publishable``, prose nested inside is dropped."""
    dec = [
        {
            "stratum": '["s","x"]',
            "accepted": True,
            "identity": f"a-{i}",
            "proposal": {
                "product_kind": "dairy",
                "staple_bucket_tag": "milk",
                "notes": "sve u jednom",  # unapproved — dropped
                "pack": {"qty": 1, "unit": "l", "multipack": None, "notes": "proba"},
            },
        }
        for i in range(98)
    ]
    dec += [
        {
            "stratum": '["s","x"]',
            "accepted": False,
            "identity": f"r-{i}",
        }
        for i in range(2)
    ]
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    bind_all(dec, digest)
    result = gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl)
    published = result['["s","x"]'][0]
    assert set(published) == {
        "stratum",
        "identity",
        "accepted",
        "bound_sha256",
        "publishable",
    }
    pub = published["publishable"]
    assert pub["product_kind"] == "dairy"
    assert pub["staple_bucket_tag"] == "milk"
    assert pub["pack"] == {"qty": 1, "unit": "l", "multipack": None}
    assert "sve u jednom" not in json.dumps(published, ensure_ascii=False)
    assert "proba" not in json.dumps(published, ensure_ascii=False)


def test_branch_field_removal_keeps_packets_and_gate_validating() -> None:
    """Luna review FIX on PR #394, head c52d0c9 (issue #332): suspending
    ``branch_names`` from the allowlist must NOT break the packet or the
    gate — existing packets still validate and publish. Pinned end to
    end:

    - the packet still builds, its JSONL still parses, and its sha256
      still equals ``batch_sha256`` of the JSONL bytes ([B25] approval
      binding intact);
    - a stratum still publishes at 100 % with fully bound decisions
      (the ≥98 % gate math unaffected);
    - the packet's AND the gate's published projections carry the
      product fields but NO ``branch_names`` — including a slug the OLD
      3-element registry would have kept (``kauflin-zagreb``), proving
      the suspension applies on both projection paths (packet and
      ``gate``'s ``publishable``), consistently."""
    proposal = {
        "normalised_name": "mlijeko cijelo 2,8 % 1L",
        "brand": "Dalekovo",
        "branch_names": ["kauflin-zagreb"],  # old registry: kept — now suspended
    }
    entry = make_entry("konzum", "mliječni proizvodi", 0.95, "b-1", proposal=proposal)
    packet = make_packet([entry], rate=1.0, seed=7)
    # The packet still validates: JSONL parses, digest binds to bytes.
    record = json.loads(packet.jsonl)
    assert record["publishable"]["normalised_name"] == "mlijeko cijelo 2,8 % 1L"
    assert record["publishable"]["brand"] == "Dalekovo"
    assert "branch_names" not in record["publishable"]
    assert packet.sha256 == batch_sha256(packet.jsonl.encode("utf-8"))
    # The gate still publishes: the decision is bound, coverage is exact,
    # 1/1 = 100 % ≥ 98 %.
    dec = [
        {
            "stratum": record["stratum"],
            "accepted": True,
            "identity": "b-1",
            "bound_sha256": packet.sha256,
            "proposal": proposal,
        }
    ]
    result = gate(
        dec,
        packet_sha256=packet.sha256,
        packet_items=trusted_items_for(dec),
        packet_jsonl=packet.jsonl,
    )
    assert list(result) == [record["stratum"]]
    published = result[record["stratum"]][0]
    pub = published["publishable"]
    assert pub["normalised_name"] == "mlijeko cijelo 2,8 % 1L"
    assert pub["brand"] == "Dalekovo"
    assert "branch_names" not in pub
    assert "kauflin-zagreb" not in json.dumps(published, ensure_ascii=False)


def test_gate_rejects_malformed_decision_proposal() -> None:
    """Fail-closed: a decision whose ``proposal`` is not a mapping raises
    ValueError rather than silently bypassing the projection."""
    dec = [
        {
            "stratum": '["s","x"]',
            "accepted": True,
            "identity": "a-1",
            "proposal": "tekst",
        }
    ]
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    with pytest.raises(ValueError):
        gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl)


def test_gate_empty_input_publishes_nothing() -> None:
    jsonl, digest = trusted_artifact({})
    assert gate([], packet_sha256=digest, packet_items={}, packet_jsonl=jsonl) == {}


def test_gate_rejects_duplicate_item_identity() -> None:
    """Luna finding on #394 (head cf32138): ``gate`` must require DISTINCT
    reviewed items. A duplicated accepted decision inflates the rate:
    49 accepted decisions of which TWO are the same item + 1 rejected =
    49/50 = 98 % under a naive count — but only 48 distinct items were
    reviewed (48 accepted / 49 distinct = 97.96 % < 98 %). Duplicates
    must be rejected before the rate is calculated."""
    dec = [
        {"stratum": '["s","x"]', "accepted": True, "identity": "dup-item"}
        for _ in range(2)
    ]
    dec += [
        {"stratum": '["s","x"]', "accepted": True, "identity": f"item-{i}"}
        for i in range(47)
    ]
    dec.append({"stratum": '["s","x"]', "accepted": False, "identity": "rej-1"})
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    # Naive count would be 49/50 = 98 % -> publish. With distinct-item
    # checking: ValueError (duplicate identity), never a publish.
    with pytest.raises(ValueError):
        gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl)


def test_gate_requires_item_identity_on_every_decision() -> None:
    """A decision without an item identity cannot be checked for
    distinctness — fail-closed: ValueError, never a silent count."""
    items = {'["s","x"]': {"a-1"}}
    jsonl, digest = trusted_artifact(items)
    with pytest.raises(ValueError):
        gate(
            [{"stratum": '["s","x"]', "accepted": True}],
            packet_sha256=digest,
            packet_items=items,
            packet_jsonl=jsonl,
        )
    with pytest.raises(ValueError):
        gate(
            [{"stratum": '["s","x"]', "accepted": True, "identity": "  "}],
            packet_sha256=digest,
            packet_items=items,
            packet_jsonl=jsonl,
        )


def test_gate_duplicate_across_strata_is_allowed() -> None:
    """Uniqueness is per stratum: the same identity in two DIFFERENT
    strata is two distinct reviews and must not raise (both strata at
    100 % accepted publish)."""
    dec = [
        {
            "stratum": '["a","x"]',
            "accepted": True,
            "identity": "shared",
        },
        {
            "stratum": '["b","y"]',
            "accepted": True,
            "identity": "shared",
        },
    ]
    items = trusted_items_for(dec)
    jsonl, digest = trusted_artifact(items)
    bind_all(dec, digest)
    result = gate(dec, packet_sha256=digest, packet_items=items, packet_jsonl=jsonl)
    assert list(result) == ['["a","x"]', '["b","y"]']
    assert all(len(v) == 1 for v in result.values())


def test_gate_partial_decisions_do_not_publish() -> None:
    """Luna finding on #394 (head 5d8e62c): ``gate`` could publish a
    stratum from a PARTIAL set of decisions — it checked the supplied
    decisions' digests and acceptance rate, but never that every item in
    the trusted packet has a decision. A single bound acceptance could
    publish even if the packet contains many unreviewed items. With the
    trusted packet's stratum→identity map passed in, a stratum whose
    decisions do not cover EVERY packet item must NOT publish
    (fail-closed), whatever the rate of the partial set is."""
    packet_items = {
        '["konzum","mliječni proizvodi"]': {f"key-{i:04d}" for i in range(100)}
    }
    jsonl, digest = trusted_artifact(packet_items)
    decisions = [
        {
            "stratum": '["konzum","mliječni proizvodi"]',
            "accepted": True,
            "identity": "key-0000",
            "bound_sha256": digest,
        }
    ]
    result = gate(
        decisions, packet_sha256=digest, packet_items=packet_items, packet_jsonl=jsonl
    )
    assert result == {}


def test_gate_publishes_when_decisions_cover_every_packet_item() -> None:
    """Positive control: when the decisions cover EXACTLY the trusted
    packet's items and ≥98 % are accepted, the stratum publishes (the
    coverage check must not blanket-block)."""
    packet_items = {'["konzum","x"]': {f"item-{i}" for i in range(100)}}
    jsonl, digest = trusted_artifact(packet_items)
    decisions = [
        {"stratum": '["konzum","x"]', "accepted": True, "identity": f"item-{i}"}
        for i in range(98)
    ]
    decisions += [
        {"stratum": '["konzum","x"]', "accepted": False, "identity": f"item-{i}"}
        for i in range(98, 100)
    ]
    for decision in decisions:
        decision["bound_sha256"] = digest
    result = gate(
        decisions, packet_sha256=digest, packet_items=packet_items, packet_jsonl=jsonl
    )
    assert list(result) == ['["konzum","x"]']
    assert len(result['["konzum","x"]']) == 98


def test_gate_stratum_with_identity_outside_packet_does_not_publish() -> None:
    """The match is EXACT: a decision for an identity the trusted packet
    does not carry (or a stratum missing from the map) fails closed —
    the stratum does not publish."""
    packet_items = {'["konzum","x"]': {f"item-{i}" for i in range(100)}}
    jsonl, digest = trusted_artifact(packet_items)
    decisions = [
        {"stratum": '["konzum","x"]', "accepted": True, "identity": f"item-{i}"}
        for i in range(99)
    ]
    # One extra identity the packet does not carry.
    decisions.append(
        {"stratum": '["konzum","x"]', "accepted": True, "identity": "ghost-item"}
    )
    for decision in decisions:
        decision["bound_sha256"] = digest
    result = gate(
        decisions, packet_sha256=digest, packet_items=packet_items, packet_jsonl=jsonl
    )
    assert result == {}
    # And a stratum absent from the trusted map never publishes.
    dec2 = [
        {
            "stratum": '["other","y"]',
            "accepted": True,
            "identity": "item-0",
            "bound_sha256": digest,
        }
    ]
    assert (
        gate(dec2, packet_sha256=digest, packet_items=packet_items, packet_jsonl=jsonl)
        == {}
    )


def test_gate_malformed_packet_items_fails_closed() -> None:
    """The trusted stratum→identity map itself is validated fail-closed:
    a non-mapping, a non-string stratum key, a non-iterable identity
    collection or a non-string/blank identity raises ValueError. The map
    shape is checked BEFORE the artifact binding, so a consistent
    (here empty) artifact is supplied alongside each malformed map."""
    jsonl, digest = trusted_artifact({})
    dec = [
        {
            "stratum": '["s","x"]',
            "accepted": True,
            "identity": "item-0",
            "bound_sha256": digest,
        }
    ]
    with pytest.raises(ValueError):
        gate(
            dec,
            packet_sha256=digest,
            packet_items=cast(Mapping[str, Iterable[str]], ['["s","x"]']),
            packet_jsonl=jsonl,
        )
    with pytest.raises(ValueError):
        gate(
            dec, packet_sha256=digest, packet_items={"": {"item-0"}}, packet_jsonl=jsonl
        )
    with pytest.raises(ValueError):
        gate(
            dec,
            packet_sha256=digest,
            packet_items={'["s","x"]': "item-0"},
            packet_jsonl=jsonl,
        )
    with pytest.raises(ValueError):
        gate(
            dec,
            packet_sha256=digest,
            packet_items=cast(
                Mapping[str, Iterable[str]], {'["s","x"]': {"item-0", 42}}
            ),
            packet_jsonl=jsonl,
        )
    with pytest.raises(ValueError):
        gate(
            dec,
            packet_sha256=digest,
            packet_items={'["s","x"]': {"  "}},
            packet_jsonl=jsonl,
        )


def test_gate_without_packet_items_fails_closed() -> None:
    """Luna round-5 finding on #394 (head 192911b): ``packet_items`` was
    OPTIONAL, so ``gate`` could still publish a stratum from a PARTIAL
    set of decisions — even a SINGLE accepted decision published without
    exact identity coverage of the trusted packet. ``packet_items`` is
    now MANDATORY: a call that omits it must fail closed (the missing
    required argument — never a publishable stratum), and an explicit
    ``None`` must fail closed too (ValueError — nothing publishes).
    Since head e0fb58fd the artifact is mandatory as well, so both calls
    below supply ``packet_jsonl`` (and the trusted digest) — the failure
    under test is the missing/None ``packet_items``, not the artifact."""
    items = {'["konzum","x"]': {"acc-0"}}
    jsonl, digest = trusted_artifact(items)
    # A single bound acceptance: under the old contract this published.
    dec = [
        {
            "stratum": '["konzum","x"]',
            "accepted": True,
            "identity": "acc-0",
            "bound_sha256": digest,
        }
    ]
    # Omitted entirely -> the call itself fails closed (TypeError: the
    # mandatory argument is missing); a stratum can never publish
    # without the trusted packet's identity coverage. The omission is
    # deliberate — the type error IS the pinned contract — so the call
    # is cast away from the type checker on purpose.
    gate_untyped = cast(Any, gate)
    with pytest.raises(TypeError):
        gate_untyped(dec, packet_sha256=digest, packet_jsonl=jsonl)
    # Explicitly None -> fail closed (ValueError), nothing publishes.
    # The None is deliberate too (a caller may hold no map); it is cast
    # away from the type checker on purpose.
    with pytest.raises(ValueError):
        gate(
            dec,
            packet_sha256=digest,
            packet_items=cast(Mapping[str, Iterable[str]], None),
            packet_jsonl=jsonl,
        )


def test_gate_without_packet_jsonl_fails_closed() -> None:
    """Luna finding on #394 (head e0fb58fd): ``packet_jsonl`` was
    OPTIONAL, so ``gate`` could only TRUST the caller-supplied
    ``packet_items`` stratum→identity map (shape-validated, exact-match
    enforced) but never VERIFY it against a real artifact. A caller could
    omit ``packet_jsonl``, supply a minimal one-item map plus one matching
    accepted decision, and ``gate()`` would publish that stratum even
    though the REAL packet carries more unreviewed items. ``packet_jsonl``
    is now MANDATORY: the artifact must be supplied and its digest and
    identity map verified before publishing. A call that omits it fails
    closed (the missing required argument — never a publishable stratum),
    and an explicit ``None`` fails closed too (ValueError — nothing
    publishes). This is the RED-FIRST pin for the artifact-required
    contract: against a head where ``packet_jsonl`` is still optional the
    omitted call would publish (no TypeError) and this test fails."""
    trusted = "d" * 64
    # A single bound acceptance with a one-item map: under the old
    # (optional-artifact) contract this published on UNVERIFIED trust —
    # exactly the gap Luna flagged.
    dec = [
        {
            "stratum": '["konzum","x"]',
            "accepted": True,
            "identity": "acc-0",
            "bound_sha256": trusted,
        }
    ]
    # Omitted entirely -> the call itself fails closed (TypeError: the
    # mandatory argument is missing); a stratum can never publish
    # without the artifact's verification. The omission is deliberate —
    # the type error IS the pinned contract — so the call is cast away
    # from the type checker on purpose.
    gate_untyped = cast(Any, gate)
    with pytest.raises(TypeError):
        gate_untyped(
            dec,
            packet_sha256=trusted,
            packet_items={'["konzum","x"]': {"acc-0"}},
        )
    # Explicitly None -> fail closed (ValueError), nothing publishes.
    # The None is deliberate too (a caller may hold no artifact); it is
    # cast away from the type checker on purpose.
    with pytest.raises(ValueError):
        gate(
            dec,
            packet_sha256=trusted,
            packet_items={'["konzum","x"]': {"acc-0"}},
            packet_jsonl=cast(str, None),
        )


def test_gate_binds_packet_items_to_the_packet_artifact() -> None:
    """Luna finding on #394 (head 88640c2): ``packet_items`` is
    CALLER-SUPPLIED and was never verified against the packet identified
    by ``packet_sha256`` — a caller could pass a ONE-ITEM identity map
    plus one matching accepted decision, and the gate would publish the
    stratum even though the real packet (the artifact the digest names)
    carries more items (reproduced on 88640c2: a 4-item packet published
    from 1-of-4 reviewed items). The gate BINDS the map to the artifact:
    it re-hashes the JSONL (must equal ``packet_sha256``) and derives the
    expected stratum→identity map from the artifact itself — a caller map
    that does not match the artifact fails closed (``ValueError``), so a
    stratum can never publish on coverage the artifact does not carry.
    Since head e0fb58fd the artifact is MANDATORY (Luna finding): the
    omitted-artifact path that once trusted the caller's map unverified
    now fails closed at the signature (``TypeError``)."""
    packet = make_packet(stratum(4), rate=1.0, seed=7)
    records = [json.loads(line) for line in packet.jsonl.splitlines()]
    assert len(records) == 4, "fixture: the real packet must carry 4 items"
    st = records[0]["stratum"]
    identities = {record["identity"] for record in records}
    one = sorted(identities)[0]
    dec = [
        {
            "stratum": st,
            "identity": one,
            "accepted": True,
            "bound_sha256": packet.sha256,
        }
    ]
    one_item_map = {st: {one}}
    # NO artifact supplied -> the call fails closed at the signature
    # (TypeError: the mandatory argument is missing). Under the old
    # (optional-artifact) contract this TRUSTED the caller's one-item map
    # and published the stratum — the finding: the real packet carries 4
    # items, 3 of them never reviewed. The omission is deliberate — the
    # type error IS the pinned contract — so the call is cast away from
    # the type checker on purpose.
    gate_untyped = cast(Any, gate)
    with pytest.raises(TypeError):
        gate_untyped(dec, packet_sha256=packet.sha256, packet_items=one_item_map)
    # BOUND: with the artifact supplied, the one-item map does not match
    # the artifact's own coverage — fail closed, never publish.
    with pytest.raises(ValueError):
        gate(
            dec,
            packet_sha256=packet.sha256,
            packet_items=one_item_map,
            packet_jsonl=packet.jsonl,
        )
    # A caller map with an identity the artifact does not carry fails
    # closed too (the map cannot claim MORE coverage than the artifact).
    with pytest.raises(ValueError):
        gate(
            dec,
            packet_sha256=packet.sha256,
            packet_items={st: identities | {"ghost-item"}},
            packet_jsonl=packet.jsonl,
        )
    # A changed byte (digest mismatch) fails closed BEFORE any map use.
    tampered = packet.jsonl.replace("publish_candidate", "publish_candidatex", 1)
    with pytest.raises(ValueError):
        gate(
            dec,
            packet_sha256=packet.sha256,
            packet_items={st: identities},
            packet_jsonl=tampered,
        )
    # The artifact without a trusted digest fails closed (the digest is
    # the trust anchor; a jsonl alone cannot anchor it).
    with pytest.raises(ValueError):
        gate(dec, packet_items=one_item_map, packet_jsonl=packet.jsonl)
    # Non-string artifact fails closed.
    with pytest.raises(ValueError):
        gate(
            dec,
            packet_sha256=packet.sha256,
            packet_items=one_item_map,
            packet_jsonl=cast(str, 42),
        )
    # Malformed artifact line (digest valid, JSON not) fails closed.
    bad_jsonl = "not-json\n"
    with pytest.raises(ValueError):
        gate(
            dec,
            packet_sha256=batch_sha256(bad_jsonl),
            packet_items={},
            packet_jsonl=bad_jsonl,
        )
    # POSITIVE CONTROL: full coverage of the artifact + every decision
    # bound to the digest publishes (the binding must not block).
    full_dec = [
        {
            "stratum": st,
            "identity": identity,
            "accepted": True,
            "bound_sha256": packet.sha256,
        }
        for identity in sorted(identities)
    ]
    result = gate(
        full_dec,
        packet_sha256=packet.sha256,
        packet_items={st: identities},
        packet_jsonl=packet.jsonl,
    )
    assert list(result) == [st]
    assert len(result[st]) == 4


def test_gate_rejects_duplicate_identity_in_packet_artifact() -> None:
    """Luna finding 2 on #394 (re-review of head 9cdb6dee): the map
    derived from ``packet_jsonl`` collected identities into a SET, so a
    duplicated ``(stratum, identity)`` row in the artifact silently
    COLLAPSED — the gate rejected duplicate identities in DECISIONS but
    not in the artifact, and a hand-crafted/tampered JSONL carrying the
    same item twice passed the map check (reproduced on 9cdb6dee: a
    two-row artifact with one duplicated row published the stratum).
    The derivation must now fail closed: a duplicated ``(stratum,
    identity)`` pair in ``packet_jsonl`` raises ``ValueError`` BEFORE
    any decision is counted."""
    line = json.dumps(
        {"stratum": '["s","x"]', "identity": "a"},
        sort_keys=True,
        separators=(",", ":"),
    )
    bad_jsonl = line + "\n" + line + "\n"
    digest = batch_sha256(bad_jsonl)
    dec = [
        {
            "stratum": '["s","x"]',
            "identity": "a",
            "accepted": True,
            "bound_sha256": digest,
        }
    ]
    with pytest.raises(ValueError, match="duplicate"):
        gate(
            dec,
            packet_sha256=digest,
            packet_items={'["s","x"]': {"a"}},
            packet_jsonl=bad_jsonl,
        )
    # Positive control: the SAME rows with distinct identities (a
    # legitimate two-item artifact) must still pass — the rejection is
    # about DUPLICATES, not about multiple rows.
    line_b = json.dumps(
        {"stratum": '["s","x"]', "identity": "b"},
        sort_keys=True,
        separators=(",", ":"),
    )
    good_jsonl = line + "\n" + line_b + "\n"
    good_digest = batch_sha256(good_jsonl)
    dec2 = [
        {
            "stratum": '["s","x"]',
            "identity": "a",
            "accepted": True,
            "bound_sha256": good_digest,
        },
        {
            "stratum": '["s","x"]',
            "identity": "b",
            "accepted": True,
            "bound_sha256": good_digest,
        },
    ]
    result = gate(
        dec2,
        packet_sha256=good_digest,
        packet_items={'["s","x"]': {"a", "b"}},
        packet_jsonl=good_jsonl,
    )
    assert list(result) == ['["s","x"]']
    assert len(result['["s","x"]']) == 2


def test_gate_rejects_non_standard_json_constants_in_packet_artifact() -> None:
    """Luna finding 3 on #394 (re-review of head 9cdb6dee): the artifact
    parse used ``json.loads`` defaults, which ACCEPT the non-standard
    constants ``NaN``/``Infinity``/``-Infinity`` (reproduced on
    9cdb6dee: all three passed) — a packet whose bytes carry them is
    not strict JSON, and the gate must fail closed rather than parse a
    lenient dialect. A ``parse_constant`` handler now raises
    ``ValueError`` on any of the three; the record is still validated
    as before."""
    for constant in ("NaN", "Infinity", "-Infinity"):
        bad_line = (
            '{"stratum": "[\\"s\\",\\"x\\"]", "identity": "a", '
            f'"confidence": {constant}'
            "}"
        )
        bad_jsonl = bad_line + "\n"
        digest = batch_sha256(bad_jsonl)
        dec = [
            {
                "stratum": '["s","x"]',
                "identity": "a",
                "accepted": True,
                "bound_sha256": digest,
            }
        ]
        with pytest.raises(ValueError, match=constant):
            gate(
                dec,
                packet_sha256=digest,
                packet_items={'["s","x"]': {"a"}},
                packet_jsonl=bad_jsonl,
            )
    # Positive control: a strict-JSON artifact (finite numbers only)
    # still passes — the handler rejects only the non-standard constants.
    good_line = '{"stratum": "[\\"s\\",\\"x\\"]", "identity": "a", "confidence": 0.95}'
    good_jsonl = good_line + "\n"
    good_digest = batch_sha256(good_jsonl)
    dec2 = [
        {
            "stratum": '["s","x"]',
            "identity": "a",
            "accepted": True,
            "bound_sha256": good_digest,
        }
    ]
    result = gate(
        dec2,
        packet_sha256=good_digest,
        packet_items={'["s","x"]': {"a"}},
        packet_jsonl=good_jsonl,
    )
    assert list(result) == ['["s","x"]']
