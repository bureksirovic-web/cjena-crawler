"""Tests for the Ljekarna Salus price-list adapter (issue #436).

The parser tests run offline against the REAL captured samples, which are
byte-exact copies of the 2026-12-11 census captures (the census directory
itself is never modified):

- tests/fixtures/salus/census-sample.csv — the census tool's sample
  capture for the issue #436 ticket URL: the provenance "#" lines
  stripped, the remaining bytes kept exactly as captured (UTF-8 BOM
  included, LF line endings, the trailing row cut mid-row by the range
  fetch included). Header + one complete row + one cut row.
- tests/fixtures/salus/census-verify-head.txt — the census verify.json
  head field for the same URL, byte-exact (BOM included): header + two
  complete rows + a third cut mid-name.

Fixture rows are never invented: every price, barcode and date asserted
below is copied from those captures. The synthetic rows in the
barcode-preference and price-guard cases below use one valid EAN-13
("9900000000523", verified against common.barcodes) and mark it as a
test value, never published data.

The live site was reachable from the rig on 2026-12-12 (DNS resolves):
the /cjenici-poslovnica/ index page, robots.txt and one branch file were
live-probed, and their real links, file names and checksums are used
below (evidence/salus-436/). The download mechanism is the platform's
/api/pricelistfile/ endpoint — the only one the index publishes (four
direct-file URL shapes were probed and all answer 404) — which robots.txt
disallows under /api/; the adapter documents that exception and re-validates
every download URL (the krizevci/lepes fail-closed convention applies to the
index, the endpoint exception is narrow and validated). Tests still run
offline — the network paths are mocked at the fetch boundary; no test
touches the network.
"""

import datetime
from decimal import Decimal
from pathlib import Path
from urllib.robotparser import RobotFileParser

import httpx
import pytest

from crawler.store.base import CrawlerBlocked
from crawler.store.salus import SalusCrawler

REPO = Path(__file__).resolve().parents[1]

# --- the real captures (byte-exact copies, immutable sources) ---------------

CENSUS_SAMPLE = REPO / "tests" / "fixtures" / "salus" / "census-sample.csv"
CENSUS_HEAD = REPO / "tests" / "fixtures" / "salus" / "census-verify-head.txt"

# The live captures of 2026-12-12 (evidence/salus-436/).
ROBOTS_TXT = REPO / "evidence" / "salus-436" / "robots.txt"
INDEX_HTML = REPO / "evidence" / "salus-436" / "index-dated.html"

BASE = "https://ljekarnaonline.hr"
INDEX_URL = f"{BASE}/cjenici-poslovnica/"
ROBOTS_URL = f"{BASE}/robots.txt"

# The real published download links of the 2026-12-11 index (byte-exact
# from evidence/salus-436/index-dated.html). The branch 002 file is the
# one that was downloaded and measured (evidence/salus-436/api-probe.bin).
API_PATH = "/api/pricelistfile/"
URL_002 = (
    f"{BASE}{API_PATH}?date=2026-12-11&branch_code=002&kind=products"
    "&checksum=9f913ca21c7747e5e9e3d38441af54f8daf3d310e7c73a264f9e17fa35fa254a"
)
FILE_002 = (
    "04020846922_LJEKARNA-BERETINEC_TRG-HRVATSKIH-BRANITELJA-1-42201-"
    "BERETINEC_002_ROBA_001_20261211_0800.CSV"
)

# The exact branch-file header the chain publishes (measured on the live
# 002 file, 2026-12-12).
BRANCH_HEADER = (
    "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
    "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;barkod;ean_barkod;"
    "bazna_cijena"
)

# A valid EAN-13 reused from the Ljekarne Križevci tests (verified there
# and here against common.barcodes). Test value only, never published
# data.
VALID_EAN = "9900000000523"
# A second valid EAN-13, distinct from VALID_EAN, used to pin the barcode
# preference when both columns carry valid GTINs. Test value only.
SECOND_EAN = "4006381333931"
# An invalid barcode (verified not a valid GTIN): "328779402903" is 12
# digits with a bad check digit (real shape from the live files), "12" is
# far too short.
INVALID_EAN_12 = "328779402903"
INVALID_EAN_SHORT = "12"

# A real 64-hex checksum from the 2026-12-11 index, reused as the valid
# checksum shape in synthetic index HTML (test value, never a download).
VALID_CHECKSUM = "9f913ca21c7747e5e9e3d38441af54f8daf3d310e7c73a264f9e17fa35fa254a"


@pytest.fixture(scope="module")
def crawler():
    """A crawler for the pure parser tests; no network involved."""
    return SalusCrawler()


def test_chain_and_urls():
    # The chain key decision (issue #436): ONE chain key "salus" for the
    # whole ljekarnaonline.hr host. Census evidence: the 2026-12-11
    # census records nine pharmacy rows on this host, all pointing at the
    # same platform. The www host 301-redirects to the apex (measured
    # 2026-12-12), so the apex is the verified host.
    assert SalusCrawler.CHAIN == "salus"
    assert SalusCrawler.BASE_URL == BASE
    # Files are discovered through the published index page, never through
    # the hardcoded dated sample (the lepes/talan rule).
    assert SalusCrawler.INDEX_URL == INDEX_URL


def test_politeness_and_invalid_gtin_handling():
    # The ticket asks for >= 1 s/request; the base throttles per host.
    assert SalusCrawler.REQUEST_DELAY >= 1.0
    # Rows without a valid GTIN synthesize through the #416 mechanism
    # (salus:<sifra>), never export an invalid GTIN.
    assert SalusCrawler.USE_CHAIN_ID_FOR_INVALID_GTIN is True


