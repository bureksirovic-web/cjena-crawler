"""
Regression tests for #398: Konzum price-list file names gained an 11-digit
store-ID field right after the date.

Since the 2026-12-11 crawl, 7 of 570 stores were dropped with
"Could not parse address from: SUPERMARKET"/"MINIMARKET": their file names
now carry the company/store ID (62226620908) as the first field after the
date prefix, so parts[0] is the ID and the address regex read the store type
as an address. Same filename-prefix class as the Spar fix (#387).

The 7 fixture URLs are verbatim from crawl-root/logs/2026-12-11/konzum.log
(the ERROR lines, URL-decoded in the assertions). The expected store fields
match the pre-bug crawl output of the same stores (crawl-root data
2026-12-08: street/zipcode/city identical). The old no-ID formats documented
in parse_store_info must keep parsing (no regression).
"""

import pytest

from crawler.store.konzum import KonzumCrawler

# The 7 failing URLs from the 2026-12-11 crawl log (issue #398 evidence),
# verbatim. All carry the same leading 11-digit ID field after the date.
NEW_FORMAT_URLS = [
    (
        "https://d2depcln7eup0h.cloudfront.net/20261211-62226620908,SUPERMARKET,"
        "PU%C5%A0KARI%C4%86EVA%2015,LU%C4%8CKO%2010250%20ZAGREB,MALI-1271,ROBA,"
        "122131,20261211_0523.CSV"
    ),
    (
        "https://d2depcln7eup0h.cloudfront.net/20261211-62226620908,SUPERMARKET,"
        "CARLOTTA%20GRISI%205,%20SVETI%20ANTON%2052466%20NOVIGRAD,MALI-3274,ROBA,"
        "122293,20261211_0525.CSV"
    ),
    (
        "https://d2depcln7eup0h.cloudfront.net/20261211-62226620908,MINIMARKET,"
        "VARA%C5%BDDINSKA%2061A,POPOVEC%2010360%20SESVETE,MALI-1269,ROBA,"
        "122129,20261211_0523.CSV"
    ),
    (
        "https://d2depcln7eup0h.cloudfront.net/20261211-62226620908,MINIMARKET,"
        "ZAGREBA%C4%8CKA%20ULICA%2030,SEKETIN%2042204%20SVETI%20ILIJA,MALI-0654,"
        "ROBA,121981,20261211_0526.CSV"
    ),
    (
        "https://d2depcln7eup0h.cloudfront.net/20261211-62226620908,MINIMARKET,"
        "ULICA%20DOMOVINSKOG%20RATA%2032,VEDRINE%2021240%20TRILJ,MALI-0856,ROBA,"
        "122044,20261211_0525.CSV"
    ),
    (
        "https://d2depcln7eup0h.cloudfront.net/20261211-62226620908,MINIMARKET,"
        "OBALA%203,%2013%2020270%20VELA%20LUKA,MALI-0799,ROBA,122033,20261211_0525.CSV"
    ),
    (
        "https://d2depcln7eup0h.cloudfront.net/20261211-62226620908,MINIMARKET,"
        "MALA%20VALA%2037,VALBANDON%2052212%20FA%C5%BDANA,MALI-1539,ROBA,"
        "122187,20261211_0524.CSV"
    ),
]

# (url, expected store_type, store_id, street_address, zipcode, city). The
# street/zipcode/city match the pre-bug 2026-12-08 crawl output for the same
# stores; store_id is the code field as the chain now publishes it (the same
# prefixed shape the other 563 stores already emit).
NEW_FORMAT_EXPECTATIONS = [
    ("supermarket", "MALI-1271", "Puškarićeva 15 Lučko", "10250", "Zagreb"),
    ("supermarket", "MALI-3274", "Carlotta Grisi 5 Sveti Anton", "52466", "Novigrad"),
    ("minimarket", "MALI-1269", "Varaždinska 61A Popovec", "10360", "Sesvete"),
    ("minimarket", "MALI-0654", "Zagrebačka Ulica 30 Seketin", "42204", "Sveti Ilija"),
    ("minimarket", "MALI-0856", "Ulica Domovinskog Rata 32 Vedrine", "21240", "Trilj"),
    ("minimarket", "MALI-0799", "Obala 3 13", "20270", "Vela Luka"),
    ("minimarket", "MALI-1539", "Mala Vala 37 Valbandon", "52212", "Fažana"),
]

# The old no-ID formats documented in parse_store_info; must still parse.
OLD_FORMAT_URLS = [
    (
        "https://example.com/20250521-SUPERMARKET,REPUBLIKE%201%2031300%20BELI%20"
        "MANASTIR,0904,1629,21.05.2025,%2005-22.CSV",
        ("supermarket", "0904", "Republike 1", "31300", "Beli Manastir"),
    ),
    (
        "https://example.com/20250519-SUPERMARKET,CARLOTTA%20GRISI%205,%20SVETI%20"
        "ANTON%2052466%20NOVIGRAD,3274,1332,19.05.2025,%2005-52.CSV",
        ("supermarket", "3274", "Carlotta Grisi 5 Sveti Anton", "52466", "Novigrad"),
    ),
]


@pytest.fixture(scope="module")
def crawler():
    return KonzumCrawler()


@pytest.mark.parametrize(
    "url,expected", list(zip(NEW_FORMAT_URLS, NEW_FORMAT_EXPECTATIONS))
)
def test_store_id_prefixed_urls_parse(crawler, url, expected):
    """The 7 URLs dropped on 2026-12-11 must parse into a store (#398)."""
    store_type, store_id, street, zipcode, city = expected
    store = crawler.parse_store_info(url)
    assert store.chain == "konzum"
    assert store.store_type == store_type
    assert store.store_id == store_id
    assert store.street_address == street
    assert store.zipcode == zipcode
    assert store.city == city
    assert store.name == f"Konzum {city}"


@pytest.mark.parametrize("url,expected", OLD_FORMAT_URLS)
def test_old_format_urls_still_parse(crawler, url, expected):
    """No regression: pre-2026-12-11 file names must keep parsing (#398)."""
    store = crawler.parse_store_info(url)
    assert (
        store.store_type,
        store.store_id,
        store.street_address,
        store.zipcode,
        store.city,
    ) == expected
