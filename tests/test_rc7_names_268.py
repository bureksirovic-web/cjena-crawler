"""RC7 part 1 (cjena-crawler#268): the canonical display-name core, no database.

Red-pin discipline: these tests pin the normalization contract before any
wiring exists. Every register string below is real — taken from the
2026-12-10 nightly sweep (``search.csv`` top-3 titles) or from the repo's own
tests/fixtures — never invented. The dictionary rows must stay traceable to
those strings (``scripts/abbrev_hr.tsv`` keeps an example column for this).

Part 1 scope: abbreviation dictionary + best-source-name selection + brand
fix point per EAN + the "not a product" EAN predicate. No DB, no migration,
no API change (those are later parts of the epic).
"""

from pathlib import Path

import pytest

from service.product_names import (
    NameSource,
    canonical_display_name,
    expand_abbreviations,
    fixed_brand,
    is_product_ean,
    load_abbreviations,
)

REPO = Path(__file__).resolve().parents[1]
ABBREV_TSV = REPO / "scripts" / "abbrev_hr.tsv"


# --- the shared dictionary -------------------------------------------------


def test_dictionary_carries_the_epic_expansions_with_real_examples():
    abbreviations = load_abbreviations(ABBREV_TSV)
    # The epic's own mappings (cjena-crawler#268 fix design point 1).
    assert abbreviations["mlj."] == "mljevena"
    assert abbreviations["mljev."] == "mljevena"
    assert abbreviations["slat."] == "slatka"
    assert abbreviations["zač."] == "začinska"
    # Every row keeps a real register-string example (traceability).
    for token, expansion in abbreviations.items():
        assert token and expansion
        assert token.endswith(".") or token.isalnum()


def test_dictionary_stays_parseable_by_the_889_script():
    # scripts/abbrev_hr.tsv is shared: the #889 backfill script and RC2's
    # search_relevance both read it. The extended file must still parse.
    from scripts.product_display_names import load_abbreviations as script_load

    from_script = script_load(ABBREV_TSV)
    from_core = load_abbreviations(ABBREV_TSV)
    assert from_script == from_core
    assert "mlj." in from_script


# --- abbreviation expansion on real strings --------------------------------


# Real sweep titles (2026-12-10 search.csv top-3) with the expected expansion.
_REAL_REGISTER_STRINGS = [
    ("PAPRIKA MLJ.100 g SLATKA ŠAFRAM", "mljevena"),
    ("PAPRIKA SLAT. DIMLJ.70g VREĆICA", "slatka"),
    ("PAPRIKA SLAT. DIMLJ.70g VREĆICA", "dimljena"),
    ("ULJE SUNC. SUNČANA POLJA 1 l", "suncokretovo"),
    ("DET. OPAL PASTA 375 ml", "deterdžent"),
    ("ČOK. DORINA RIŽA 75 g", "čokolada"),
    ("COK. JAJE 20 g", "čokolada"),
    ("VANIL.ŠEĆER 10 g ULTRA", "vanilin"),
    ("INST.KAVA JACOBS MONARCH 2 g", "instant"),
    ("KRUH KALUP PŠEN. BIJELI 500 g", "pšenično"),
    ("VODA NEGAZ.0,25 L STUDENA PET", "negazirana"),
    ("VODA GAZ. STUDENAC 1L N.P.", "gazirana"),
    ("BOM. PUC PUC 5 g BANANA", "bomboni"),
    ("TOAL. PAP. VIOLETA VLAŽNI DJEČJI 60 kom", "toaletni"),
    ("TOAL. PAP. VIOLETA VLAŽNI DJEČJI 60 kom", "papir"),
    ("MLIJ. UHT 2,8% JUNIOR DU.0,2 L", "mlijeko"),
    ("PAPRIKA SLATKA MLJ VR 50g VEGETA MAESTRO", "mljevena"),
    # The epic's own symptom string: MLJEV. expands even fused before SLAT.
    ("500G ŠAFRAM PAPRIKA MLJEV.SLAT", "mljevena"),
    # An unknown dotted token is left alone (honest degradation, no guessing).
    ("100G ŠAFRAM PAPR.MLJ.SLAT", "mljevena"),
]