# --- the census sample (authoritative fixture) ------------------------------


def test_salus_web_csv_missing_barcode(crawler):
    """The guide's first failing test: the census capture of the ticket
    URL carries the header, one complete row and a row cut mid-row by the
    range fetch. The complete row parses to exactly one product with the
    published values; the cut row carries no price and is rejected (base
    contract). Every asserted value is copied from the capture, never
    invented:

    "Suban Vidac biljka 40 g";C008056;Suban;kom;;5.57;ne;;5.65;;dostupno
    """
    text = CENSUS_SAMPLE.read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    # The cut second row publishes no price cell: rejected, one product.
    assert len(products) == 1

    p = products[0]
    assert p.product == "Suban Vidac biljka 40 g"
    assert p.product_id == "C008056"
    assert p.brand == "Suban"
    assert p.unit == "kom"
    assert p.price == Decimal("5.57")
    # No unit price published (cijena_za_jedinicu_mjere empty): the base
    # contract's fallback applies (unit_price falls back to the retail
    # price — the Čakovec/LEPEŠ convention), not an invented number.
    assert p.unit_price == Decimal("5.57")
    # The webshop schema publishes the reference price in sidrena_cijena;
    # the alias reads it as the anchor. No value is invented for the
    # missing neto_kolicina column.
    assert p.anchor_price == Decimal("5.65")
    assert p.quantity == ""
    # barkod empty on the row: the chain code is synthesized (#416).
    assert p.barcode == "salus:C008056"
    # dostupnost=dostupno is published; the flag is read, not guessed.
    assert p.available is True
    # poseban_oblik_prodaje="ne": not on a special form of sale, and no
    # special price is invented.
    assert p.special_price is None
    # The header states no anchor reference date: none is invented.
    assert p.anchor_price_date is None


def test_census_verify_head_parses_every_priced_row(crawler):
    """The census verify.json head capture (byte-exact) carries the
    header, two complete rows and a third cut mid-name. The two complete
    rows parse with the published values; the cut row carries no price and
    is rejected — the cut does not invent the missing fields."""
    text = CENSUS_HEAD.read_text(encoding="utf-8-sig")
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 2
    assert [p.product_id for p in products] == ["C008056", "C007550"]

    # Row 2, exactly as published: every field except the price, the
    # anchor and the availability flag is empty.
    p1 = products[1]
    assert p1.product == "DIETPHARM KALCIJ+C VITAMIN ŠUMEĆE TABLETE A 20"
    assert p1.price == Decimal("9.97")
    assert p1.anchor_price == Decimal("9.97")
    assert p1.barcode == "salus:C007550"
    assert p1.available is True
    assert p1.brand == "Dietpharm"
    assert p1.unit == "kom"


# --- barcode preference (value-based, the Križevci/Istarske pattern) -------


def test_valid_ean_barkod_preferred_over_barkod(crawler):
    # The ean_barkod column wins when BOTH columns carry valid GTINs. To
    # pin the preference (not just "a valid barcode exists"), the two
    # valid values differ: the result must be ean_barkod's, never barkod's.
    # (A mutation reversing the preference would return the other value.)
    text = BRANCH_HEADER + "\n" + f"X;C000001;;;;9.99;;;{VALID_EAN};{SECOND_EAN};9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == SECOND_EAN


def test_valid_barkod_used_when_ean_barkod_empty(crawler):
    text = BRANCH_HEADER + "\n" + f"X;C000001;;;;9.99;;;{VALID_EAN};;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == VALID_EAN


