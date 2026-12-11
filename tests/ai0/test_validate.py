"""Tests for scripts/ai0/validate.py — cjena-crawler#331 (AI0-ENRICH#3).

The deterministic validator sits BETWEEN an AI proposal and publication.
``scripts/ai0/enrich_batch.py`` (#330) already does schema/type validation;
these tests pin the DETERMINISTIC SEMANTIC cross-check against the RAW row:
the ten contract rules, amendment [B25]'s closed allowlist (no free-text /
Croatian prose publishable), and the owner final-review additions
(product_kind negative classification, search_exclusions, provenance).

Pure data in, pure verdict out — no DB, no network, no clock, no live
SGLang. The required ticket fixtures are covered here:

* ``'MLIJ.TRAJ.2,8% 1L'`` -> accepted (valid reformatting);
* an invented adjective in normalised_name -> rejected (new word);
* pack ``6x1L`` vs raw ``1L`` -> ``pack_conflict`` (routes to the RC3
  report, NOT published);
* bad EAN check digit -> rejected;
* brand hallucination -> rejected.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.ai0.validate import (
    ROUTE_PUBLISH_CANDIDATE,
    ROUTE_QUARANTINE,
    ROUTE_RC3_REPORT,
    Verdict,
    batch_sha256,
    ean_checksum_ok,
    name_is_reformat,
    validate,
)
from service.product_names_tables import load_tables

VALID_EAN = "3850171710119"  # valid GTIN-13
BAD_EAN = "3850171710118"  # same body, check digit off by one


def make_row(**over: Any) -> dict[str, Any]:
    """One queue row in the #329 output shape, carrying the ticket fixture."""
    row: dict[str, Any] = {
        "chain": "konzum",
        "raw_name": "MLIJ.TRAJ.2,8% 1L",
        "ean": VALID_EAN,
        "unit": "l",
        "quantity": "1",
        "unit_quantity_pairs": [["l", "1"]],
        "brand": "Dalekovo",
        "category": "mliječni proizvodi",
        "key": "0" * 64,
        "work_key": "f" * 64,
        "source_row_hash": "a" * 64,
        "prompt_version": "1",
        "validator_version": "1",
        "model_id": "qwen",
    }
    row.update(over)
    return row


GOOD_PROVENANCE: dict[str, Any] = {
    "source": "ai_proposal",
    "batch_id": "b" * 12,
    "model_id": "qwen",
    "prompt_version": "1",
    "validator_version": "1",
    "review_status": "auto_validated",
    "reviewed_by": None,
    "reviewed_at": None,
}


def make_proposal(**over: Any) -> dict[str, Any]:
    """A proposal that satisfies EVERY contract rule against make_row()."""
    proposal: dict[str, Any] = {
        "provenance": dict(GOOD_PROVENANCE),
        "normalised_name": "mlijeko trajno 2,8% 1 l",
        "brand": "Dalekovo",
        "category": "mliječni proizvodi",
        "pack": {"qty": 1.0, "unit": "l", "multipack": None},
        "variant": {
            "fat_pct": 2.8,
            "uht": True,
            "size": "1 l",
            "count": None,
            "washes": None,
            "sheets": None,
            "pieces": None,
        },
        "staple_bucket_tag": "milk",
        "synonyms": ["trajno"],
        "brand_aliases": ["dalekovo"],
        "product_kind": "dairy",
        "search_exclusions": [],
        "confidence": 0.95,
    }
    proposal.update(over)
    return proposal


def assert_rejected(verdict: Verdict, code: str) -> None:
    assert not verdict.ok, f"expected rejection, got {verdict}"
    assert code in verdict.reasons, f"{code} not in {verdict.reasons}"


# ---------------------------------------------------------------------------
# The accepted fixture (ticket-required)
# ---------------------------------------------------------------------------


def test_accepts_mlij_traj_fixture() -> None:
    """'MLIJ.TRAJ.2,8% 1L' -> accepted: the normalised name is a pure
    reformatting (MLIJ->mlijeko, TRAJ->trajno via the reviewed abbreviation
    table), the pack agrees with canonicalise_pack, and every other rule
    holds."""
    verdict = validate(make_proposal(), make_row())
    assert verdict.ok, f"expected acceptance, got {verdict}"
    assert verdict.reasons == ()
    assert verdict.route == ROUTE_PUBLISH_CANDIDATE


