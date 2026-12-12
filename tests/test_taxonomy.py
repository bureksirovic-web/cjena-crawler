"""Validator tests for data/taxonomy.yaml — crawler issue #403 (CAT-1).

Pins the v1 taxonomy shape and the categories contract
(``docs/contracts/categories.md``):

* the YAML parses;
* leaf ids and parent ids are unique;
* every leaf's parent exists among the declared parents;
* every unit is in {kg, l, kom, pranje, list, m};
* no YAML anchors/aliases in the raw text — the ``'&go'`` leaf phrase is
  quoted, so an unquoted ``&`` (or ``*``) outside quotes/comments is a
  failure;
* the v1 shape is pinned: 135 leaves, 22 parents;
* every leaf has a non-empty ``inc`` EXCEPT the catch-all ``ostalo``;
* the 7 A7 leaves exist (``ostalo.duhan``, ``ostalo.tisak``,
  ``ostalo.bonovi``, ``ostalo.igracke``, ``ostalo``, ``osn.sladila``,
  ``osn.vitamini``).

Plus loader smoke tests: ``service.taxonomy.load_taxonomy`` loads the
committed file and the minimal lookups work. No database, no network.

Prove: ``uv run pytest tests/test_taxonomy.py -q``
"""

from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

import service.taxonomy as tx
from service.taxonomy import (
    ALLOWED_UNITS,
    TaxonomyError,
    assert_no_yaml_anchors,
    get_leaf,
    leaves_for_parent,
    load_taxonomy,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TAXONOMY_PATH = REPO_ROOT / "data" / "taxonomy.yaml"

EXPECTED_LEAF_COUNT = 135
EXPECTED_PARENT_COUNT = 22
A7_LEAF_IDS = [
    "ostalo.duhan",
    "ostalo.tisak",
    "ostalo.bonovi",
    "ostalo.igracke",
    "ostalo",
    "osn.sladila",
    "osn.vitamini",
]


@pytest.fixture(scope="module")
def raw_text() -> str:
    return TAXONOMY_PATH.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def doc(raw_text: str) -> dict:
    return yaml.safe_load(raw_text)


def test_taxonomy_file_exists() -> None:
    assert TAXONOMY_PATH.is_file(), f"{TAXONOMY_PATH} is missing"


def test_yaml_parses(doc: dict) -> None:
    assert isinstance(doc, dict)
    assert doc.get("version") == 1


def test_leaf_ids_unique(doc: dict) -> None:
    ids = [leaf["id"] for leaf in doc["leaves"]]
    assert len(ids) == len(set(ids)), "duplicate leaf ids"


def test_parent_ids_unique(doc: dict) -> None:
    ids = [parent["id"] for parent in doc["parents"]]
    assert len(ids) == len(set(ids)), "duplicate parent ids"


def test_every_leaf_parent_exists(doc: dict) -> None:
    parent_ids = {parent["id"] for parent in doc["parents"]}
    orphan = [leaf["id"] for leaf in doc["leaves"] if leaf["parent"] not in parent_ids]
    assert not orphan, f"leaves with unknown parent: {orphan}"


def test_units_in_allowed_set(doc: dict) -> None:
    bad = [
        (leaf["id"], leaf["unit"])
        for leaf in doc["leaves"]
        if leaf["unit"] not in ALLOWED_UNITS
    ]
    assert not bad, f"leaves with unknown unit: {bad}"


def test_no_yaml_anchors_or_aliases_in_raw_text(raw_text: str) -> None:
    """Independent raw-text scan: no unquoted ``&``/``*`` outside quotes and
    comments (the loader's own scanner is cross-checked at the end)."""
    i = 0
    n = len(raw_text)
    quote: str | None = None
    offenders: list[tuple[int, str]] = []
    while i < n:
        ch = raw_text[i]
        if quote is not None:
            if quote == '"' and ch == "\\":
                i += 2
                continue
            if ch == quote:
                if quote == "'" and i + 1 < n and raw_text[i + 1] == "'":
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
            while i < n and raw_text[i] != "\n":
                i += 1
            continue
        if ch in "&*":
            offenders.append((raw_text.count("\n", 0, i) + 1, ch))
        i += 1
    assert not offenders, f"unquoted YAML anchor/alias characters: {offenders}"
    # The quoted '&go' phrase must survive as a quoted scalar, and the
    # loader's scanner must agree on this file.
    assert "'&go'" in raw_text
    assert_no_yaml_anchors(raw_text)  # must not raise


def test_v1_shape_pinned(doc: dict) -> None:
    assert len(doc["leaves"]) == EXPECTED_LEAF_COUNT
    assert len(doc["parents"]) == EXPECTED_PARENT_COUNT


def test_inc_non_empty_except_catch_all(doc: dict) -> None:
    empty = [
        leaf["id"]
        for leaf in doc["leaves"]
        if not leaf.get("inc") and leaf["id"] != "ostalo"
    ]
    assert not empty, f"leaves with empty inc (only 'ostalo' may be): {empty}"
    catch_all = next(leaf for leaf in doc["leaves"] if leaf["id"] == "ostalo")
    assert catch_all["inc"] == [], "catch-all 'ostalo' must have empty inc by design"


def test_a7_leaves_exist(doc: dict) -> None:
    ids = {leaf["id"] for leaf in doc["leaves"]}
    missing = [leaf_id for leaf_id in A7_LEAF_IDS if leaf_id not in ids]
    assert not missing, f"A7 leaves missing: {missing}"


def test_loader_loads_committed_file() -> None:
    taxonomy = load_taxonomy(TAXONOMY_PATH)
    assert taxonomy.version == 1
    assert len(taxonomy.leaves) == EXPECTED_LEAF_COUNT
    assert len(taxonomy.parents) == EXPECTED_PARENT_COUNT


def test_loader_lookups() -> None:
    leaf = get_leaf("kava.mljevena")
    assert leaf is not None and leaf.id == "kava.mljevena"
    assert get_leaf("does.not.exist") is None
    ostalo_children = leaves_for_parent("ostalo")
    assert {leaf.id for leaf in ostalo_children} == {
        "ostalo.duhan",
        "ostalo.tisak",
        "ostalo.bonovi",
        "ostalo.igracke",
        "ostalo",
    }


def test_loader_rejects_bad_documents(tmp_path: Path) -> None:
    def write_and_load(mutate) -> None:
        doc_copy = yaml.safe_load(TAXONOMY_PATH.read_text(encoding="utf-8"))
        mutate(doc_copy)
        # Round-trip so shallow-copied rows do not share list objects —
        # safe_dump would then emit its own anchors and mask the intended
        # failure reason with an anchor error.
        doc_copy = yaml.safe_load(yaml.safe_dump(doc_copy, allow_unicode=True))
        path = tmp_path / "taxonomy.yaml"
        path.write_text(yaml.safe_dump(doc_copy, allow_unicode=True), encoding="utf-8")
        with pytest.raises(TaxonomyError):
            load_taxonomy(path)

    # duplicate leaf id
    def dup_leaf(doc: dict) -> None:
        doc["leaves"].append(dict(doc["leaves"][0]))

    # dangling parent
    def dangling_parent(doc: dict) -> None:
        doc["leaves"][0]["parent"] = "nepostoji"

    # bad unit
    def bad_unit(doc: dict) -> None:
        doc["leaves"][0]["unit"] = "gram"

    # empty inc outside the catch-all
    def empty_inc(doc: dict) -> None:
        doc["leaves"][0]["inc"] = []

    write_and_load(dup_leaf)
    write_and_load(dangling_parent)
    write_and_load(bad_unit)
    write_and_load(empty_inc)


# ---------------------------------------------------------------------------
# Luna review round on PR #414 (head f5312de) — findings 1-3, red-pin
# discipline: each failing test was written FIRST against the pre-fix head.
# ---------------------------------------------------------------------------

# Measured zero-alcohol beer names (top10k.csv rows 11266, 24022, 25733,
# 37823, 47745, 56264): the markers are "0,0%", "0.0%" and a trailing
# "BEZALKOHOLNO" — never adjacent to "pivo", so adjacency-only phrases
# cannot veto them. All six names carry the beer signal "PIVO".
ZERO_ALC_BEER_NAMES = [
    "N-PIVO OŽUJSKO 0.50L BEZALKOHOLNO -20/1- COOL ( POVRATNA AMBALAŽA )",
    "PIVO HEINEKEN 0,0% 0,33L SLEEK PLOČEVINKA",
    "PIVO KARLOVAČKO 0,0% 0,50 L POV. AMB. HEIN",
    "PIVO STAROPRAMEN 0.0% LIMENKA 0.50 (24)",
    "N-*PIVO CORONA CERO 0.33L -24/1- 0.0%ALC BOCA",
    "N-*PIVO KARLOVAČKO 0.50L 0.0% -24/1- LIMENKA",
]


# --- Finding 1: the catch-all leaf must be self-parented and non_food ------


def test_catch_all_with_wrong_parent_is_rejected(doc: dict) -> None:
    mutated = copy.deepcopy(doc)
    for leaf in mutated["leaves"]:
        if leaf["id"] == "ostalo":
            # "osnovne" is a real declared parent, so the ONLY rule that can
            # reject this mutation is the catch-all self-parent rule.
            leaf["parent"] = "osnovne"
    with pytest.raises(TaxonomyError):
        tx.validate_taxonomy(mutated)


def test_catch_all_without_non_food_flag_is_rejected(doc: dict) -> None:
    mutated = copy.deepcopy(doc)
    for leaf in mutated["leaves"]:
        if leaf["id"] == "ostalo":
            leaf["flags"] = []
    with pytest.raises(TaxonomyError):
        tx.validate_taxonomy(mutated)


def test_committed_catch_all_satisfies_self_parent_and_non_food() -> None:
    leaf = get_leaf("ostalo")
    assert leaf is not None
    assert leaf.parent == "ostalo"
    assert "non_food" in leaf.flags


# --- Finding 2: "SOK ZA KOSU" must not match pice.sok ----------------------


def test_sok_za_kosu_does_not_match_pice_sok() -> None:
    leaf = get_leaf("pice.sok")
    assert leaf is not None
    assert tx.matches_leaf(leaf, "SOK ZA KOSU") is False
    assert tx.classify_name("SOK ZA KOSU") != "pice.sok"


def test_sok_od_naranca_still_matches_pice_sok() -> None:
    # Positive control: the generic "sok" inc must still claim real juice.
    assert tx.classify_name("SOK OD NARANČE") == "pice.sok"
    assert tx.classify_name("SOK") == "pice.sok"


# --- Finding 3: zero-alcohol beer must not match alk.pivo ------------------


@pytest.mark.parametrize("name", ZERO_ALC_BEER_NAMES)
def test_zero_alcohol_beer_is_not_plain_pivo(name: str) -> None:
    leaf = get_leaf("alk.pivo")
    assert leaf is not None
    assert tx.matches_leaf(leaf, name) is False, f"{name!r} must not match alk.pivo"
    # Updated for the compound beer-signal + zero-marker rule (Luna FIX on
    # head a11cb96): these names carry the beer signal "PIVO" plus a
    # zero-alcohol marker ("0,0%"/"0.0%"/"BEZALKOHOLNO"); alk.pivo_bez now
    # claims them via the compound rule (leaf field `inc_and`), never via a
    # bare "pivo" inc. Either way they must never land in alk.pivo.
    assert tx.classify_name(name) != "alk.pivo", (
        f"{name!r} must not classify as alk.pivo"
    )


def test_bezalkoholno_pivo_precedence_pinned() -> None:
    # Both alk.pivo ("pivo") and alk.pivo_bez ("bezalkoholno pivo") match;
    # the longer phrase must win (taxonomy header: "longer match wins").
    assert tx.classify_name("BEZALKOHOLNO PIVO") == "alk.pivo_bez"


def test_plain_beer_still_matches_alk_pivo() -> None:
    # Positive control: the veto must not swallow regular beer.
    assert tx.classify_name("PIVO OŽUJSKO 0,5 L") == "alk.pivo"
    assert tx.classify_name("KARLOVAČKO PIVO 0,33L") == "alk.pivo"


# ---------------------------------------------------------------------------
# Luna FIX verdict on PR #414 (head 3d93b82): the bare "0,0%"/"0.0%" incs on
# alk.pivo_bez claimed ANY zero-percent product as beer, even with no beer
# signal in the name. Measured false positives: top10k Somersby cider rows
# 33522/34642 ("0.0%ALC", no "pivo"). Red-pin discipline: these tests were
# written FIRST and confirmed RED against 3d93b82.
# ---------------------------------------------------------------------------

NON_BEER_ZERO_PCT_NAMES = [
    # Measured non-beer rows: Somersby is cider, not beer; the name carries
    # "0.0%ALC" and no beer signal.
    "N-*SOMERSBY 0.33L BAZGA -12/1- 0.0%ALC LIMENKA",  # top10k row 34642
    "N-*SOMERSBY 0.33L JAGODA/LIMETA -12/1- 0.0%ALC LIMENKA",  # row 33522
    # Measured non-beer rows: "BEZALKOHOLNO PIĆE" juice drinks (COOL line);
    # protected by the exc veto "pice" — pinned so the fix cannot regress them.
    "COOL BEZALKOHOLNO PIĆE JABUKA 0,5L",  # top10k row 12437
    # Synthetic: a bare zero-percent annotation with no beer signal.
    "SOK 0,0%",
    "ENERGETSKI NAPITAK 0,0%",
]


@pytest.mark.parametrize("name", NON_BEER_ZERO_PCT_NAMES)
def test_non_beer_zero_percent_is_not_pivo_bez(name: str) -> None:
    leaf = get_leaf("alk.pivo_bez")
    assert leaf is not None
    assert tx.matches_leaf(leaf, name) is False, f"{name!r} must not match alk.pivo_bez"
    assert tx.classify_name(name) != "alk.pivo_bez", (
        f"{name!r} must not classify as alk.pivo_bez"
    )


def test_sok_zero_pct_still_matches_pice_sok() -> None:
    # Positive control: after the bare markers leave alk.pivo_bez's inc,
    # "SOK 0,0%" lands in its true leaf (juice), not in the catch-all.
    assert tx.classify_name("SOK 0,0%") == "pice.sok"


# ---------------------------------------------------------------------------
# Luna review round 8 on PR #414 (head fb87fdd) — findings 1-2, red-pin
# discipline: each failing test was written FIRST against the pre-fix head.
# ---------------------------------------------------------------------------

# --- Finding 1: trailing word boundary + explicit Croatian morphology ------


def test_vodafone_does_not_match_pice_voda() -> None:
    # "voda" must not prefix-match an unrelated word ("vodafone").
    leaf = get_leaf("pice.voda")
    assert leaf is not None
    assert tx.matches_leaf(leaf, "VODAFONE") is False
    assert tx.classify_name("VODAFONE") != "pice.voda"


def test_med_inc_does_not_prefix_match_medvjed() -> None:
    # "med" must not prefix-match "medvjed" (7 occurrences in top10k).
    # Synthetic leaf: dor.dzem's own exc happens to veto medvjed, so the
    # boundary property itself is pinned here, independent of yaml content.
    leaf = tx.Leaf(
        id="t.med",
        name="Med",
        parent="dorucak",
        unit="kg",
        inc=("med",),
        exc=(),
        flags=frozenset(),
    )
    assert tx.matches_leaf(leaf, "MEDVJED") is False
    assert tx.matches_leaf(leaf, "MED") is True  # the word itself still matches
    assert tx.matches_leaf(leaf, "MEDOVI") is True  # curated inflection tolerated
    assert tx.matches_leaf(leaf, "MEDOVIMA") is True


def test_dor_dzem_still_rejects_medvjed_and_matches_med() -> None:
    # Realistic regression pins around dor.dzem.
    leaf = get_leaf("dor.dzem")
    assert leaf is not None
    assert tx.matches_leaf(leaf, "MEDVJED") is False
    assert tx.matches_leaf(leaf, "MED") is True
    assert tx.classify_name("MED") == "dor.dzem"


def test_sokovi_still_matches_pice_sok() -> None:
    # Croatian morphological tolerance regression: "sok" in "sokovi"
    # must KEEP matching (round-7 sok fix must not break).
    leaf = get_leaf("pice.sok")
    assert leaf is not None
    assert tx.matches_leaf(leaf, "SOKOVI") is True
    assert tx.classify_name("SOKOVI") == "pice.sok"


def test_inflection_suffixes_tolerated_and_non_suffixes_vetoed() -> None:
    leaf = get_leaf("pice.sok")
    assert leaf is not None
    # Curated inflection endings after the stem are tolerated.
    assert tx.matches_leaf(leaf, "SOKA") is True
    assert tx.matches_leaf(leaf, "SOKU") is True
    assert tx.matches_leaf(leaf, "SOKOM") is True
    # Multi-letter remainders that are not inflection endings are NOT.
    assert tx.matches_leaf(leaf, "SOKICO") is False


# --- Finding 2: hard food/non-food gate in classify_name -------------------


def test_food_input_classifies_to_food_leaf() -> None:
    assert tx.classify_name("SOK OD NARANČE", ("HRANA",)) == "pice.sok"
    assert tx.classify_name("SOK", ("HRANA",)) == "pice.sok"


def test_non_food_retailer_category_rejects_food_leaf() -> None:
    # "SOK" under a KOZMETIKA retailer category must not get pice.sok; the
    # residue is the catch-all ostalo (owner ruling 1), not None.
    assert tx.classify_name("SOK", ("KOZMETIKA",)) == "ostalo"


def test_food_retailer_category_rejects_non_food_leaf() -> None:
    # "ŠAMPON" under a HRANA retailer category must not get hig.sampon; the
    # residue is the catch-all ostalo (owner ruling 1), not None.
    assert tx.classify_name("ŠAMPON", ("HRANA",)) == "ostalo"


def test_sok_za_kosu_with_non_food_retailer_category() -> None:
    # Luna's example: non-food input is not assigned to a food leaf; the
    # residue is the catch-all ostalo (owner ruling 1), not None.
    assert tx.classify_name("SOK ZA KOSU", ("KOZMETIKA",)) == "ostalo"


def test_non_food_input_with_non_food_retailer_category() -> None:
    assert tx.classify_name("ŠAMPON", ("KOZMETIKA",)) == "hig.sampon"


def test_mixed_retailer_categories_leave_gate_open() -> None:
    # A list on both sides of the gate (prototype semantics) rejects nothing.
    assert tx.classify_name("SOK", ("HRANA", "KOZMETIKA")) == "pice.sok"


def test_no_retailer_categories_keeps_ungated_behavior() -> None:
    # Backward compatibility: without retailer categories the gate is open.
    assert tx.classify_name("SOK") == "pice.sok"
    assert tx.classify_name("ŠAMPON") == "hig.sampon"


# ---------------------------------------------------------------------------
# Luna review round 9 on PR #414 (head 902477e) — findings 1-2, red-pin
# discipline: each failing test was written FIRST against the pre-fix head.
# ---------------------------------------------------------------------------

# --- Finding 1: singular retailer category + the ACTUAL top10k values ------


def test_singular_svezi_odjel_is_a_food_category() -> None:
    # Luna round-9 finding 1: "SVJEŽI ODJEL" (singular) is a real retailer
    # coarse category on the food side. The gate must close to food so a
    # non-food leaf is rejected. RED against 902477e: the singular folded to
    # "svjezi odjel", which was absent from the food set, so the gate stayed
    # open and hig.sampon was wrongly allowed.
    assert tx.classify_name("ŠAMPON", ("SVJEŽI ODJEL",)) == "ostalo"
    # positive control: a food leaf is still reachable under this food category
    assert tx.classify_name("SOK", ("SVJEŽI ODJEL",)) == "pice.sok"


def test_actual_retailer_category_values_from_top10k() -> None:
    # Luna round-9 finding 1: cover the ACTUAL retailer category values from
    # categories-20261211/top10k.csv (compound ";"-delimited strings), not
    # guesses. Food-side compounds gate food; non-food compounds gate non-food.
    # RED against 902477e: the gate did not split on ";" so these stayed open.
    # Food side (verbatim top10k values):
    assert (
        tx.classify_name("ŠAMPON", ("HRANA;Hrana;PAKIRANA HRANA I PIĆE",)) == "ostalo"
    )
    assert tx.classify_name("ŠAMPON", ("HRANA;Hrana;SVJEŽI ODJELI",)) == "ostalo"
    assert tx.classify_name("SOK", ("HLAĐENO I SMRZNUTO;HRANA;Hrana",)) == "pice.sok"
    # Non-food side (verbatim top10k values):
    assert tx.classify_name("SOK", ("KOZMETIKA;Kozmetika;NEPREHRANA",)) == "ostalo"
    assert (
        tx.classify_name(
            "SOK", ("NEPREHRANA;SREDSTVA ZA ČIŠĆENJE;Sredstva za čišćenje",)
        )
        == "ostalo"
    )


# --- Finding 2: Croatian inflection / the taxonomy's declared lemmatisation -


def test_voda_plural_form_matches_pice_voda() -> None:
    # Luna round-9 finding 2: "VODE" (plural/lemma of "voda") must match
    # pice.voda. A suffix-append rule cannot reach it because "voda" is not a
    # prefix of "vode"; the taxonomy's declared lemmatised matching (stem) is
    # required. RED against 902477e: no match -> falls through to ostalo.
    leaf = get_leaf("pice.voda")
    assert leaf is not None
    assert tx.matches_leaf(leaf, "VODE") is True
    assert tx.classify_name("VODE") == "pice.voda"


def test_real_water_product_names_still_match_pice_voda() -> None:
    # Regression: real top10k.csv water product rows still match pice.voda.
    assert (
        tx.classify_name(
            "VODA GAZIRANA PRIRODNA MINERALNA SARAJEVSKI KISELJAK 1,5 L PET"
        )
        == "pice.voda"
    )
    assert (
        tx.classify_name("JAMNIČKA KISELICA GAZIRANA VODA PET 0.5L (12), JAMNICA")
        == "pice.voda"
    )


def test_voda_lemma_does_not_over_match_unrelated_words() -> None:
    # Guard: the lemma/stem tolerance must not prefix-match unrelated words.
    # "vodena"/"vodene" (water-based paints) and "vodafone" are not drinking
    # water and must not match pice.voda.
    leaf = get_leaf("pice.voda")
    assert leaf is not None
    assert tx.matches_leaf(leaf, "VODAFONE") is False
    assert tx.matches_leaf(leaf, "VODENA BOJA") is False
    assert tx.matches_leaf(leaf, "VODENE BOJE") is False


# ---------------------------------------------------------------------------
# Integration-owner ruling on Luna's BLOCK (crawler#403 comments 7633435329 +
# 7633545144) — round 10 on PR #414. Red-pin discipline: ruling 1's test is
# written FIRST and confirmed RED against 88545be (the post-merge-sync head),
# then fixed to GREEN. Rulings 2 and 3 are design pins (current gate behaviour
# is correct by design; no gate-classification change).
# ---------------------------------------------------------------------------


def test_no_match_returns_catch_all_ostalo_regardless_of_gate() -> None:
    # Ruling 1: when no other leaf matches, classify_name returns `ostalo`
    # REGARDLESS of the food/non-food gate (contract: ostalo is the designated
    # residue bucket, not a wrong leaf). RED against 88545be: returned None.
    assert tx.classify_name("NEPOSTOJECI PROIZVOD XYZ", ("HRANA",)) == "ostalo"
    assert tx.classify_name("NEPOSTOJECI PROIZVOD XYZ", ("KOZMETIKA",)) == "ostalo"
    assert tx.classify_name("NEPOSTOJECI PROIZVOD XYZ") == "ostalo"


def test_pet_food_ljub_rejected_under_food_accepted_under_non_food() -> None:
    # Ruling 2: ljub.* pet-food leaves stay non_food (taxonomy.yaml: "non_food
    # for human intents") — current gate behaviour is correct by design, no new
    # gate class. (a) pet food is REJECTED under food categories; (b) accepted
    # under non-food categories.
    assert tx.classify_name("HRANA ZA PSE", ("HRANA",)) == "ostalo"
    assert tx.classify_name("HRANA ZA PSE", ("KOZMETIKA",)) == "ljub.psi"
    assert tx.classify_name("PEDIGREE", ("HRANA",)) == "ostalo"
    assert tx.classify_name("PEDIGREE", ("NEPREHRANA",)) == "ljub.psi"


def test_vitamins_stay_food_side_under_food_categories() -> None:
    # Ruling 3: osn.vitamini stays food-side (parent `osnovne`, A7 design; no
    # non_food flag, no new gate class) — regression pin.
    assert tx.classify_name("VITAMINI", ("HRANA",)) == "osn.vitamini"
    assert tx.classify_name("DODACI PREHRANI", ("HRANA",)) == "osn.vitamini"


# ---------------------------------------------------------------------------
# Luna finding #1 on PR #414 (head 8c98c54b): the bare "pivo" inc on
# alk.pivo_bez made ordinary beer land in alk.pivo ONLY by file order
# (classify_name ties break to file order). Red-pin discipline: these tests
# were written FIRST and confirmed RED against 8c98c54b (the pre-fix head),
# then fixed to GREEN by removing the bare "pivo" token from alk.pivo_bez's
# inc. No product logic changed; no new Croatian labels added.
# ---------------------------------------------------------------------------

ZERO_ALC_SIGNAL_NAMES = [
    "BEZALKOHOLNO PIVO",
    "PIVO 0,0",
    "PIVO 0.0",
    "ALCOHOL FREE",
    "BEZALKOHOLNO",
]


def test_bare_pivo_not_an_inc_of_pivo_bez() -> None:
    # Finding 1: "pivo" must not be an inc of alk.pivo_bez. With the bare
    # token present, "Pivo" matches BOTH leaves and lands in alk.pivo only
    # because alk.pivo precedes alk.pivo_bez in file order.
    leaf = get_leaf("alk.pivo_bez")
    assert leaf is not None
    assert "pivo" not in leaf.inc, (
        "bare 'pivo' must not be an inc of alk.pivo_bez (Luna finding #1)"
    )
    assert tx.matches_leaf(leaf, "Pivo") is False


def test_bare_pivo_classifies_to_alk_pivo() -> None:
    # A bare "pivo" product classifies to alk.pivo, NOT alk.pivo_bez.
    assert tx.classify_name("Pivo") == "alk.pivo"
    assert tx.classify_name("Pivo") != "alk.pivo_bez"


@pytest.mark.parametrize("name", ZERO_ALC_SIGNAL_NAMES)
def test_zero_alcohol_signals_still_classify_to_pivo_bez(name: str) -> None:
    # Every explicit zero-alcohol signal must still classify to alk.pivo_bez
    # after the bare "pivo" token leaves the inc.
    assert tx.classify_name(name) == "alk.pivo_bez", (
        f"{name!r} must still classify as alk.pivo_bez"
    )


def test_zero_alc_measured_rows_all_classify_to_pivo_bez() -> None:
    # Exact outcomes after the compound rule (Luna FIX on head a11cb96,
    # finding 1): ALL SIX measured zero-alc beer rows classify to
    # alk.pivo_bez — the row carrying the explicit signal ("BEZALKOHOLNO")
    # via the inc, the five marker-only rows ("0,0%"/"0.0%" plus the beer
    # signal "PIVO") via the compound `inc_and` rule. The previous pin
    # (marker-only rows falling to `ostalo`) encoded the regression and is
    # STRENGTHENED here: every row is pinned to its true leaf, and none may
    # land in the residue bucket.
    leaf = get_leaf("alk.pivo_bez")
    assert leaf is not None
    for name in ZERO_ALC_BEER_NAMES:
        assert tx.classify_name(name) == "alk.pivo_bez", (
            f"{name!r} must classify as alk.pivo_bez, not the residue bucket"
        )
        assert tx.classify_name(name) != "ostalo"


# ---------------------------------------------------------------------------
# Luna FIX verdict on PR #414 (head a11cb96), finding 1 — red-pin discipline:
# the tests below were written FIRST and confirmed RED against a11cb96 (the
# bare-"pivo" removal regressed 5 of the 6 measured zero-alc beer rows into
# `ostalo`), then fixed to GREEN by the compound beer-signal + zero-marker
# rule (leaf field `inc_and`). Invariants pinned here (see also the existing
# pins above):
#   1. all 6 ZERO_ALC_BEER_NAMES -> alk.pivo_bez, never `ostalo`
#      (test_zero_alc_measured_rows_all_classify_to_pivo_bez);
#   2/3. "Pivo" -> alk.pivo and NOT alk.pivo_bez
#      (test_bare_pivo_classifies_to_alk_pivo, pre-existing);
#   4. explicit single signals still classify to alk.pivo_bez
#      (test_zero_alcohol_signals_still_classify_to_pivo_bez, pre-existing);
#   5. non-beer zero-percent products stay out of alk.pivo_bez (the 29bd78c
#      protection: bare markers and "bezalkoholno vino" must not claim beer);
#   6. the 5 rows that fell to `ostalo` on a11cb96 no longer do (invariant 1).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ZERO_ALC_BEER_NAMES)
def test_zero_alc_measured_row_matches_pivo_bez_leaf(name: str) -> None:
    # Invariants 1 + 6 at the matcher level as well as classify_name.
    leaf = get_leaf("alk.pivo_bez")
    assert leaf is not None
    assert tx.matches_leaf(leaf, name) is True, f"{name!r} must match alk.pivo_bez"


def test_bare_zero_marker_without_beer_signal_is_not_pivo_bez() -> None:
    # Invariant 5 (29bd78c protection kept): a bare numeric zero-percent
    # marker with no beer signal must NOT claim alk.pivo_bez — it stays the
    # residue bucket `ostalo`.
    leaf = get_leaf("alk.pivo_bez")
    assert leaf is not None
    for name in ("0,0%", "0.0%"):
        assert tx.matches_leaf(leaf, name) is False, (
            f"{name!r} must not match alk.pivo_bez without a beer signal"
        )
        assert tx.classify_name(name) != "alk.pivo_bez"
        assert tx.classify_name(name) == "ostalo"


def test_bezalkoholno_vino_zero_pct_is_not_pivo_bez() -> None:
    # Invariant 5 (29bd78c protection kept): "bezalkoholno vino 0,0%" stays
    # WINE — the exc veto "vino" keeps it out of alk.pivo_bez and it lands
    # in alk.vino. The compound rule must not break this.
    name = "BEZALKOHOLNO VINO 0,0%"
    leaf = get_leaf("alk.pivo_bez")
    assert leaf is not None
    assert tx.matches_leaf(leaf, name) is False
    assert tx.classify_name(name) != "alk.pivo_bez"
    assert tx.classify_name(name) == "alk.vino"


def test_pivo_bez_compound_rule_requires_both_signals() -> None:
    # Mechanism pin (contract docs/contracts/categories.md): alk.pivo_bez
    # carries a compound `inc_and` rule — one phrase from EVERY group must
    # match (beer signal AND zero-alcohol marker). The bare "pivo" token
    # stays OUT of `inc` (a11cb96 finding #1 preserved).
    leaf = get_leaf("alk.pivo_bez")
    assert leaf is not None
    assert "pivo" not in leaf.inc
    assert leaf.inc_and, "alk.pivo_bez must carry the compound inc_and rule"
    # Every group is a non-empty tuple of phrases.
    assert all(isinstance(group, tuple) and group for group in leaf.inc_and)
    # The beer-signal group contains "pivo"; the zero-marker group contains
    # the measured numeric markers.
    beer_groups = [g for g in leaf.inc_and if "pivo" in g]
    marker_groups = [g for g in leaf.inc_and if {"0,0%", "0.0%"} & set(g)]
    assert beer_groups, "a compound group must carry the beer signal 'pivo'"
    assert marker_groups, "a compound group must carry the markers '0,0%'/'0.0%'"


def test_inc_and_malformed_groups_rejected(tmp_path: Path) -> None:
    # Validation: `inc_and` must be a list of non-empty GROUPS of non-empty
    # strings (a flat list of phrases, or an empty group, is a contract
    # violation).
    def write_and_load(mutate) -> None:
        doc_copy = yaml.safe_load(TAXONOMY_PATH.read_text(encoding="utf-8"))
        mutate(doc_copy)
        doc_copy = yaml.safe_load(yaml.safe_dump(doc_copy, allow_unicode=True))
        path = tmp_path / "taxonomy.yaml"
        path.write_text(yaml.safe_dump(doc_copy, allow_unicode=True), encoding="utf-8")
        with pytest.raises(TaxonomyError):
            load_taxonomy(path)

    def mutate_pivo_bez(doc: dict, value) -> None:
        for row in doc["leaves"]:
            if row["id"] == "alk.pivo_bez":
                row["inc_and"] = value

    # flat list of phrases instead of groups
    write_and_load(lambda doc: mutate_pivo_bez(doc, ["pivo"]))
    # empty group
    write_and_load(lambda doc: mutate_pivo_bez(doc, [[]]))
    # group containing a non-string
    write_and_load(lambda doc: mutate_pivo_bez(doc, [["pivo", 0]]))


# ---------------------------------------------------------------------------
# Luna FIX verdict on PR #414 head 47fc789 (issue #403, CAT-1): cat litter
# ("posip za macke") was an `inc` phrase of ljub.macke (cat FOOD), so litter
# shipped with the wrong product type. Orchestrator probes on 47fc789:
#   classify_name('POSIP ZA MACKE') -> ljub.macke   (WRONG)
#   classify_name('HRANA ZA MACKE') -> ljub.macke   (correct, must not regress)
#   classify_name('POSIP ZA PSE')   -> zac.pecenje  (latent, same defect class)
#   classify_name('CAT LITTER')     -> ostalo       (residue bucket)
# Fix decision: reuse the EXISTING non-food pet-supplies leaf ljub.ostalo
# ("Ostalo za ljubimce", parent ljubimci, unit kom, flags [non_food]) — no
# new leaf, no new Croatian display string, leaf count stays 135. The litter
# phrases move to ljub.ostalo's inc; longest-match-wins then beats the bare
# "posip" on zac.pecenje, fixing cat AND dog litter consistently. Red-first:
# these pins were written FIRST and confirmed RED against 47fc789
# (evidence/cat1-taxonomy/pytest-red-luna-litter-47fc789.txt), then GREEN.
# ---------------------------------------------------------------------------


def test_cat_litter_is_not_cat_food() -> None:
    # Finding: "posip za macke" (cat litter) must not classify as ljub.macke
    # (cat food). New target: ljub.ostalo (other pet supplies, non_food).
    assert tx.classify_name("POSIP ZA MACKE") != "ljub.macke"
    assert tx.classify_name("POSIP ZA MACKE") == "ljub.ostalo"
    assert tx.classify_name("posip za macke") == "ljub.ostalo"


def test_cat_food_does_not_regress() -> None:
    # Do NOT regress genuine cat food: "hrana za macke" stays ljub.macke.
    assert tx.classify_name("HRANA ZA MACKE") == "ljub.macke"


def test_dog_litter_is_not_baking_supplies() -> None:
    # Latent same-class defect: "posip za pse" (dog litter) hit zac.pecenje
    # via the bare "posip" inc. Same fix: ljub.ostalo.
    assert tx.classify_name("POSIP ZA PSE") != "zac.pecenje"
    assert tx.classify_name("POSIP ZA PSE") == "ljub.ostalo"


def test_english_cat_litter_lands_in_pet_supplies() -> None:
    # English "CAT LITTER" was residue (ostalo); it is a pet supply, so it
    # lands in ljub.ostalo like its Croatian counterparts.
    assert tx.classify_name("CAT LITTER") == "ljub.ostalo"


def test_litter_phrases_live_in_ljub_ostalo_not_ljub_macke() -> None:
    # Data pin (mirrors the bare-"pivo" pin style): the litter phrases are
    # inc of ljub.ostalo and NOT of ljub.macke.
    macke = get_leaf("ljub.macke")
    ostalo = get_leaf("ljub.ostalo")
    assert macke is not None and ostalo is not None
    assert "posip za macke" not in macke.inc
    assert "posip za macke" in ostalo.inc
    assert "posip za pse" in ostalo.inc
    assert "cat litter" in ostalo.inc
    # The catch-all residue bucket stays untouched by this fix.
    assert tx.classify_name("NEPOSTOJECI PROIZVOD XYZ") == "ostalo"


# ---------------------------------------------------------------------------
# Owner-ruling defense pin (PR #414, head 62588031, issue #403): Luna's
# VERDICT flagged "ostalo is returned for food intents" as finding 1; the
# orchestrator verified it is a FALSE POSITIVE. Owner ruling (crawler#403):
# ostalo is GATE-EXEMPT in CLASSIFICATION — the "never shown for food
# intents" note governs the DISPLAY layer, not classification. Recorded in
# contract line 8 (docs/contracts/categories.md, "Catch-all" bullet) and in
# the classify_name docstring (service/taxonomy.py lines 518-519). The
# pre-existing pin test_no_match_returns_catch_all_ostalo_regardless_of_gate
# (round-10 ruling 1) covers HRANA / KOZMETIKA / no-category; the test below
# is the EXPLICIT regression pin of the ruling across every food-side coarse
# category (singular and ";"-compound forms included).
# ---------------------------------------------------------------------------


def test_ostalo_is_gate_exempt_in_classification_under_food_categories() -> None:
    # Owner ruling (crawler#403): when no leaf matches, classify_name returns
    # the catch-all `ostalo` GATE-EXEMPT — a food-side category rejects a
    # non-matching product to `ostalo`, never to None. Contract line 8:
    # ostalo is the designated residue bucket, not a wrong leaf.
    name = "NEPOSTOJECI PROIZVOD XYZ"  # matches no leaf's inc
    for cats in (
        ("HRANA",),
        ("SVJEŽI ODJEL",),  # singular form is food-side (contract hard gate)
        ("SVJEŽI ODJELI",),
        ("PIĆE",),
        ("HLAĐENO I SMRZNUTO",),
        ("HRANA;Hrana;PAKIRANA HRANA I PIĆE",),  # raw ";"-compound form
    ):
        assert tx.classify_name(name, cats) == "ostalo", (
            f"ostalo must be returned gate-exempt under {cats!r}"
        )
    # The residue is a real committed leaf id, never None.
    assert get_leaf("ostalo") is not None
    assert tx.classify_name(name, ("HRANA",)) is not None