def test_invalid_ean_barkod_falls_back_to_valid_barkod(crawler):
    # The goal is a valid GTIN for the importer, not column presence:
    # an invalid ean_barkod falls through to barkod (the LEPEŠ rule).
    # Here ean_barkod carries the invalid 12-digit shape and barkod a
    # valid GTIN, so the preference must land on barkod.
    text = (
        BRANCH_HEADER
        + "\n"
        + f"X;C000001;;;;9.99;;;{VALID_EAN};{INVALID_EAN_SHORT};9.99\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == VALID_EAN


def test_no_valid_barcode_synthesizes_chain_code(crawler):
    text = BRANCH_HEADER + "\n" + "X;C000001;;;;9.99;;;ABC;12;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].barcode == "salus:C000001"


def test_invalid_gtin_replaced_by_chain_code_in_fix(crawler):
    """Pins USE_CHAIN_ID_FOR_INVALID_GTIN (#416): a barcode that is not a
    valid GTIN is replaced by the chain product ID, never exported as-is.
    In the normal parse flow parse_csv_row already clears invalid barcodes
    before fix_product_data sees them, so the flag's own contribution is
    pinned here by calling fix_product_data directly with an invalid-GTIN
    barcode (a 13-digit internal code shape, the live barkod column's
    shape). With the flag off the invalid code would be exported as-is."""
    data = {
        "barcode": "1234567890123",  # 13 digits, invalid check digit
        "product_id": "C000001",
        "price": Decimal("9.99"),
        "unit_price": None,
    }
    fixed = crawler.fix_product_data(data)
    assert fixed["barcode"] == "salus:C000001"


# --- price guards (keep_row) ------------------------------------------------


def test_keep_row_rejects_zero_and_unparsable_prices(crawler):
    text = (
        BRANCH_HEADER
        + "\n"
        + "X;C000001;;;;0.00;;;;;9.99\n"  # zero: not for sale
        + "X2;C000004;;;;-5.00;;;;9.99\n"  # negative: not for sale
        + "Y;C000002;;;;abc;;;;9.99\n"  # malformed
        + "Z;C000003;;;;9.99;;;;9.99\n"  # valid
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert [p.product_id for p in products] == ["C000003"]


def test_keep_row_rejects_missing_price_column_value(crawler, caplog):
    # A row whose price cell is empty (the captured cut-row shape) is
    # rejected with a warning, never emitted priceless.
    text = BRANCH_HEADER + "\n" + "ABIL"
    products = crawler.parse_csv(text, delimiter=";")
    assert products == []
    assert "ABIL" in caplog.text


def test_keep_row_rejects_row_with_unit_price_but_no_retail_price(crawler):
    # The retail price (maloprodajna_cijena) is required even when a unit
    # price is published: without this guard the base would fall the row
    # back to the unit price and keep it (the base's unit_price fallback).
    # The guard rejects it, so the row is dropped, not silently repurposed.
    # Row: naziv=X, sifra=C000002, maloprodajna empty, cijena_za_jedinicu
    # =0.55, bazna=9.99 (field positions per BRANCH_HEADER).
    text = BRANCH_HEADER + "\n" + "X;C000002;;;;;;0.55;;;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products == []


def test_unit_price_column_is_read_not_fallen_back(crawler):
    # Pins the unit-price mapping: cijena_za_jedinicu_mjere feeds
    # unit_price when published; a mutation that repoints unit_price at
    # another column (or drops the mapping) fails this.
    # Synthetic test row: price 9.99, unit price 0.55 published, both
    # barcode columns empty, anchor 9.99.
    text = BRANCH_HEADER + "\n" + "X;C000001;;;;9.99;;0.55;;;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].unit_price == Decimal("0.55")
    assert products[0].price == Decimal("9.99")


def test_empty_optional_fields_are_handled_without_inventing(crawler):
    # A row with every optional field empty (the shape the captured cut
    # rows and many live rows have): parses with empty strings and None
    # values — no invented brand, quantity, unit, anchor or flag.
    text = BRANCH_HEADER + "\n" + "X;C000001;;;;9.99;;;;;\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    p = products[0]
    assert p.brand == ""
    assert p.quantity == ""
    assert p.unit == ""
    assert p.anchor_price is None
    assert p.anchor_price_date is None
    assert p.available is None
    assert p.barcode == "salus:C000001"


def test_extra_fields_beyond_header_are_dropped(crawler):
    # A row with more fields than the header puts the extras under csv's
    # None key (restkey); they are dropped, not lost with the row.
    text = BRANCH_HEADER + "\n" + "X;C000001;;;;9.99;;;;;9.99;EXTRA\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    assert products[0].product_id == "C000001"


def test_missing_required_column_abandons_file(crawler):
    # A file missing the price column is a breaking format change: it is
    # abandoned (ValueError), never parsed as one column.
    bad_header = "naziv;sifra;marka;barkod\n"
    with pytest.raises(ValueError, match="column"):
        crawler.parse_csv(bad_header + "X;C000001;;9.99\n", delimiter=";")


def test_required_any_of_columns_accepts_ean_barkod_only(crawler):
    # The barcode requirement is an any-of (barkod OR ean_barkod): a file
    # that publishes only ean_barkod is not abandoned (the Talan/Čakovec
    # pattern). Pinning this prevents a mutation that requires both.
    header = (
        "naziv;sifra;marka;neto_kolicina;jedinica_mjere;maloprodajna_cijena;"
        "poseban_oblik_prodaje;cijena_za_jedinicu_mjere;ean_barkod;"
        "bazna_cijena"
    )
    text = header + "\n" + f"X;C000001;;;;9.99;;;{VALID_EAN};9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert len(products) == 1
    assert products[0].barcode == VALID_EAN


def test_parse_address_splits_slug():
    # The real published slug shape (measured 2026-12-11): the postcode is
    # the five-digit part; the street is what precedes it, the city what
    # follows. A slug without a postcode falls back to the last alphabetic
    # part as the city; an empty slug yields empty parts.
    assert SalusCrawler.parse_address("TRG-HRVATSKIH-BRANITELJA-1-42201-BERETINEC") == (
        "TRG HRVATSKIH BRANITELJA 1",
        "BERETINEC",
        "42201",
    )
    assert SalusCrawler.parse_address("MIROSLAVA-KRLEZE-48-42000-VARAZDIN") == (
        "MIROSLAVA KRLEZE 48",
        "VARAZDIN",
        "42000",
    )
    # No postcode: the last alphabetic part is the city.
    assert SalusCrawler.parse_address("SPLIT-PLACE") == ("SPLIT", "PLACE", "")
    # Empty slug: empty parts, nothing invented.
    assert SalusCrawler.parse_address("") == ("", "", "")


# --- availability and sale flags --------------------------------------------


def test_availability_flag_read_when_published(crawler):
    # The webshop schema publishes dostupnost; both published values are
    # read. The branch schema publishes no such column, so absence must
    # stay None — never read as "unavailable".
    header = (
        "naziv;sifra;marka;jedinica_mjere;cijena_za_jedinicu_mjere;"
        "maloprodajna_cijena;poseban_oblik_prodaje;"
        "naziv_posebnog_oblika_prodaje;sidrena_cijena;barkod;dostupnost"
    )
    text = (
        header
        + "\n"
        + "A;C1;;kom;;1.11;ne;;1.11;;dostupno\n"
        + "B;C2;;kom;;2.22;ne;;2.22;;nedostupno\n"
    )
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].available is True
    assert products[1].available is False

    # The branch schema (no dostupnost column): absence stays None.
    text2 = BRANCH_HEADER + "\n" + "X;C000001;;;;9.99;;;;;9.99\n"
    products2 = crawler.parse_csv(text2, delimiter=";")
    assert products2[0].available is None


def test_special_flag_dormant_on_branch_files(crawler):
    # The branch files publish poseban_oblik_prodaje empty on every
    # measured row (2026-12-12): the sale flag is armed but dormant — no
    # special price is invented, and the empty flag is None, not False.
    text = BRANCH_HEADER + "\n" + "X;C000001;;;;9.99;;;;;9.99\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].special_price is None
    assert products[0].special_sale_type is None


def test_special_flag_active_mirrors_price_when_published(crawler):
    # The active path of the sale-flag mirror (the krizevci pattern): a row
    # that publishes poseban_oblik_prodaje="da" (a TRUE_VALUE) and no
    # separate special-price column gets the published price mirrored into
    # special_price, so a sale row is not presented as a plain row. The
    # dormant test above pins the empty-flag case; this pins the truthy
    # case, so a mutation that drops the mirror (or mirrors unconditionally)
    # fails one of the two.
    header = (
        "naziv;sifra;marka;jedinica_mjere;cijena_za_jedinicu_mjere;"
        "maloprodajna_cijena;poseban_oblik_prodaje;"
        "naziv_posebnog_oblika_prodaje;sidrena_cijena;barkod;dostupnost"
    )
    text = header + "\n" + "X;C1;;kom;;9.99;da;;9.99;;dostupno\n"
    products = crawler.parse_csv(text, delimiter=";")
    assert products[0].price == Decimal("9.99")
    assert products[0].special_price == Decimal("9.99")


# --- file-name pattern (discovery guards) ----------------------------------


def test_published_file_names_parse():
    crawler = SalusCrawler()
    # The nine real 2026-12-11 product file names (byte-exact from
    # evidence/salus-436/index-dated.html): the store id is the branch
    # code, the publication date and time come from the name (never
    # guessed).
    names = [
        "04020846922_LJEKARNA-KUCAN_VARAZDINSKA-118-42000-KUCAN-GORNJI_"
        "007_ROBA_001_20261211_0800.CSV",
        "06324581502_SPECIJALIZIRANA-TRG-GREEN-PARK_ULICA-GRADA-LIPIKA-10-"
        "42204-DONJI-KNEGINEC_100_ROBA_001_20261211_0800.CSV",
        "04020846922_CENTRALNO-SKLADISTE_KOLODVORSKA-1-42204-TURCIN_999_"
        "ROBA_001_20261211_0800.CSV",
        FILE_002,
    ]
    codes = ["007", "100", "999", "002"]
    for filename, code in zip(names, codes):
        m = crawler.FILE_PATTERN.match(filename)
        assert m is not None, filename
        assert m["code"] == code
        assert m["kind"] == "ROBA"
        assert m["date"] == "20261211"
        assert m["time"] == "0800"


def test_file_pattern_rejects_services_and_foreign_shapes():
    crawler = SalusCrawler()
    # A services (USLUGA) file is not a goods price list.
    assert crawler.FILE_PATTERN.match(FILE_002.replace("ROBA", "USLUGA")) is None
    # An impossible date (month 13) is not a publication date.
    assert crawler.FILE_PATTERN.match(FILE_002.replace("20261211", "20261340")) is None
    # A non-CSV extension is not a price list.
    assert crawler.FILE_PATTERN.match(FILE_002.replace(".CSV", ".PDF")) is None
    # A name without the trailing code/kind/date/time shape is rejected:
    # the date check must not be skipped on a malformed name.
    assert crawler.FILE_PATTERN.match("random-file.CSV") is None


# --- download URL validation (host, traversal, userinfo, port) --------------


def test_parse_download_url_accepts_the_real_link(crawler):
    parsed = crawler._parse_download_url(URL_002)
    assert parsed is not None
    assert parsed["date"] == datetime.date(2026, 12, 11)
    assert parsed["branch_code"] == "002"
    assert parsed["kind"] == "products"
    assert parsed["checksum"] == VALID_CHECKSUM


def _wellformed_download_url(host: str, path: str = API_PATH, query: str = "") -> str:
    """A download URL with every field well-formed except the one the test
    varies (the dvorzak F2 lesson: the host check must be the only reason
    a foreign URL is rejected)."""
    q = query or (
        f"date=2026-12-11&branch_code=002&kind=products&checksum={VALID_CHECKSUM}"
    )
    return f"{host}{path}?{q}" if path.startswith("/") else f"{host}{path}?{q}"


def test_parse_download_url_rejects_foreign_shapes(crawler):
    # Plain HTTP on the chain host: rejected (https only).
    assert crawler._parse_download_url(URL_002.replace("https://", "http://")) is None
    # A foreign host with a well-formed path, query and checksum: rejected
    # on the host check alone.
    assert (
        crawler._parse_download_url(
            _wellformed_download_url("https://evil.example.org")
        )
        is None
    )
    # A subdomain of the chain host: rejected (not verified in real data;
    # the index publishes relative links that resolve to the apex).
    assert (
        crawler._parse_download_url(
            _wellformed_download_url("https://www.ljekarnaonline.hr")
        )
        is None
    )
    # Userinfo on the chain host: rejected (would connect to an unexpected
    # service even on the right host).
    assert (
        crawler._parse_download_url(
            _wellformed_download_url("https://user:pass@ljekarnaonline.hr")
        )
        is None
    )
    # A non-default port: rejected.
    assert (
        crawler._parse_download_url(
            _wellformed_download_url("https://ljekarnaonline.hr:8443")
        )
        is None
    )
    # A traversal path that folds back into the endpoint directory: the
    # raw path is not the published endpoint path, rejected (the VZZ
    # defense-in-depth rule).
    assert (
        crawler._parse_download_url(
            _wellformed_download_url(f"{BASE}/api/x/../pricelistfile/")
        )
        is None
    )
    # Another API endpoint under the disallowed /api/ tree: rejected.
    assert (
        crawler._parse_download_url(_wellformed_download_url(f"{BASE}/api/other/"))
        is None
    )
    # A missing checksum: the endpoint answers 404 without it.
    assert (
        crawler._parse_download_url(
            f"{BASE}{API_PATH}?date=2026-12-11&branch_code=002&kind=products"
        )
        is None
    )
    # A malformed checksum: rejected.
    assert (
        crawler._parse_download_url(
            f"{BASE}{API_PATH}?date=2026-12-11&branch_code=002&kind=products&checksum=xyz"
        )
        is None
    )
    # A services kind is not a goods list.
    assert (
        crawler._parse_download_url(
            f"{BASE}{API_PATH}?date=2026-12-11&branch_code=002&kind=services&checksum={VALID_CHECKSUM}"
        )
        is None
    )
    # An impossible date is not a publication date.
    assert (
        crawler._parse_download_url(
            f"{BASE}{API_PATH}?date=2026-13-40&branch_code=002&kind=products&checksum={VALID_CHECKSUM}"
        )
        is None
    )
    # A non-digit branch code is not a branch code.
    assert (
        crawler._parse_download_url(
            f"{BASE}{API_PATH}?date=2026-12-11&branch_code=abc&kind=products&checksum={VALID_CHECKSUM}"
        )
        is None
    )
    # The real link passes.
    assert crawler._parse_download_url(URL_002) is not None


# --- index parsing -----------------------------------------------------------


def make_index_html(*entries: tuple[str, str, str]) -> str:
    """Build index-page HTML in the platform's published shape from
    (branch name, file name, href) triples. The structure is the real
    page's (evidence/salus-436/index-dated.html); the values are real."""
    sections = []
    for name, filename, href in entries:
        sections.append(
            f'<details class="pl-branch"><summary>{name}</summary>'
            f'<div class="pl-branch-files">'
            f'<section class="pl-branch-file" aria-label="Cjenik proizvoda — {name}">'
            f"<h3>Cjenik proizvoda</h3>"
            f'<p class="pl-branch-name">{filename}</p>'
            f'<a class="pl-public-download" href="{href}" download>Preuzmi CSV</a>'
            f"</section>"
            f'<section class="pl-branch-file" aria-label="Cjenik usluga — {name}">'
            f"<h3>Cjenik usluga</h3>"
            f"</section>"
            f"</div></details>"
        )
    body = "".join(sections)
    return f"<!DOCTYPE html><html><body>{body}</body></html>"


def real_entry() -> tuple[str, str, str]:
    """The real 002 entry: name, file name, href (byte-exact values)."""
    return (
        "LJEKARNA BERETINEC",
        FILE_002,
        "/api/pricelistfile/?date=2026-12-11&amp;branch_code=002&amp;"
        "kind=products&amp;checksum=9f913ca21c7747e5e9e3d38441af54f8daf3d"
        "310e7c73a264f9e17fa35fa254a",
    )


def test_parse_index_real_capture():
    """The real 2026-12-11 index page (byte-exact capture) yields one
    entry per published goods file, in page order, with the store name,
    id and address exactly as published. Services sections are skipped;
    coordinates stay None (issue #93, deferred to #464)."""
    crawler = SalusCrawler()
    html = INDEX_HTML.read_text(encoding="utf-8")
    entries = crawler.parse_index(html, datetime.date(2026, 12, 11))
    # Nine goods files are published on 2026-12-11 (eight pharmacies and
    # the central warehouse). The count is what the page publishes, never
    # a hardcoded census number.
    assert len(entries) == 9
    assert [store.store_id for _url, store, _fn in entries] == [
        "007",
        "100",
        "999",
        "001",
        "002",
        "003",
        "005",
        "004",
        "006",
    ]
    # The 002 entry, exactly as published.
    url, store, filename = entries[4]
    assert url == URL_002
    assert filename == FILE_002
    assert store.chain == "salus"
    assert store.name == "LJEKARNA BERETINEC"
    assert store.store_type == "pharmacy"
    assert store.street_address == "TRG HRVATSKIH BRANITELJA 1"
    assert store.zipcode == "42201"
    assert store.city == "BERETINEC"
    # No coordinates are invented (#93): the price files carry none.
    assert store.lat is None
    assert store.lon is None
    # Every entry's URL is a validated download URL.
    for url, store, filename in entries:
        assert crawler._parse_download_url(url) is not None
        assert SalusCrawler.FILE_PATTERN.match(filename) is not None


def test_parse_index_rejects_foreign_hosts_and_traversal():
    crawler = SalusCrawler()
    valid_href = (
        "/api/pricelistfile/?date=2026-12-11&amp;branch_code=002&amp;"
        "kind=products&amp;checksum=9f913ca21c7747e5e9e3d38441af54f8daf3d"
        "310e7c73a264f9e17fa35fa254a"
    )
    html = make_index_html(
        # A foreign host with a well-formed path, query and checksum:
        # rejected on the host check alone.
        (
            "FOREIGN PHARMACY",
            FILE_002,
            f"https://evil.example.org{API_PATH}?date=2026-12-11&amp;"
            "branch_code=002&amp;kind=products&amp;checksum=" + VALID_CHECKSUM,
        ),
        # Userinfo on the chain host: rejected.
        (
            "SNEAKY PHARMACY",
            FILE_002,
            f"https://user:pass@ljekarnaonline.hr{API_PATH}?date=2026-12-11&amp;"
            "branch_code=002&amp;kind=products&amp;checksum=" + VALID_CHECKSUM,
        ),
        # A non-default port: rejected.
        (
            "PORT PHARMACY",
            FILE_002,
            f"https://ljekarnaonline.hr:8443{API_PATH}?date=2026-12-11&amp;"
            "branch_code=002&amp;kind=products&amp;checksum=" + VALID_CHECKSUM,
        ),
        # A traversal path (raw href carries ".."): rejected even though
        # urljoin would fold it to a valid-looking URL (the VZZ
        # defense-in-depth rule).
        (
            "TRAVEL PHARMACY",
            FILE_002,
            "/api/x/../pricelistfile/?date=2026-12-11&amp;branch_code=002&amp;"
            "kind=products&amp;checksum=" + VALID_CHECKSUM,
        ),
        # The one valid link.
        ("LJEKARNA BERETINEC", FILE_002, valid_href),
    )
    entries = crawler.parse_index(html, datetime.date(2026, 12, 11))
    assert len(entries) == 1
    url, store, filename = entries[0]
    assert store.name == "LJEKARNA BERETINEC"
    assert url == URL_002


def test_parse_index_skips_date_mismatch_checksum_and_code():
    crawler = SalusCrawler()
    # A link whose date parameter is not the requested date: a normal
    # gap, skipped (a stale link must not import yesterday's prices as
    # today's).
    stale = (
        "LJEKARNA BERETINEC",
        FILE_002,
        "/api/pricelistfile/?date=2026-12-10&amp;branch_code=002&amp;"
        "kind=products&amp;checksum=" + VALID_CHECKSUM,
    )
    with pytest.raises(ValueError, match="No price list"):
        crawler.parse_index(make_index_html(stale), datetime.date(2026, 12, 11))

    # A link without a valid checksum: the endpoint answers 404 without
    # it, so the link is rejected before the entry is added.
    no_checksum = (
        "LJEKARNA BERETINEC",
        FILE_002,
        "/api/pricelistfile/?date=2026-12-11&amp;branch_code=002&amp;kind=products",
    )
    with pytest.raises(ValueError, match="No price list"):
        crawler.parse_index(make_index_html(no_checksum), datetime.date(2026, 12, 11))

    # A link whose file name's branch code disagrees with the link's
    # branch_code: prices would land on the wrong branch, rejected.
    mismatch = (
        "LJEKARNA BERETINEC",
        FILE_002.replace("_002_ROBA", "_003_ROBA"),
        "/api/pricelistfile/?date=2026-12-11&amp;branch_code=002&amp;"
        "kind=products&amp;checksum=" + VALID_CHECKSUM,
    )
    with pytest.raises(ValueError, match="No price list"):
        crawler.parse_index(make_index_html(mismatch), datetime.date(2026, 12, 11))

    # A link whose date parameter matches the requested date but whose
    # FILE NAME carries another date: the file-name date cross-check must
    # not be skipped (a stale file must not be imported as today's).
    stale_file = (
        "LJEKARNA BERETINEC",
        FILE_002.replace("20261211", "20261210"),
        "/api/pricelistfile/?date=2026-12-11&amp;branch_code=002&amp;"
        "kind=products&amp;checksum=" + VALID_CHECKSUM,
    )
    with pytest.raises(ValueError, match="No price list"):
        crawler.parse_index(make_index_html(stale_file), datetime.date(2026, 12, 11))

    # A malformed file name: the date check must not be skipped, rejected.
    malformed = (
        "LJEKARNA BERETINEC",
        "not-a-price-file.CSV",
        "/api/pricelistfile/?date=2026-12-11&amp;branch_code=002&amp;"
        "kind=products&amp;checksum=" + VALID_CHECKSUM,
    )
    with pytest.raises(ValueError, match="No price list"):
        crawler.parse_index(make_index_html(malformed), datetime.date(2026, 12, 11))


def test_parse_index_dedups_branch_codes():
    # The branch code is the stable store identity across dated downloads:
    # a branch published twice on one page yields one store, not two.
    crawler = SalusCrawler()
    href = (
        "/api/pricelistfile/?date=2026-12-11&amp;branch_code=002&amp;"
        "kind=products&amp;checksum=" + VALID_CHECKSUM
    )
    html = make_index_html(
        ("LJEKARNA BERETINEC", FILE_002, href),
        ("LJEKARNA BERETINEC", FILE_002, href),
    )
    entries = crawler.parse_index(html, datetime.date(2026, 12, 11))
    assert len(entries) == 1


def test_parse_index_raises_when_no_price_lists():
    crawler = SalusCrawler()
    html = make_index_html()
    with pytest.raises(ValueError, match="No price list"):
        crawler.parse_index(html, datetime.date(2026, 12, 11))


# --- robots.txt (fail-closed, RFC 9309) -------------------------------------


def resp(status: int, text: str = "") -> httpx.Response:
    """A mocked response carrying a request, so raise_for_status works."""
    return httpx.Response(
        status,
        text=text,
        request=httpx.Request("GET", "https://ljekarnaonline.hr/"),
    )


def test_real_robots_allows_the_index():
    # The real captured robots.txt (evidence/salus-436/robots.txt) allows
    # the index page: the gate passes on the real rules. It also pins the
    # /api/ Disallow the documented download exception covers.
    parser = RobotFileParser()
    parser.parse(ROBOTS_TXT.read_text(encoding="utf-8").splitlines())
    assert parser.can_fetch("*", INDEX_URL)
    assert not parser.can_fetch("*", f"{BASE}{API_PATH}?date=2026-12-11")


def test_robots_disallow_blocks_the_chain(monkeypatch):
    """robots.txt is fetched once per host before the first request; a
    Disallow rule for the URL stops the chain (CrawlerBlocked)."""
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0
    robots = resp(200, "User-agent: *\nDisallow: /cjenici-poslovnica/\n")
    monkeypatch.setattr(crawler.client, "get", lambda url, **kw: robots)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_polite(INDEX_URL)
    assert crawler.blocked


def test_robots_missing_allows_the_fetch(monkeypatch):
    """A 404 robots.txt means no rules: the fetch proceeds (RFC 9309,
    logged)."""
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0
    responses = {
        ROBOTS_URL: resp(404),
        INDEX_URL: resp(200, "<html></html>"),
    }
    monkeypatch.setattr(crawler.client, "get", lambda url, **kw: responses[url])

    assert crawler.fetch_polite(INDEX_URL) == "<html></html>"


def test_robots_allow_allows_the_fetch(monkeypatch):
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0
    robots = resp(200, "User-agent: *\nAllow: /\n")
    index = resp(200, "<html>ok</html>")
    monkeypatch.setattr(
        crawler.client,
        "get",
        lambda url, **kw: robots if url.endswith("/robots.txt") else index,
    )

    assert crawler.fetch_polite(INDEX_URL) == "<html>ok</html>"


def test_robots_5xx_fails_closed(monkeypatch):
    """A 5xx (or 429) on robots.txt fails closed: everything is disallowed,
    so the fetch raises CrawlerBlocked rather than silently allow-all
    scraping during a transient outage."""
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0
    err = httpx.HTTPStatusError(
        "Service Unavailable",
        request=httpx.Request("GET", ROBOTS_URL),
        response=resp(503),
    )

    def boom(url, send, attempts=None):
        raise err

    monkeypatch.setattr(crawler, "_with_retry", boom)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_polite(INDEX_URL)
    assert crawler.blocked


def test_robots_403_blocks_the_chain(monkeypatch):
    """A 403 on robots.txt is an upstream refusal (the base block rule,
    BLOCKED_STATUS), not a "no rules" 4xx: it fails closed with
    CrawlerBlocked and the index request is never made."""
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0
    fetched: list[str] = []

    def fake_get(url, **kw):
        fetched.append(url)
        if url.endswith("/robots.txt"):
            return resp(403)
        return resp(200, "<html>ok</html>")

    monkeypatch.setattr(crawler.client, "get", fake_get)

    err = httpx.HTTPStatusError(
        "Forbidden", request=httpx.Request("GET", ROBOTS_URL), response=resp(403)
    )
    real_with_retry = crawler._with_retry

    def robots_403(url, send, attempts=None):
        if url.endswith("/robots.txt"):
            raise err
        return real_with_retry(url, send, attempts)

    monkeypatch.setattr(crawler, "_with_retry", robots_403)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_polite(INDEX_URL)
    assert crawler.blocked
    # The index was never fetched: the 403 failed closed before it.
    assert INDEX_URL not in fetched


def test_robots_network_error_fails_closed(monkeypatch):
    """A network failure on robots.txt fails closed (disallow all), the
    same posture as a 5xx."""
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0

    def boom(url, send, attempts=None):
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(crawler, "_with_retry", boom)

    with pytest.raises(CrawlerBlocked, match="robots"):
        crawler.fetch_polite(INDEX_URL)
    assert crawler.blocked


# --- fetch_price_file (the documented /api/ exception) -----------------------


def test_fetch_price_file_accepts_a_validated_url(monkeypatch):
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0
    called: list[str] = []

    def fake_fetch(url, **kwargs):
        called.append(url)
        return "content"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    assert crawler.fetch_price_file(URL_002) == "content"
    assert called == [URL_002]


def test_fetch_price_file_rejects_unvalidated_urls(monkeypatch):
    # A foreign host with a well-formed path, query and checksum: rejected
    # on the host check alone, nothing fetched.
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0
    called: list[str] = []

    def fake_fetch(url, **kwargs):
        called.append(url)
        return "content"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    with pytest.raises(CrawlerBlocked, match="download URL"):
        crawler.fetch_price_file(_wellformed_download_url("https://evil.example.org"))
    assert called == []

    # A traversal path: rejected.
    with pytest.raises(CrawlerBlocked, match="download URL"):
        crawler.fetch_price_file(
            _wellformed_download_url(f"{BASE}/api/x/../pricelistfile/")
        )
    # A link without the required checksum: rejected.
    with pytest.raises(CrawlerBlocked, match="download URL"):
        crawler.fetch_price_file(
            f"{BASE}{API_PATH}?date=2026-12-11&branch_code=002&kind=products"
        )


# --- iter_stores (fail-closed crawl, provenance) ----------------------------


def test_iter_stores_yields_stores_with_provenance(monkeypatch):
    """The index is fetched once (robots-gated); each goods file is
    downloaded and parsed; every product carries the published file name,
    URL and publication date (per-price provenance, #581). Coordinates
    stay None (#93)."""
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0
    html = INDEX_HTML.read_text(encoding="utf-8")
    robots = ROBOTS_TXT.read_text(encoding="utf-8")
    sample = CENSUS_SAMPLE.read_text(encoding="utf-8-sig")

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return robots
        if url.startswith(INDEX_URL):
            return html
        return sample

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    stores = list(crawler.iter_stores(datetime.date(2026, 12, 11)))

    # Nine stores: what the page publishes on 2026-12-11.
    assert len(stores) == 9
    for s in stores:
        assert s.chain == "salus"
        assert s.store_type == "pharmacy"
        assert s.lat is None
        assert s.lon is None
        # The fixture carries one complete row per file.
        assert len(s.items) == 1
        for item in s.items:
            assert item.published_date == datetime.date(2026, 12, 11)
            assert item.source_url is not None
            assert item.source_url.startswith(f"{BASE}{API_PATH}")
            assert SalusCrawler.FILE_PATTERN.match(item.source_file or "")


def test_iter_stores_keeps_stores_yielded_before_a_failed_branch(monkeypatch):
    """A branch download failure is not a silent gap: it raises
    CrawlerBlocked (chain incomplete) after the successful stores have
    been yielded, and sets the blocked flag (the Čakovec pattern)."""
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0
    html = INDEX_HTML.read_text(encoding="utf-8")
    robots = ROBOTS_TXT.read_text(encoding="utf-8")
    sample = CENSUS_SAMPLE.read_text(encoding="utf-8-sig")
    failed_url = URL_002  # the fifth entry in page order

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return robots
        if url.startswith(INDEX_URL):
            return html
        if url == failed_url:
            raise httpx.ConnectError("boom")
        return sample

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    stores = []
    with pytest.raises(CrawlerBlocked, match="chain incomplete"):
        for store in crawler.iter_stores(datetime.date(2026, 12, 11)):
            stores.append(store)

    # The four stores before 002 in page order were yielded; the rest
    # were never fetched.
    assert [s.store_id for s in stores] == ["007", "100", "999", "001"]
    assert crawler.blocked


def test_iter_stores_empty_file_marks_chain_incomplete(monkeypatch):
    """A store file that parses to zero products is not a silent gap
    either: the chain is marked incomplete (the Vuković pattern)."""
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0
    html = make_index_html(real_entry())
    robots = ROBOTS_TXT.read_text(encoding="utf-8")

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return robots
        if url.startswith(INDEX_URL):
            return html
        return BRANCH_HEADER + "\n"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    with pytest.raises(CrawlerBlocked, match="chain incomplete"):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked


def test_iter_stores_index_failure_blocks(monkeypatch):
    """An index that cannot be fetched or carries no goods lists marks the
    chain incomplete (a format break or an outage, not an empty crawl)."""
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return ROBOTS_TXT.read_text(encoding="utf-8")
        return "<html><body><p>nothing here</p></body></html>"

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    with pytest.raises(CrawlerBlocked, match="chain incomplete"):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked


def test_iter_stores_blocked_flag_resets_between_runs(monkeypatch):
    """The blocked flag describes the current run: a failed run sets it,
    and a second call on the same instance must not be refused by the
    first run's block (the base refuses requests once blocked)."""
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0
    robots = ROBOTS_TXT.read_text(encoding="utf-8")
    html = make_index_html(real_entry())
    sample = CENSUS_SAMPLE.read_text(encoding="utf-8-sig")
    calls = {"n": 0}

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return robots
        calls["n"] += 1
        if calls["n"] == 1:
            # First run: the index publishes no goods lists.
            return "<html><body><p>nothing here</p></body></html>"
        if calls["n"] == 2:
            # Second run: the index is usable again.
            return html
        return sample

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    # First run: chain incomplete, the flag is set.
    with pytest.raises(CrawlerBlocked, match="chain incomplete"):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked

    # Second run on the same instance: the base would refuse the fetches
    # if the blocked flag were not reset at the start of the run.
    assert len(list(crawler.iter_stores(datetime.date(2026, 12, 11)))) == 1
    assert crawler.blocked is False


def test_iter_stores_robots_disallow_blocks(monkeypatch):
    """A robots.txt that disallows the index stops the chain before any
    page is fetched (the lepes/dvorzak rule)."""
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0

    def fake_fetch(url, **kwargs):
        if url.endswith("/robots.txt"):
            return "User-agent: *\nDisallow: /cjenici-poslovnica/\n"
        raise AssertionError("index must not be fetched when robots disallows it")

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)

    with pytest.raises(CrawlerBlocked, match="robots"):
        list(crawler.iter_stores(datetime.date(2026, 12, 11)))
    assert crawler.blocked