def test_verdict_shape() -> None:
    verdict = validate(make_proposal(), make_row())
    assert isinstance(verdict, Verdict)
    assert isinstance(verdict.ok, bool)
    assert isinstance(verdict.reasons, tuple)
    assert isinstance(verdict.details, tuple)
    assert len(verdict.reasons) == len(verdict.details)


# ---------------------------------------------------------------------------
# Rule 1: pack agrees with canonicalise_pack on the raw row
# ---------------------------------------------------------------------------


def test_pack_conflict_6x1l_vs_raw_1l() -> None:
    """Ticket-required fixture: proposal pack 6x1L against a raw row whose
    canonical pack is 1L -> pack_conflict, routed to the RC3 report."""
    row = make_row(raw_name="MLIJEKO 1L", quantity="1", unit="l")
    proposal = make_proposal(
        normalised_name="mlijeko 1 l",
        pack={"qty": 6.0, "unit": "l", "multipack": 6},
    )
    verdict = validate(proposal, row)
    assert_rejected(verdict, "pack_conflict")
    assert verdict.route == ROUTE_RC3_REPORT


def test_pack_conflict_is_the_only_reason_for_a_clean_row() -> None:
    row = make_row(raw_name="MLIJEKO 1L", quantity="1", unit="l")
    proposal = make_proposal(
        normalised_name="mlijeko 1 l",
        pack={"qty": 6.0, "unit": "l", "multipack": 6},
    )
    assert validate(proposal, row).reasons == ("pack_conflict",)


def test_pack_conflict_when_canonical_pack_is_untrusted() -> None:
    """Fail-closed: a raw row with NO pack evidence cannot confirm a
    numeric pack. An asserted pack is a conflict; an all-null pack is
    consistent (but rule 3 then demands a unit+qty anyway)."""
    row = make_row(raw_name="MLIJEKO", quantity=None, unit=None)
    asserted = make_proposal(
        normalised_name="mlijeko",
        pack={"qty": 1.0, "unit": "l", "multipack": None},
    )
    assert_rejected(validate(asserted, row), "pack_conflict")


def test_pack_unit_must_match_canonical_base_unit() -> None:
    """canonicalise_pack resolves 1 kg rows to base 'kg'; a proposal
    claiming 'l' conflicts (rule 3 still accepts 'l' as a unit in itself —
    the disagreement with the raw row is what rule 1 refuses)."""
    row = make_row(raw_name="ŠEĆER 1KG", quantity="1", unit="kg")
    proposal = make_proposal(
        normalised_name="šećer 1 kg",
        pack={"qty": 1.0, "unit": "l", "multipack": None},
    )
    verdict = validate(proposal, row)
    assert_rejected(verdict, "pack_conflict")


def test_pack_not_an_object_is_pack_conflict() -> None:
    proposal = make_proposal(pack="1 l")
    assert_rejected(validate(proposal, make_row()), "pack_conflict")


# ---------------------------------------------------------------------------
# Rule 2: EAN checksum (standard mod-10 / GTIN check digit)
# ---------------------------------------------------------------------------


def test_bad_ean_check_digit_rejected() -> None:
    """Ticket-required fixture: bad EAN check digit -> rejected."""
    verdict = validate(make_proposal(), make_row(ean=BAD_EAN))
    assert_rejected(verdict, "ean_checksum")


def test_ean_aggregate_with_one_bad_part_rejected() -> None:
    """extract_names aggregates distinct EANs with ',' — every part must
    pass the checksum."""
    verdict = validate(make_proposal(), make_row(ean=f"{VALID_EAN},{BAD_EAN}"))
    assert_rejected(verdict, "ean_checksum")


def test_ean_missing_fail_closed() -> None:
    verdict = validate(make_proposal(), make_row(ean=None))
    assert_rejected(verdict, "ean_missing")


def test_ean_checksum_helper() -> None:
    assert ean_checksum_ok(VALID_EAN)
    assert not ean_checksum_ok(BAD_EAN)
    assert not ean_checksum_ok("385017171011")  # 12 digits
    assert not ean_checksum_ok("")
    assert not ean_checksum_ok(None)
    assert not ean_checksum_ok("385017171O119")  # letter O
    # EAN-8 and GTIN-14 bodies are valid GTIN shapes too.
    assert ean_checksum_ok("96385074")
    assert ean_checksum_ok("12345678901231")


