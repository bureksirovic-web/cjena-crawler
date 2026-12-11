"""RC7-T1b (cjena-crawler#295): ``canonical_name()`` listing grouping, red-pinned.

Part 1 (PR #271) pinned the per-name scorer (:func:`canonical_display_name`).
This ticket adds the listings-grouping entry point :func:`canonical_name`:

* it groups one product's listings, picks the best source name
  deterministically and reports ``name_source`` (the chain — or
  ``"enrichment"`` — the winning name came from);
* ``keep_case`` tokens (loaded via the #294 tables loader) are never
  lower-cased: ``UHT`` stays ``UHT``;
* abbreviation expansion and diacritic restoration come from the NEW
  consolidated tables under ``service/data/hr/`` (the #294 loader), not
  from ``scripts/abbrev_hr.tsv``;
* source ties break on listing majority, then alphabetically (the chain
  priority list lands with ``chain_tags.tsv``, a later epic part);
* conflicting brands across listings → NO brand (Astra E ruling), unless a
  listing majority resolves the conflict or enrichment fixes one;
* out of scope (later epic parts): pack_label/CanonicalPack, variant_key,
  size stripping, DB writes, API fields.

Red-pin discipline: every expectation below was written before
``canonical_name`` existed. Register strings are real (2026-12-10 nightly
sweep fixtures from the ticket); expansions must stay traceable to the
reviewed table rows.
"""

from pathlib import Path

import pytest

from service.product_names import NameSource, canonical_name

REPO = Path(__file__).resolve().parents[1]


# --- the ticket's own fixtures ----------------------------------------------


def test_ticket_fixture_milk_brand_by_listing_majority_and_uht_kept_upper():
    # Ticket fixture: 'MLIJEKO UHT 2.8% 1L S ČEP NATURA' (register shell,
    # two chains) + Kaufland 'Milkland trajno mlijeko 2,8%'. The brand is
    # fixed by LISTING MAJORITY (Natura 2 of 3), and the keep_case token
    # UHT survives the register shell's lower-casing pass verbatim.
    listings = [
        NameSource("MLIJEKO UHT 2.8% 1L S ČEP NATURA", "Natura", "plodine"),
        NameSource("MLIJEKO UHT 2.8% 1L S ČEP NATURA", "Natura", "spar"),
        NameSource("Milkland trajno mlijeko 2,8%", "Milkland", "kaufland"),
    ]
    result = canonical_name(listings)
    assert result.brand == "Natura"
    # Luna FIX (PR #356): the single-letter size codes (S, M, L) were dropped
    # from keep_case.tsv — a standalone 'S' is ambiguous with the Croatian
    # preposition 's', so it degrades with the register shell instead of
    # being capitalized. UHT (unambiguous acronym) stays verbatim.
    assert result.name == "Mlijeko UHT 2.8% 1L s čep"
    assert "UHT" in result.name
    assert "uht" not in result.name
    # name_source names the chain the winning name came from.
    assert result.name_source == "plodine"
    assert result.source_chain == "plodine"
    # Deterministic: input order never changes the result.
    assert canonical_name(list(reversed(listings))) == result


def test_keep_case_size_letter_survives_when_the_table_lists_it(tmp_path):
    # The keep_case MECHANISM itself stays pinned: a single-letter token IS
    # preserved verbatim when the (custom) table lists it. The real table
    # omits S/M/L as preposition-ambiguous (Luna FIX); this pins that the
    # loader honours them once a later part adds context-aware size rows.
    (tmp_path / "keep_case.tsv").write_text("UHT\nS\n", encoding="utf-8")
    result = canonical_name(
        [NameSource("MLIJEKO UHT 2.8% 1L S ČEP", "Natura", "plodine")],
        data_dir=tmp_path,
    )
    assert result.name == "Mlijeko UHT 2.8% 1L S čep"


def test_ticket_fixture_paprika_mljev_expands_via_the_new_tables():
    # Ticket fixture: '500G ŠAFRAM PAPRIKA MLJEV.SLAT' — the dotted token
    # MLJEV. expands through the reviewed table (new service/data/hr copy);
    # the register shell degrades to sentence case, accents kept, the
    # numeric token 500G keeps its shape.
    result = canonical_name(
        [NameSource("500G ŠAFRAM PAPRIKA MLJEV.SLAT", None, "spar")]
    )
    assert result.name == "500G šafram paprika mljevena slat"
    assert result.brand is None
    assert result.name_source == "spar"


# --- keep_case (loaded via the #294 loader) ----------------------------------


def test_keep_case_tokens_survive_the_register_lower_casing_pass():
    # PET is a keep_case token: the register shell's lower-casing pass must
    # not touch it; the dotted NEGAZ. still expands. Luna FIX (PR #356):
    # the bare size code L is no longer in keep_case (preposition-ambiguous
    # single letters were dropped), so it degrades with the shell.
    result = canonical_name([NameSource("VODA NEGAZ.0,25 L STUDENA PET", None, "spar")])
    assert result.name == "Voda negazirana 0,25 l studena PET"