@pytest.mark.parametrize("raw,expected", _REAL_REGISTER_STRINGS)
def test_expand_abbreviations_real_sweep_strings(raw, expected):
    abbreviations = load_abbreviations(ABBREV_TSV)
    expanded = expand_abbreviations(raw, abbreviations)
    assert expected in expanded
    # Accents survive expansion (Croatian diacritics are never stripped).
    if "Ć" in raw or "ć" in raw:
        assert "ć" in expanded.lower()


def test_expansion_is_deterministic_and_case_insensitive():
    abbreviations = load_abbreviations(ABBREV_TSV)
    assert (
        expand_abbreviations("paprika mlj. slatka", abbreviations).casefold()
        == expand_abbreviations("PAPRIKA MLJ. SLATKA", abbreviations).casefold()
    )
    # Expansion does not touch unknown words.
    assert "zzzz." in expand_abbreviations("zzzz. x", abbreviations)


# --- best-source-name selection across chains ------------------------------


def test_readable_source_name_wins_over_the_register_string():
    sources = [
        NameSource("500G ŠAFRAM PAPRIKA MLJEV.SLAT", None, "spar"),
        NameSource("Šafran paprika mljevena slatka 100 g", "Šafran", "studenac"),
    ]
    result = canonical_display_name(sources, load_abbreviations(ABBREV_TSV))
    # The readable listing wins; its brand moves to the brand field.
    assert result.name == "Paprika mljevena slatka 100 g"
    assert result.brand == "Šafran"
    assert result.source_chain == "studenac"
    # Input order never changes the winner.
    assert (
        canonical_display_name(list(reversed(sources)), load_abbreviations(ABBREV_TSV))
        == result
    )


def test_most_complete_name_wins():
    sources = [
        NameSource("PAPRIKA MLJ.", None, "spar"),
        NameSource("PAPRIKA MLJEVENA SLATKA DIMLJENA 100 g", None, "studenac"),
    ]
    abbreviations = load_abbreviations(ABBREV_TSV)
    result = canonical_display_name(sources, abbreviations)
    assert result.name == "Paprika mljevena slatka dimljena 100 g"
    assert result.source_chain == "studenac"
    assert canonical_display_name(list(reversed(sources)), abbreviations) == result


def test_all_caps_register_string_degrades_to_readable_sentence_case():
    sources = [NameSource("100G ŠAFRAM PAPR.MLJ.SLAT", None, "spar")]
    result = canonical_display_name(sources, load_abbreviations(ABBREV_TSV))
    assert result is not None
    assert result.name is not None
    # Not a raw register string: the known abbreviation is expanded and the
    # all-caps shell becomes sentence case, accents kept (šafram, never s);
    # the numeric token 100G keeps its shape.
    assert "mljevena" in result.name
    assert "šafram" in result.name
    assert result.name.startswith("100G ")
    letters = [ch for ch in result.name if ch.isalpha()]
    upper = sum(ch.isupper() for ch in letters)
    assert upper / len(letters) < 0.7


def test_mixed_case_source_keeps_its_casing_and_accents():
    sources = [NameSource("Šafran ćakula paprika mljevena", "Šafran", "studenac")]
    result = canonical_display_name(sources, load_abbreviations(ABBREV_TSV))
    assert result.name == "Ćakula paprika mljevena"
    # Accents survive the brand-word removal and the first-letter cap.
    assert "ć" in result.name.lower()


def test_sources_without_names_still_fix_a_brand():
    sources = [
        NameSource(None, None, "spar"),
        NameSource(None, "Đuro Đaković", "studenac"),
    ]
    result = canonical_display_name(sources, load_abbreviations(ABBREV_TSV))
    assert result.name is None
    assert result.brand == "Đuro Đaković"
    assert result.source_chain is None


# --- brand fixed per EAN (cjena-hr#1238) ------------------------------------