# ---------------------------------------------------------------------------
# Rule 3: unit in {kg, l, kom} with a sane qty
# ---------------------------------------------------------------------------


def test_unit_outside_closed_set_rejected() -> None:
    verdict = validate(
        make_proposal(pack={"qty": 1.0, "unit": "ml", "multipack": None}),
        make_row(),
    )
    assert_rejected(verdict, "unit_invalid")


def test_unit_casefolded_is_accepted() -> None:
    """'L' is the same unit as 'l' (reformatting); rule 1 compares against
    the canonical base unit casefolded."""
    row = make_row(raw_name="MLIJEKO 1L", quantity="1", unit="l")
    proposal = make_proposal(
        normalised_name="mlijeko 1 l",
        pack={"qty": 1.0, "unit": "L", "multipack": None},
    )
    assert validate(proposal, row).ok


def test_non_positive_qty_rejected() -> None:
    for bad in (0, -1.0):
        verdict = validate(
            make_proposal(pack={"qty": bad, "unit": "l", "multipack": None}),
            make_row(),
        )
        assert_rejected(verdict, "qty_invalid")


def test_implausible_qty_rejected() -> None:
    """5000 l exceeds the plausible retail volume range (pack_size: 500 l)."""
    verdict = validate(
        make_proposal(pack={"qty": 5000.0, "unit": "l", "multipack": None}),
        make_row(),
    )
    assert_rejected(verdict, "qty_invalid")


def test_non_numeric_qty_rejected() -> None:
    verdict = validate(
        make_proposal(pack={"qty": "1", "unit": "l", "multipack": None}),
        make_row(),
    )
    assert_rejected(verdict, "qty_invalid")


def test_missing_qty_rejected() -> None:
    verdict = validate(
        make_proposal(pack={"qty": None, "unit": "l", "multipack": None}),
        make_row(),
    )
    assert_rejected(verdict, "qty_invalid")


def test_kom_qty_must_be_positive_integer() -> None:
    verdict = validate(
        make_proposal(pack={"qty": 2.5, "unit": "kom", "multipack": None}),
        make_row(),
    )
    assert_rejected(verdict, "qty_invalid")


def test_multipack_must_be_positive_integer_or_null() -> None:
    verdict = validate(
        make_proposal(pack={"qty": 1.0, "unit": "l", "multipack": 0}),
        make_row(),
    )
    assert_rejected(verdict, "multipack_invalid")


# ---------------------------------------------------------------------------
# Rule 4: normalised_name tokens all derivable from raw (name_is_reformat)
# ---------------------------------------------------------------------------


def test_invented_adjective_rejected() -> None:
    """Ticket-required fixture: an invented adjective in normalised_name ->
    rejected (new word not derivable from raw)."""
    proposal = make_proposal(normalised_name="svježe mlijeko trajno 2,8% 1 l")
    verdict = validate(proposal, make_row())
    assert_rejected(verdict, "name_not_reformat")


def test_dropped_raw_word_rejected() -> None:
    """Reformatting never DROPS a raw word either: TRAJ has no counterpart
    in the normalised name."""
    proposal = make_proposal(normalised_name="mlijeko 2,8% 1 l")
    assert_rejected(validate(proposal, make_row()), "name_not_reformat")


def test_changed_number_rejected() -> None:
    proposal = make_proposal(normalised_name="mlijeko trajno 3,0% 1 l")
    assert_rejected(validate(proposal, make_row()), "name_not_reformat")


def test_name_is_reformat_accepts_pure_reformatting() -> None:
    tables = load_tables()
    abbrev = tables.abbrev
    # the ticket fixture: MLIJ/TRAJ expand via the reviewed table
    assert name_is_reformat("MLIJ.TRAJ.2,8% 1L", "mlijeko trajno 2,8% 1 l", abbrev)
    # case folding alone
    assert name_is_reformat("MLIJEKO 1L", "mlijeko 1 l", abbrev)
    # diacritic restoration (fold equivalence covers the #294 table rows)
    assert name_is_reformat("SECER 1KG", "šećer 1 kg", abbrev)
    # abbreviation in the reverse direction (raw full word, normalised abbridged)
    assert name_is_reformat("MLIJEKO 1L", "mlij 1 l", abbrev)