# --- diacritic restoration (new tables, via the #294 loader) -----------------


def test_diacritics_table_restores_ascii_spellings():
    # 'caj' -> 'čaj' is a reviewed diacritics_hr.tsv row; the ASCII spelling
    # supplied by a chain is restored, accents never stripped.
    result = canonical_name([NameSource("CAJ 25 g", None, "spar")])
    assert result.name == "Čaj 25 g"


# --- brand: majority fixes, conflict without majority → None (Astra E) -------


def test_conflicting_brands_without_majority_give_no_brand():
    listings = [
        NameSource("Paprika 100 g", "Akont", "spar"),
        NameSource("Paprika mljevena 100 g", "Đaković", "studenac"),
    ]
    result = canonical_name(listings)
    # 1-1 tie: the conflict is unresolved → no brand (Astra E).
    assert result.brand is None
    assert result.name == "Paprika mljevena 100 g"


def test_majority_brand_resolves_the_conflict():
    listings = [
        NameSource("Paprika slatka 100 g", "Šafran", "spar"),
        NameSource("Paprika slatka 100 g", "Šafran", "spar"),
        NameSource("Paprika slatka 100 g", "Đaković", "studenac"),
    ]
    assert canonical_name(listings).brand == "Šafran"


def test_placeholder_and_missing_brands_never_count():
    listings = [
        NameSource("Paprika 100 g", "-", "spar"),
        NameSource("Paprika MLJ. 100 g", "Šafran", "studenac"),
        NameSource("Paprika", "nema brend", "lidl"),
        NameSource("Paprika slatka", "", "plodine"),
    ]
    assert canonical_name(listings).brand == "Šafran"


# --- enrichment: brand override and the "enrichment" name source -------------


def test_enrichment_brand_overrides_conflicting_listing_brands():
    listings = [
        NameSource("Mlijeko 2,8% 1L", "Natura", "plodine"),
        NameSource("Mlijeko 2,8% 1L", "Milkland", "kaufland"),
    ]
    # Without enrichment the 1-1 brand conflict resolves to NO brand.
    assert canonical_name(listings).brand is None
    result = canonical_name(listings, enrichment=("Dorina", None))
    assert result.brand == "Dorina"


def test_enrichment_name_wins_outright_with_name_source_enrichment():
    listings = [
        NameSource("MLIJEKO UHT 2,8% 1L", "Natura", "plodine"),
        NameSource("Milkland trajno mlijeko 2,8%", "Milkland", "kaufland"),
    ]
    result = canonical_name(listings, enrichment=("Dorina", "Dorina mlijeko 2,8% 1L"))
    assert result.brand == "Dorina"
    # The enrichment name wins outright; its own brand is stripped from it.
    assert result.name == "Mlijeko 2,8% 1L"
    assert result.name_source == "enrichment"


# --- source tie-break: listing majority beats alphabetical -------------------


def test_source_tie_breaks_on_listing_majority_not_alphabetical():
    # All three listings normalise to the SAME name; the chains tie on
    # everything else. Alphabetically 'bipa' < 'spar', so alphabetical alone
    # would hand the win to the MINORITY chain; listing majority decides.
    listings = [
        NameSource("Paprika slatka 100 g", "Šafran", "spar"),
        NameSource("Paprika slatka 100 g", "Šafran", "spar"),
        NameSource("Paprika slatka 100 g", "Šafran", "bipa"),
    ]
    result = canonical_name(listings)
    assert result.name_source == "spar"
    # Deterministic under reordering.
    assert canonical_name(list(reversed(listings))).name_source == "spar"


def test_source_tie_breaks_alphabetically_when_majors_are_equal():
    listings = [
        NameSource("Paprika slatka 100 g", None, "spar"),
        NameSource("Paprika slatka 100 g", None, "plodine"),
    ]
    assert canonical_name(listings).name_source == "plodine"


def test_listing_majority_beats_alphabetical_name_when_quality_is_equal():
    # Luna FIX on PR #365: the quality key must NOT contain the name string,
    # or alphabetical name order leaks into the quality comparison and wins
    # before the listing-majority layer is reached. Both candidates below
    # have EQUAL true quality (no dotted tokens, same distinct-word count,
    # same own-brand flag, same length) but DIFFERENT names; the MAJORITY
    # chain (spar, 2 of 3 listings) carries the alphabetically EARLIER name
    # ('crvena' < 'slatka'), so a name-in-quality comparison would hand the
    # win to the minority chain's alphabetically-later name. Majority first.
    listings = [
        NameSource("Paprika crvena 100 g", "Šafran", "spar"),
        NameSource("Paprika crvena 100 g", "Šafran", "spar"),
        NameSource("Paprika slatka 100 g", "Šafran", "plodine"),
    ]
    result = canonical_name(listings)
    assert result.name == "Paprika crvena 100 g"
    assert result.name_source == "spar"
    # Deterministic under reordering.
    assert canonical_name(list(reversed(listings))) == result


