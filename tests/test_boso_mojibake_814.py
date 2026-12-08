"""Tests for the boso cp1252-misread repair (cjena-crawler, cjena-hr#814).

boso's price-list files are valid UTF-8, but the text inside them already
carries Central-European bytes misread once, upstream: the cp1252 readings
of cp1250 bytes. Byte 0xC6 is Ć in cp1250 and Æ in cp1252, 0xC8 is Č but
È, 0xD0 is Đ but Ð, so "ŠEĆER KRIST" arrives in the feed as "ŠEÆER KRIST"
(EAN 3859888112049 reached the UI as "ŠEÆER KRIST 1 kg VIRO" while other
chains spelled the same word correctly). Re-decoding the file cannot fix
text that is already mis-decoded inside it, so crawler/store/boso.py
reverses the misread per character via CP1252_MISREAD.

The corrupted and correct lines below are verbatim from the boso output of
2026-12-06..08 (crawl-root data), so the fixtures are real feed data, not
invented prose. All inputs are fixture strings; no network, no database.
"""

import datetime

import pytest

from crawler.store.boso import CP1252_MISREAD, BosoCrawler, repair_cp1252_misread

# Lines containing corrupted characters, verbatim from boso output 2026-12-06..08.
CORRUPTED_LINES = [
    # (feed text, expected repaired text)
    ("ŠEÆER KRIST 1 kg VIRO", "ŠEĆER KRIST 1 kg VIRO"),  # the issue's EAN 3859888112049
    ("BOŽIÆ ZVIJEZDE 7,5 cm 6/1 ZLAT.2", "BOŽIĆ ZVIJEZDE 7,5 cm 6/1 ZLAT.2"),
    ("PIÆE FANTA 330 ml LIM.", "PIĆE FANTA 330 ml LIM."),
    ("IGRAÈ KAMION FARMA GQS201425", "IGRAČ KAMION FARMA GQS201425"),
    ("ÈOKOL MILKA 100 g KARAMELA PUNJ", "ČOKOL MILKA 100 g KARAMELA PUNJ"),
    ("DJEÈJI", "DJEČJI"),
    ("SVIJEÆA ROÐENDAN 9", "SVIJEĆA ROĐENDAN 9"),  # Æ and Ð in one line
    ("KOŠARICA PLET.OKR.SMEÐA 23x9 cm", "KOŠARICA PLET.OKR.SMEĐA 23x9 cm"),
    ("JUHA ALEVA 45 g KOKOŠJA DOMAÆA", "JUHA ALEVA 45 g KOKOŠJA DOMAĆA"),
    ("ROÐENDANSKE SVIJEÆICE", "ROĐENDANSKE SVIJEĆICE"),
]

# Correct Croatian lines from the same outputs: contain Ć/Č/Đ/Š/Ž (and even
# lowercase ć/š) but none of the six misread characters, so they must not
# change.
CORRECT_LINES = [
    "ŠEĆER KRISTAL 1kg VIROVITICA",
    "ČOKOL VREĆI 65 g USKRšNJA COSM",  # correct Č, ć and š in one line
    "BOMB. KRAŠ 80 g 505 BEZ ŠEćER",  # correct lowercase ć
    "BOŽIĆ ZVIJEZDE 7,5 cm 6/1 ZLAT.2",
    "POŽEGA",
    "ĐAKOVO 4 ( KOLOMAN )",
    "KOLAČE",
    "TJEST DR.SCHÄR 250 g BEZGL.SPAGH",  # Ä is not a Croatian-letter confusion
]


def test_issue_example_repaired():
    """The exact string from cjena-hr#814 must come out as correct Croatian."""
    assert repair_cp1252_misread("ŠEÆER KRIST 1 kg VIRO") == "ŠEĆER KRIST 1 kg VIRO"


def test_root_cause_mechanism():
    """The corruption is exactly cp1250 text decoded as cp1252, and the
    repair reverses it; correct text fails to encode and is left alone."""
    assert "ŠEĆER".encode("cp1250").decode("cp1252") == "ŠEÆER"
    assert "ŠEÆER".encode("cp1252").decode("cp1250") == "ŠEĆER"
    with pytest.raises(UnicodeEncodeError):
        "ŠEĆER".encode("cp1252")  # Ć is not a cp1252 character