def test_name_is_reformat_rejects_new_or_dropped_words() -> None:
    tables = load_tables()
    abbrev = tables.abbrev
    # new word
    assert not name_is_reformat("MLIJEKO 1L", "svježe mlijeko 1 l", abbrev)
    # dropped word
    assert not name_is_reformat("MLIJEKO CJELOVITO 1L", "mlijeko 1 l", abbrev)
    # changed number
    assert not name_is_reformat("MLIJEKO 1L", "mlijeko 2 l", abbrev)
    # garbage input
    assert not name_is_reformat("", "mlijeko 1 l", abbrev)
    assert not name_is_reformat(None, "mlijeko 1 l", abbrev)
    assert not name_is_reformat("MLIJEKO 1L", 5, abbrev)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Rule 5: brand appears in the raw name or the chain brand field
# ---------------------------------------------------------------------------


def test_brand_hallucination_rejected() -> None:
    """Ticket-required fixture: brand not in the raw name nor the chain
    brand field -> rejected."""
    proposal = make_proposal(brand="Dalmacija")
    verdict = validate(proposal, make_row())
    assert_rejected(verdict, "brand_not_in_source")


def test_brand_missing_when_row_carries_one() -> None:
    """Fail-closed: the row has a brand, the proposal dropped it."""
    verdict = validate(make_proposal(brand=None), make_row())
    assert_rejected(verdict, "brand_missing")


def test_brand_ok_via_raw_name() -> None:
    """The brand may appear in the raw name even when the row's brand
    field is empty."""
    row = make_row(raw_name="MLIJEKO DALEKOVO 2,8% 1L", brand=None)
    proposal = make_proposal(
        normalised_name="mlijeko dalekovo 2,8% 1 l", brand="Dalekovo"
    )
    assert validate(proposal, row).ok


def test_brand_ok_via_chain_brand_field() -> None:
    """The brand need not appear in the raw name when the chain brand
    field carries it (the base fixture exercises exactly this)."""
    assert validate(make_proposal(), make_row()).ok


def test_alias_token_of_multiword_row_brand_passes() -> None:
    """Luna finding 2 on #389 (round 3): the chain brand field's words are
    folded token sources — a single-word alias of a MULTIWORD row brand
    must trace to its tokens, not only to the whole folded string."""
    row = make_row(brand="Dalekovo Vedro")
    proposal = make_proposal(brand="Dalekovo Vedro", brand_aliases=["dalekovo"])
    assert validate(proposal, row).ok


def test_alias_of_multiword_row_brand_different_case_passes() -> None:
    """Luna finding 2 on #389 (round 3): the alias may differ in CASING
    from the row brand — folded token comparison, not string equality."""
    row = make_row(brand="DALEKOVO VEDRO")
    proposal = make_proposal(brand="Dalekovo Vedro", brand_aliases=["dalekovo"])
    assert validate(proposal, row).ok


def test_exclusion_token_of_multiword_row_brand_passes() -> None:
    """Luna finding 2 on #389 (round 3): search_exclusions tokens trace to
    the row brand's folded tokens too."""
    row = make_row(brand="Dalekovo Vedro")
    proposal = make_proposal(
        brand="Dalekovo Vedro",
        synonyms=[],
        brand_aliases=[],
        variant={
            "fat_pct": 2.8,
            "uht": True,
            "size": "1 l",
            "count": None,
            "washes": None,
            "sheets": None,
            "pieces": None,
        },
        staple_bucket_tag="milk",
        product_kind="dairy",
        search_exclusions=["vedro"],
    )
    assert validate(proposal, row).ok


def test_multiword_brand_in_raw_name_passes() -> None:
    """Luna finding 2 on #389: a MULTIWORD brand present in the source
    must not be rejected — the brand's token SEQUENCE is compared
    against the raw name / chain-brand text, not as one folded string."""
    row = make_row(raw_name="STUDENI CAJ LIMUN 1L", brand=None)
    proposal = make_proposal(
        normalised_name="studeni caj limun 1 l",
        brand="Studeni Caj",
        synonyms=[],
        brand_aliases=[],
        variant={
            "fat_pct": None,
            "uht": None,
            "size": None,
            "count": None,
            "washes": None,
            "sheets": None,
            "pieces": None,
        },
        staple_bucket_tag=None,
        product_kind="drinks",
    )
    assert validate(proposal, row).ok