def test_unknown_dotted_token_does_not_outrank_a_cleaner_name():
    # Luna FIX on PR #365: 'MA.' is an UNKNOWN dotted token (an unexpanded
    # abbreviation). The dotted-token penalty is the FIRST element of the
    # quality key, so it must still see the trailing dot — otherwise the
    # noisier, LONGER name wins on word count and the cleaner name loses.
    # 'SOK JAFFA' (clean, no dotted token) must beat 'SOK JAFFA MA.' even
    # though the latter is longer and has more words.
    listings = [
        NameSource("SOK JAFFA MA.", None, "dukat"),
        NameSource("SOK JAFFA", None, "konzum"),
    ]
    result = canonical_name(listings)
    assert result.name == "Sok jaffa"
    # Deterministic under reordering.
    assert canonical_name(list(reversed(listings))) == result


def test_listing_majority_counts_only_listings_with_usable_names():
    # Luna FIX on PR #365 (finding 1): the majority layer counts listings
    # that actually supply a candidate name. Chain "spar" has 3 listings
    # but only ONE usable name; chain "plodine" has 2 listings, BOTH with
    # usable names of equal true quality (same distinct-word count, same
    # length, no dotted tokens, same own-brand flag). Counting nameless
    # listings hands the win to spar (3 > 2); counting usable names gives
    # plodine the majority (2 > 1).
    listings = [
        NameSource("Paprika crvena 100 g", "Šafran", "spar"),
        NameSource(None, "Šafran", "spar"),
        NameSource("   ", "Šafran", "spar"),
        NameSource("Paprika slatka 100 g", "Šafran", "plodine"),
        NameSource("Paprika slatka 100 g", "Šafran", "plodine"),
    ]
    result = canonical_name(listings)
    assert result.name == "Paprika slatka 100 g"
    assert result.name_source == "plodine"
    # Deterministic under reordering.
    assert canonical_name(list(reversed(listings))) == result


def test_chainless_listing_reports_the_normalized_empty_chain():
    # Luna FIX on PR #365 (finding 2): the tie-break key normalizes a
    # missing chain to "". The returned source_chain/name_source use the
    # SAME normalized value (consistent with the tie-break key), never the
    # raw None — a winning name from a chain-less listing reports "".
    result = canonical_name([NameSource("Paprika slatka 100 g", "Šafran", None)])
    assert result.name == "Paprika slatka 100 g"
    assert result.source_chain == ""
    assert result.name_source == ""


# --- the NEW tables drive this function (not scripts/abbrev_hr.tsv) ----------


def test_canonical_name_reads_the_new_table_directory(tmp_path):
    # A custom table directory proves canonical_name reads through the #294
    # loader (service/data/hr shape): 'zz.' expands to a string that exists
    # ONLY in this directory, and keep_case comes from this directory too.
    (tmp_path / "abbrev_hr.tsv").write_text(
        "abbrev\texpansion\texample\nzz.\tzzeljak\tPRIMJER\n", encoding="utf-8"
    )
    (tmp_path / "keep_case.tsv").write_text("UHT\n", encoding="utf-8")
    # diacritics_hr.tsv and chain_tags.tsv are intentionally absent here:
    # the loader degrades to empty tables (one WARNING each), never errors.
    result = canonical_name(
        [NameSource("SOK ZZ. UHT 1L", None, "spar")], data_dir=tmp_path
    )
    assert result.name == "Sok zzeljak UHT 1L"


def test_default_table_directory_is_the_repo_data_dir():
    # No data_dir: the function must read the repo's service/data/hr tables
    # (the mljev. row is there); the scripts copy stays for the #889 script.
    assert (REPO / "service" / "data" / "hr" / "abbrev_hr.tsv").is_file()
    result = canonical_name([NameSource("PAPRIKA MLJEV.SLAT", None, "spar")])
    assert result.name == "Paprika mljevena slat"


# --- boundaries --------------------------------------------------------------


def test_no_listings_gives_no_name_no_brand():
    result = canonical_name([])
    assert result.name is None
    assert result.brand is None
    assert result.name_source is None


def test_nameless_listings_still_fix_the_majority_brand():
    listings = [
        NameSource(None, "Šafran", "spar"),
        NameSource(None, "Šafran", "studenac"),
        NameSource(None, "Đaković", "plodine"),
    ]
    result = canonical_name(listings)
    assert result.name is None
    assert result.brand == "Šafran"
    assert result.name_source is None


@pytest.mark.parametrize(
    "raw",
    [
        "MLIJEKO UHT 2.8% 1L S ČEP NATURA",
        "500G ŠAFRAM PAPRIKA MLJEV.SLAT",
        "VODA NEGAZ.0,25 L STUDENA PET",
        "CAJ 25 g",
    ],
)
def test_every_fixture_title_is_deterministic_under_reversal(raw):
    listings = [NameSource(raw, "Natura", "spar"), NameSource(raw, "Natura", "plodine")]
    first = canonical_name(listings)
    assert canonical_name(list(reversed(listings))) == first