@pytest.mark.parametrize("corrupt,repaired", CORRUPTED_LINES)
def test_corrupted_feed_lines_are_repaired(corrupt, repaired):
    assert repair_cp1252_misread(corrupt) == repaired


@pytest.mark.parametrize("text", CORRECT_LINES)
def test_correct_lines_pass_through_unchanged(text):
    assert repair_cp1252_misread(text) == text


def test_repair_is_idempotent():
    for corrupt, repaired in CORRUPTED_LINES:
        once = repair_cp1252_misread(corrupt)
        assert repair_cp1252_misread(once) == once


def test_ascii_punctuation_and_prices_untouched():
    for text in ["", "0.99", "3859888112049", "1000 G", "KOM", "A/B (C) [D] - E!"]:
        assert repair_cp1252_misread(text) == text


def test_map_contains_exactly_the_croatian_letter_confusions():
    """Every mapped character pair must be one cp1250 byte read as cp1252,
    and every target must be a Croatian letter — no invented characters."""
    croatian = set("č ć đ š ž Č Ć Đ Š Ž")
    assert set(CP1252_MISREAD.values()) <= croatian
    for misread, correct in CP1252_MISREAD.items():
        assert correct.encode("cp1250") == misread.encode("cp1252")


def test_fix_product_data_repairs_all_string_fields():
    crawler = BosoCrawler()
    data = {
        "product": "ŠEÆER KRIST 1 kg VIRO",
        "product_id": "379506",
        "brand": "VIRO",
        "category": "ÈOKOL",
        "barcode": "3859888112049",
        "price": 0.99,
        "unit_price": 0.99,
        "available": True,
    }
    out = crawler.fix_product_data(data)
    assert out["product"] == "ŠEĆER KRIST 1 kg VIRO"
    assert out["category"] == "ČOKOL"
    assert out["brand"] == "VIRO"
    assert out["price"] == 0.99


# The live feed header of 2026-12-08, verbatim.
FEED_HEADER = (
    "naziv;šifra;marka;neto količina;jedinica mjere;MPC;posebni oblik prodaje;"
    "cijena za jedinicu mjere;barkod;ean barkod;bazna cijena"
)


def test_parse_csv_repairs_names_end_to_end():
    """A real feed row (EAN 3859888112049, verbatim from the 2026-12-08
    output) must parse into a product whose name is repaired and whose
    numbers are untouched."""
    crawler = BosoCrawler()
    content = (
        FEED_HEADER
        + "\n"
        + (
            "ŠEÆER KRIST 1 kg VIRO;379506;VIRO;1000 G;KOM;0.99;0;0.99;"
            "3859888112049;3859888112049;1.33\n"
        )
    )
    products = crawler.parse_csv(content, ";")
    assert len(products) == 1
    product = products[0]
    assert product.product == "ŠEĆER KRIST 1 kg VIRO"
    assert product.product_id == "379506"
    assert product.brand == "VIRO"
    assert product.barcode == "3859888112049"
    assert float(product.price) == 0.99


def test_csv_fetch_tries_utf8_first_with_central_european_fallbacks(monkeypatch):
    """The call site keeps utf-8 first (the feed is UTF-8 as of 2026-12-08,
    verified byte-wise) with cp1250-family fallbacks so a future encoding
    switch upstream cannot cost a store's whole file."""
    crawler = BosoCrawler()
    seen: list = []

    def fake_fetch_text(url, encodings=None, **kwargs):
        seen.append((url, encodings))
        return ""  # empty content: the row loop skips parsing

    monkeypatch.setattr(crawler, "fetch_text", fake_fetch_text)
    monkeypatch.setattr(
        crawler,
        "get_stores",
        lambda: {
            "supermarket, TEST 1, Grad, TEST 1": {
                "store_type": "supermarket",
                "street_address": "TEST 1",
                "city": "Grad",
                "store_code": "TEST 1",
            }
        },
    )
    monkeypatch.setattr(
        crawler,
        "get_csv_links_for_store",
        lambda store_value, date: ["https://example.test/x.csv"],
    )
    stores = crawler.get_all_products(datetime.date(2026, 12, 8))
    assert seen == [
        ("https://example.test/x.csv", ["utf-8", "windows-1250", "iso-8859-2"])
    ]
    assert stores == []  # empty content produced no products, but no crash