def test_multiword_brand_in_chain_brand_field_passes() -> None:
    """Luna finding 2 on #389: a multiword brand carried by the chain
    brand field passes even when the raw name does not repeat it."""
    row = make_row(raw_name="CAJ LIMUN 1L", brand="Studeni Caj")
    proposal = make_proposal(
        normalised_name="caj limun 1 l",
        brand="Studeni Caj",
        synonyms=[],
        brand_aliases=[],
        variant={
            "fat_pct": None,
            "uht": None,
            "size": None,
            "count": None,
            "washes": None,
            "sheets": None,
            "pieces": None,
        },
        staple_bucket_tag=None,
        product_kind="drinks",
    )
    assert validate(proposal, row).ok


def test_multiword_brand_not_in_source_rejected() -> None:
    """Luna finding 2 on #389: the sequence check must still reject a
    brand whose tokens do NOT all appear (in order) in the source."""
    row = make_row(raw_name="STUDENI CAJ LIMUN 1L", brand=None)
    proposal = make_proposal(
        normalised_name="studeni caj limun 1 l",
        brand="Caj Studeni",  # tokens present but reordered — conservative
    )
    verdict = validate(proposal, row)
    # "Caj Studeni" as an ordered sequence is not in the raw name; the
    # conservative reading rejects it (a brand name is a fixed phrase).
    assert_rejected(verdict, "brand_not_in_source")


# ---------------------------------------------------------------------------
# Rule 6: confidence >= 0.8
# ---------------------------------------------------------------------------


def test_low_confidence_rejected() -> None:
    verdict = validate(make_proposal(confidence=0.79), make_row())
    assert_rejected(verdict, "low_confidence")


def test_confidence_boundary_08_passes() -> None:
    assert validate(make_proposal(confidence=0.8), make_row()).ok


def test_confidence_out_of_range_rejected() -> None:
    for bad in (1.5, -0.2):
        assert_rejected(
            validate(make_proposal(confidence=bad), make_row()), "low_confidence"
        )


def test_confidence_not_a_number_rejected() -> None:
    assert_rejected(
        validate(make_proposal(confidence="0.95"), make_row()), "low_confidence"
    )


# ---------------------------------------------------------------------------
# Rule 7: count attributes agree with numbers in the raw name
# ---------------------------------------------------------------------------


def test_count_attribute_not_in_raw_rejected() -> None:
    proposal = make_proposal(
        variant={
            "fat_pct": 2.8,
            "uht": True,
            "size": "1 l",
            "count": None,
            "washes": 99,
            "sheets": None,
            "pieces": None,
        }
    )
    assert_rejected(validate(proposal, make_row()), "count_not_in_raw")


def test_count_attribute_present_in_raw_passes() -> None:
    """The raw name carries the number 1 ('1L'); pieces=1 agrees."""
    proposal = make_proposal(
        variant={
            "fat_pct": 2.8,
            "uht": True,
            "size": "1 l",
            "count": None,
            "washes": None,
            "sheets": None,
            "pieces": 1,
        }
    )
    assert validate(proposal, make_row()).ok


def test_variant_not_an_object_rejected() -> None:
    assert_rejected(
        validate(make_proposal(variant=None), make_row()), "variant_invalid"
    )


# ---------------------------------------------------------------------------
# Rule 8 + owner addition 1: bucket tag registry / product_kind closed list
# ---------------------------------------------------------------------------


def test_unknown_bucket_tag_rejected() -> None:
    verdict = validate(make_proposal(staple_bucket_tag="cereals"), make_row())
    assert_rejected(verdict, "unknown_bucket_tag")


def test_null_bucket_tag_passes() -> None:
    """A non-staple row carries tag null — that is in the registry."""
    assert validate(make_proposal(staple_bucket_tag=None), make_row()).ok


def test_ambiguous_product_kind_quarantines() -> None:
    """Owner final review 10.12: 'ambiguous' => quarantine, never publish."""
    verdict = validate(make_proposal(product_kind="ambiguous"), make_row())
    assert_rejected(verdict, "ambiguous_product_kind")
    assert verdict.route == ROUTE_QUARANTINE


def test_unknown_product_kind_rejected() -> None:
    verdict = validate(make_proposal(product_kind="vegetable"), make_row())
    assert_rejected(verdict, "unknown_product_kind")


# ---------------------------------------------------------------------------
# Rule 9 + B25: synonyms/aliases are short tokens, never sentences;
# every token must be present in the source names or a reviewed dictionary.
# ---------------------------------------------------------------------------