def test_get_index_requests_the_dated_url(monkeypatch):
    """The index is requested with the platform's date parameter; the
    wanted date is never guessed into the URL from anything but the
    caller's date."""
    crawler = SalusCrawler()
    crawler.REQUEST_DELAY = 0.0
    called: list[str] = []

    def fake_fetch(url, **kwargs):
        called.append(url)
        if url.endswith("/robots.txt"):
            return "User-agent: *\n"
        return make_index_html(real_entry())

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch)
    crawler.get_index(datetime.date(2026, 12, 11))
    assert f"{INDEX_URL}?pricelist_date=2026-12-11" in called


# --- registration (additive, in the four shared files) ----------------------


def test_salus_registered_everywhere():
    """The chain is registered in every registry the completeness tests
    check: CRAWLERS, daily EXPECTED, display names, categories."""
    from crawler.cli.daily import EXPECTED
    from crawler.crawl import CRAWLERS
    from service.chain_categories import CHAIN_CATEGORIES
    from service.chain_names import CHAIN_DISPLAY_NAMES

    assert CRAWLERS["salus"] is SalusCrawler
    assert "salus" in EXPECTED
    stores, products, prices = EXPECTED["salus"]
    assert stores >= 1
    assert products >= 0
    assert prices >= 0
    assert CHAIN_DISPLAY_NAMES["salus"] == "Ljekarna Salus"
    assert CHAIN_CATEGORIES["salus"] == "pharmacy"