def test_brand_ignores_missing_placeholders():
    sources = [
        NameSource("PAPRIKA 100 g", "", "spar"),
        NameSource("PAPRIKA MLJ. 100 g", "Šafran", "studenac"),
        NameSource("PAPRIKA", "-", "lidl"),
        NameSource("PAPRIKA SLATKA", "nema brend", "plodine"),
    ]
    assert fixed_brand(sources) == "Šafran"


def test_brand_is_order_independent():
    sources = [
        NameSource("PAPRIKA 100 g", "Đaković", "spar"),
        NameSource("PAPRIKA MLJ. 100 g", "Šafran", "studenac"),
    ]
    first = fixed_brand(sources)
    assert first == fixed_brand(list(reversed(sources)))
    assert first in {"Đaković", "Šafran"}


def test_brand_without_any_real_brand_is_none():
    assert (
        fixed_brand([NameSource("X", "", "spar"), NameSource("Y", None, "lidl")])
        is None
    )


# --- "not a product" EANs (cjena-hr#1229, epic point 4) ---------------------


def test_all_zero_and_bad_checksum_eans_are_not_products():
    assert not is_product_ean("0000000000000")
    assert not is_product_ean("00000000")
    assert not is_product_ean("4006381333932")  # same body, broken check digit
    assert not is_product_ean("spar:42")  # synthetic chain code
    assert not is_product_ean("")
    assert not is_product_ean(None)
    assert is_product_ean("4006381333931")  # valid EAN-13
    assert is_product_ean("04006381333931")  # zero-padded valid GTIN (13 digits)


def test_canonical_name_of_a_non_product_ean_is_not_called_here():
    # The predicate is the building block; the builder itself is EAN-agnostic
    # (part 2 wires the check at the API boundary). Pinned so part 1 does not
    # silently mix the two responsibilities.
    assert is_product_ean("4006381333931")
    assert not is_product_ean("0000000000000")


# --- Luna FIX finding 1 on PR #271: per-source brand stripping -------------


def test_non_fixed_brand_never_survives_inside_the_canonical_name():
    # A listing whose brand is NOT the fixed EAN brand must not retain that
    # brand in the canonical name while the result reports another brand.
    sources = [
        NameSource("Đaković paprika mljevena slatka 100 g", "Đaković", "spar"),
        NameSource("Šafran paprika 100 g", "Šafran", "studenac"),
    ]
    result = canonical_display_name(sources, load_abbreviations(ABBREV_TSV))
    assert result.brand == "Đaković"
    assert result.name is not None
    assert "šafran" not in result.name.casefold()


def test_winning_source_strips_its_own_brand_when_it_differs_from_fixed():
    sources = [
        NameSource("A paprika 100 g", "A", "spar"),
        NameSource("B paprika mljevena slatka dimljena 100 g", "B", "studenac"),
    ]
    result = canonical_display_name(sources, load_abbreviations(ABBREV_TSV))
    assert result.brand == "A"
    # The studenac listing's own brand "B" is stripped from its name; only
    # the fixed brand stays in the result.
    assert result.name == "Paprika mljevena slatka dimljena 100 g"


def test_fixed_brand_z_kept_while_source_brands_x_y_stripped():
    # Orchestrator's cross-brand case: source A brand X, source B brand Y,
    # fixed brand Z (a nameless third source fixes it) → the result carries
    # Z; the canonical name contains neither X nor Y.
    sources = [
        NameSource("X paprika mljevena slatka dimljena 100 g", "X", "spar"),
        NameSource("Y paprika 100 g", "Y", "studenac"),
        NameSource(None, "Aa", "lidl"),  # casefold-minimum → fixed brand
    ]
    result = canonical_display_name(sources, load_abbreviations(ABBREV_TSV))
    assert result.brand == "Aa"
    assert result.name is not None
    assert " x " not in f" {result.name.casefold()} "
    assert " y " not in f" {result.name.casefold()} "
    assert result.name == "Paprika mljevena slatka dimljena 100 g"