def test_synonym_sentence_rejected() -> None:
    verdict = validate(make_proposal(synonyms=["ovo je punomasno mlijeko"]), make_row())
    assert_rejected(verdict, "synonym_invalid")


def test_synonym_too_many_words_rejected() -> None:
    verdict = validate(
        make_proposal(synonyms=["trajno mlijeko 2,8% punomasno"]), make_row()
    )
    assert_rejected(verdict, "synonym_invalid")


def test_synonym_token_not_in_source_rejected() -> None:
    """B25: a token that is neither in the raw name nor in a reviewed
    dictionary (abbreviation expansions / diacritics / keep_case) is not
    publishable."""
    verdict = validate(make_proposal(synonyms=["eksoticni"]), make_row())
    assert_rejected(verdict, "synonym_invalid")


def test_synonym_number_must_be_in_raw() -> None:
    verdict = validate(make_proposal(synonyms=["mlijeko 9,9"]), make_row())
    assert_rejected(verdict, "synonym_invalid")


def test_brand_alias_must_trace_to_source_or_brand_field() -> None:
    verdict = validate(make_proposal(brand_aliases=["dalmacija"]), make_row())
    assert_rejected(verdict, "synonym_invalid")


# ---------------------------------------------------------------------------
# Rule 10: clean branch names keep every address token
# ---------------------------------------------------------------------------


STORE_ROW: dict[str, Any] = {
    "chain": "konzum",
    "store": "Tommy",
    "address": "Ilica 331",
    "city": "Zagreb",
    "key": "0" * 64,
}


def test_branch_missing_provenance_rejected() -> None:
    """Luna FIX on #389: provenance is REQUIRED on every published
    attribute — a branch proposal without provenance must NOT reach
    publish_candidate."""
    verdict = validate({"branch_names": ["ilica-331"]}, STORE_ROW)
    assert_rejected(verdict, "provenance_invalid")
    assert verdict.route == ROUTE_QUARANTINE


def test_branch_invalid_provenance_rejected() -> None:
    """Luna FIX on #389: provenance on a branch proposal is validated the
    same way as on a product proposal."""
    prov = dict(GOOD_PROVENANCE, review_status="approved")
    verdict = validate({"branch_names": ["ilica-331"], "provenance": prov}, STORE_ROW)
    assert_rejected(verdict, "provenance_invalid")


def test_branch_valid_passes() -> None:
    verdict = validate(
        {"branch_names": ["ilica-331"], "provenance": dict(GOOD_PROVENANCE)},
        STORE_ROW,
    )
    assert verdict.ok, f"expected acceptance, got {verdict}"
    assert verdict.route == ROUTE_PUBLISH_CANDIDATE


def test_branch_tokens_lost_rejected() -> None:
    """The '331' address token must survive into the clean branch name."""
    verdict = validate({"branch_names": ["ilica"]}, STORE_ROW)
    assert_rejected(verdict, "branch_tokens_lost")


def test_branch_bad_slug_rejected() -> None:
    assert_rejected(
        validate({"branch_names": ["Ilica 331"]}, STORE_ROW), "branch_slug_invalid"
    )


def test_branch_empty_list_rejected() -> None:
    assert_rejected(validate({"branch_names": []}, STORE_ROW), "branch_slug_invalid")


# ---------------------------------------------------------------------------
# Owner addition 2: search_exclusions are tokens, data only
# ---------------------------------------------------------------------------


def test_search_exclusions_multiword_rejected() -> None:
    verdict = validate(make_proposal(search_exclusions=["fresh juice"]), make_row())
    assert_rejected(verdict, "search_exclusions_invalid")


def test_search_exclusions_english_illustration_rejected() -> None:
    """Luna finding 3 on #389: the schema's illustrative tokens
    (juice/flavoured/scented) are not traceable to source, dictionary or
    the product-kind class list — the conservative reading rejects them
    (they become publishable only via a reviewed dictionary addition)."""
    verdict = validate(make_proposal(search_exclusions=["juice"]), make_row())
    assert_rejected(verdict, "search_exclusions_invalid")


def test_search_exclusions_empty_token_rejected() -> None:
    verdict = validate(make_proposal(search_exclusions=[""]), make_row())
    assert_rejected(verdict, "search_exclusions_invalid")


def test_search_exclusions_invented_claim_rejected() -> None:
    """Luna finding 3 on #389: an invented product claim is not a valid
    exclusion token — each token must be traceable to the source names,
    the reviewed dictionary, or the product-kind class list."""
    verdict = validate(make_proposal(search_exclusions=["bezlekova"]), make_row())
    assert_rejected(verdict, "search_exclusions_invalid")


def test_search_exclusions_product_kind_class_passes() -> None:
    """The schema describes search_exclusions as product-kind
    CLASSES/tokens — a product_kind enum value is a reviewed class."""
    assert validate(make_proposal(search_exclusions=["drinks"]), make_row()).ok


def test_search_exclusions_source_token_passes() -> None:
    """A token present in the raw name is traceable to the source."""
    row = make_row(raw_name="CAJ LIMUN 1L")
    proposal = make_proposal(
        normalised_name="caj limun 1 l",
        synonyms=[],
        staple_bucket_tag=None,
        product_kind="drinks",
        search_exclusions=["limun"],
    )
    assert validate(proposal, row).ok


def test_search_exclusions_dictionary_token_passes() -> None:
    """A token from the reviewed #294 dictionary is traceable."""
    assert validate(make_proposal(search_exclusions=["mlijeko"]), make_row()).ok


# ---------------------------------------------------------------------------
# Amendment [B25]: closed allowlist — no free-text notes / Croatian prose
# ---------------------------------------------------------------------------


def test_free_text_field_not_in_allowlist() -> None:
    proposal = make_proposal()
    proposal["notes"] = "Ovaj proizvod je odlican i preporucavamo ga svima."
    assert_rejected(validate(proposal, make_row()), "field_not_in_allowlist")


def test_croatian_prose_description_rejected() -> None:
    proposal = make_proposal()
    proposal["description"] = "savršena kombinacija okusa"
    assert_rejected(validate(proposal, make_row()), "field_not_in_allowlist")


def test_optional_schema_field_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Luna finding 1 on #389: the allowlist is built from ALL schema
    property names (+ provenance), not only the required ones — a valid
    OPTIONAL schema field must not be rejected."""
    from scripts.ai0 import validate as validate_mod

    schema = json.loads(
        (Path(validate_mod.__file__).parent / "schema.json").read_text(encoding="utf-8")
    )
    # Simulate a schema evolution: an optional field added to properties
    # but not to required (the current schema has every property required,
    # so the bug is latent today — pinned here against schema drift).
    schema["properties"]["allergen_note"] = {"type": ["string", "null"]}
    monkeypatch.setattr(validate_mod, "_SCHEMA_CACHE", schema)
    proposal = make_proposal()
    proposal["allergen_note"] = "Sadrzi mlijeko"
    assert validate(proposal, make_row()).ok


def test_branch_extra_field_not_in_allowlist() -> None:
    assert_rejected(
        validate({"branch_names": ["ilica-331"], "notes": "x"}, STORE_ROW),
        "field_not_in_allowlist",
    )


# ---------------------------------------------------------------------------
# Owner addition 3: provenance + review status
# ---------------------------------------------------------------------------


def test_provenance_valid_passes() -> None:
    proposal = make_proposal(provenance=dict(GOOD_PROVENANCE))
    assert validate(proposal, make_row()).ok


def test_provenance_missing_entirely_rejected() -> None:
    """B25: provenance + review status on EVERY published attribute."""
    proposal = make_proposal()
    del proposal["provenance"]
    assert_rejected(validate(proposal, make_row()), "provenance_invalid")


def test_provenance_missing_field_rejected() -> None:
    prov = dict(GOOD_PROVENANCE)
    del prov["batch_id"]
    assert_rejected(
        validate(make_proposal(provenance=prov), make_row()), "provenance_invalid"
    )


def test_provenance_unknown_source_rejected() -> None:
    prov = dict(GOOD_PROVENANCE, source="llm")
    assert_rejected(
        validate(make_proposal(provenance=prov), make_row()), "provenance_invalid"
    )


def test_provenance_unknown_review_status_rejected() -> None:
    prov = dict(GOOD_PROVENANCE, review_status="approved")
    assert_rejected(
        validate(make_proposal(provenance=prov), make_row()), "provenance_invalid"
    )


def test_reviewed_status_requires_reviewer_and_time() -> None:
    """A human-reviewed status binds to a reviewer and a timestamp."""
    prov = dict(GOOD_PROVENANCE, review_status="reviewed", reviewed_by=None)
    assert_rejected(
        validate(make_proposal(provenance=prov), make_row()), "provenance_invalid"
    )


def test_batch_sha256_binds_approval_to_exact_bytes() -> None:
    """B25: approval binds to the exact artifact; a changed byte voids it."""
    digest_a = batch_sha256(b'{"proposal": 1}')
    digest_b = batch_sha256(b'{"proposal": 2}')
    assert digest_a != digest_b
    assert batch_sha256(b'{"proposal": 1}') == digest_a  # same bytes
    assert len(digest_a) == 64


# ---------------------------------------------------------------------------
# Malformed inputs fail closed (never raise)
# ---------------------------------------------------------------------------


def test_non_dict_proposal_rejected() -> None:
    assert_rejected(validate("mlijeko", make_row()), "proposal_invalid")


def test_non_dict_row_rejected() -> None:
    assert_rejected(validate(make_proposal(), "MLIJEKO 1L"), "row_invalid")


def test_unhashable_product_kind_does_not_raise() -> None:
    """Luna finding 4 on #389: malformed proposal values must never
    raise — an unhashable product_kind quarantines, it does not crash."""
    verdict = validate(make_proposal(product_kind=["dairy"]), make_row())
    assert not verdict.ok
    assert verdict.route == ROUTE_QUARANTINE
    assert "unknown_product_kind" in verdict.reasons


def test_unhashable_bucket_tag_does_not_raise() -> None:
    verdict = validate(make_proposal(staple_bucket_tag=["milk"]), make_row())
    assert_rejected(verdict, "unknown_bucket_tag")


def test_unhashable_review_status_does_not_raise() -> None:
    prov = dict(GOOD_PROVENANCE, review_status=["reviewed"])
    verdict = validate(make_proposal(provenance=prov), make_row())
    assert_rejected(verdict, "provenance_invalid")


def test_unhashable_provenance_source_does_not_raise() -> None:
    prov = dict(GOOD_PROVENANCE, source={"ai_proposal"})
    verdict = validate(make_proposal(provenance=prov), make_row())
    assert_rejected(verdict, "provenance_invalid")


def test_extra_provenance_key_rejected() -> None:
    """Luna finding 1 on #389: the closed allowlist covers provenance keys
    too — a free-text key inside ``provenance`` must NOT reach a publish
    candidate; it is rejected as ``provenance_invalid``."""
    prov = dict(GOOD_PROVENANCE, notes="savršena kombinacija okusa")
    verdict = validate(make_proposal(provenance=prov), make_row())
    assert_rejected(verdict, "provenance_invalid")
    assert verdict.route == ROUTE_QUARANTINE


def test_extra_provenance_key_free_text_not_published() -> None:
    """Luna finding 1 on #389: a free-text key inside provenance is never
    publishable — same closed-allowlist reading as [B25] top-level fields."""
    prov = dict(GOOD_PROVENANCE, description="ukusna i kvalitetna")
    verdict = validate(make_proposal(provenance=prov), make_row())
    assert not verdict.ok
    assert verdict.route == ROUTE_QUARANTINE


def test_checker_exception_becomes_quarantined(monkeypatch: pytest.MonkeyPatch) -> None:
    """Luna finding 4 on #389: ANY exception raised inside a checker is
    converted into a quarantined invalid-input verdict, never propagated."""
    from scripts.ai0 import validate as validate_mod

    def boom(proposal: dict[str, Any]) -> list[tuple[str, str]]:
        raise RuntimeError("simulated checker crash")

    monkeypatch.setattr(validate_mod, "_check_confidence", boom)
    verdict = validate(make_proposal(), make_row())
    assert not verdict.ok
    assert verdict.route == ROUTE_QUARANTINE
    assert verdict.reasons == ("proposal_invalid",)
    assert "simulated checker crash" in verdict.details[0]


def test_route_rc3_wins_over_other_reasons() -> None:
    """pack_conflict routes to the RC3 report even when other rules also
    fail."""
    row = make_row(raw_name="MLIJEKO 1L", quantity="1", unit="l")
    proposal = make_proposal(
        normalised_name="mlijeko 1 l",
        confidence=0.5,
        pack={"qty": 6.0, "unit": "l", "multipack": 6},
    )
    verdict = validate(proposal, row)
    assert_rejected(verdict, "pack_conflict")
    assert_rejected(verdict, "low_confidence")
    assert verdict.route == ROUTE_RC3_REPORT
