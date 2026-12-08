"""cjena-hr#719: every synthesized pseudo-EAN must match the web parseId charset.

The web product route (web/app/proizvod/[id]/page.tsx) accepts a
chain-prefixed pseudo-EAN only as ``[a-z0-9]+([._][a-z0-9]+)*:\\d[\\d/]*`` —
a chain code of lowercase letters/digits joined by `_` or `.`, then a
digit-or-slash product id. The crawler synthesizes ``f"{CHAIN}:{product_id}"``
for rows without a published barcode (BaseCrawler.fix_product_data, the
product_row fallback in output.py). A CHAIN outside that charset makes every
one of its product URLs 404 silently, exactly like #217 before 8607aa7.

Fix option (a) of #719: the web grammar stays as it is; the crawler side
validates at synthesis time (common.barcodes.synthesize_chain_code) and this
module pins the enumeration, so a NEW chain code outside the charset fails CI
instead of shipping a wall of 404s.
"""

import re
from decimal import Decimal
from pathlib import Path

import pytest

from common import barcodes
from common.barcodes import is_web_chain_code, synthesize_chain_code
from crawler.crawl import CRAWLERS
from crawler.store.base import BaseCrawler
from crawler.store.models import Product
from crawler.store.output import product_row

REPO_ROOT = Path(__file__).resolve().parents[1]

# Chain codes that live outside the parseId charset TODAY, pinned so the
# enumeration test fails on any change in either direction: a new violating
# chain must be a conscious decision (migrate the code, or take issue #719's
# option (b) and extend the web grammar), never a silent 404.
#
# trgovina-krk: hyphenated since the adapter was added (3a9abfa, 2025-07-05),
# registered in CRAWLERS, 754 stores crawled daily. Its rows without a
# published barcode synthesize "trgovina-krk:<id>", which parseId splits at
# the last dash into ean "krk:<id>" -> no match -> 404. Fixing it needs a
# chain-code migration in the DB (chains.code is keyed by the crawl directory
# name) or the web-side option (b); both are outside this lane's scope.
KNOWN_NON_WEB_CHAINS = {"trgovina-krk"}

CHAIN_ASSIGN_RE = re.compile(
    r'^\s*CHAIN(?:\s*:\s*str)?\s*=\s*["\']([^"\']+)["\']', re.M
)


def _registered_chains() -> list[str]:
    """Every CHAIN value of every crawler registered for crawling."""
    return sorted({cls.CHAIN for cls in CRAWLERS.values()})


def _scanned_chain_codes() -> set[str]:
    """Every CHAIN = "..." literal in crawler/store/*.py, registered or not."""
    codes: set[str] = set()
    for path in (REPO_ROOT / "crawler" / "store").glob("*.py"):
        codes.update(CHAIN_ASSIGN_RE.findall(path.read_text(encoding="utf-8")))
    return codes


def test_registered_chain_codes_match_the_parseId_charset():
    chains = _registered_chains()
    assert chains, "no crawlers registered — enumeration test is vacuous"
    violations = {c for c in chains if not is_web_chain_code(c)}
    # Pinned in both directions: every violation must be listed, and every
    # listed code must actually violate (a migrated chain must be removed
    # from the list, not left to rot).
    assert violations == KNOWN_NON_WEB_CHAINS


def test_all_chain_literals_in_store_files_are_pinned():
    scanned = _scanned_chain_codes()
    registered = set(_registered_chains())
    # The registry is a subset of the literals on disk (every registered
    # crawler defines its CHAIN in crawler/store/).
    assert registered <= scanned
    violations = {c for c in scanned if not is_web_chain_code(c)}
    assert violations == KNOWN_NON_WEB_CHAINS


@pytest.mark.parametrize(
    "chain, expected",
    [
        # Observed live shapes (web parse-id.test.ts + the crawler registry)
        ("spar", True),
        ("bure", True),
        ("auto_hrvatska", True),
        ("djelo_vodice", True),
        ("lesnina_xxxl", True),
        ("europa92", True),
        ("a.b", True),  # dots are allowed by the grammar
        ("2", True),  # a lone digit is a valid segment
        # The #719 failure shape and near misses
        ("trgovina-krk", False),  # hyphen: splits at the last dash
        ("Konzum", False),  # uppercase
        ("_spar", False),  # leading separator
        ("spar_", False),  # trailing separator
        ("spar__x", False),  # doubled separator
        ("spar..x", False),  # doubled dot
        ("spar x", False),  # space
        ("spar-x_y", False),  # mixed separators
        ("", False),
    ],
)
def test_is_web_chain_code(chain, expected):
    assert is_web_chain_code(chain) is expected


@pytest.mark.parametrize(
    "product_id",
    [
        "26055",  # spar, observed live
        "45",  # lorenzo
        "29",  # bure
        "3944/936",  # branka: digits and slashes
        "123456",  # djelo_vodice
    ],
)
def test_synthesize_chain_code_accepts_observed_shapes(product_id):
    assert synthesize_chain_code("spar", product_id) == f"spar:{product_id}"


def test_synthesize_chain_code_rejects_empty_product_id():
    with pytest.raises(ValueError, match="without a product_id"):
        synthesize_chain_code("spar", "")
    with pytest.raises(ValueError, match="without a product_id"):
        synthesize_chain_code("spar", "   ")
    with pytest.raises(ValueError, match="without a product_id"):
        synthesize_chain_code("spar", None)


def test_synthesize_chain_code_keeps_nonweb_chains_and_warns_once():
    # No row loss for chains that already live outside the grammar: the code
    # is kept as-is (today's behaviour), but warned about once per process.
    barcodes._chain_code_warned.clear()
    try:
        assert synthesize_chain_code("trgovina-krk", "12") == "trgovina-krk:12"
        assert synthesize_chain_code("trgovina-krk", "13") == "trgovina-krk:13"
        assert barcodes._chain_code_warned == {"trgovina-krk"}
    finally:
        barcodes._chain_code_warned.clear()


def test_synthesize_chain_code_warns_for_new_violating_chains(caplog):
    barcodes._chain_code_warned.clear()
    try:
        with caplog.at_level("WARNING", logger="common.barcodes"):
            synthesize_chain_code("fresh-chain", "1")
        assert "fresh-chain" in caplog.text
        assert "#719" in caplog.text
        # A second call for the same chain stays quiet (once per process).
        caplog.clear()
        with caplog.at_level("WARNING", logger="common.barcodes"):
            synthesize_chain_code("fresh-chain", "2")
        assert caplog.text == ""
    finally:
        barcodes._chain_code_warned.clear()


class _StubCrawler(BaseCrawler):
    """Minimal crawler: enough of the base contract for fix_product_data."""

    CHAIN = "stub_chain"
    BASE_URL = "https://example.test"
    PRICE_MAP = {
        "price": ("MPC", True),
        "unit_price": ("Cijena za JM", False),
    }
    FIELD_MAP = {
        "product": ("Naziv", True),
        "product_id": ("Šifra", True),
        "brand": ("Marka", False),
        "quantity": ("Količina", False),
        "unit": ("JM", False),
        "barcode": ("Barkod", False),
        "category": ("Kategorija", False),
    }
    REQUIRED_COLUMNS = []


class _OptionalIdCrawler(_StubCrawler):
    """product_id optional, so a row can reach synthesis with an empty id."""

    FIELD_MAP = {**_StubCrawler.FIELD_MAP, "product_id": ("Šifra", False)}


class _HyphenChainCrawler(_StubCrawler):
    CHAIN = "stub-chain"  # the #719 failure shape


HEADER = "Naziv,Šifra,MPC,Barkod\n"


def test_valid_chain_synthesizes_pseudo_ean():
    [product] = _StubCrawler().parse_csv(HEADER + "Mlijeko,1,1.29,\n")
    assert product.barcode == "stub_chain:1"


def test_nonweb_chain_keeps_its_code_no_row_lost():
    # The row survives (today's behaviour for trgovina-krk); the warning is
    # the loud half of the fix.
    barcodes._chain_code_warned.clear()
    try:
        [product] = _HyphenChainCrawler().parse_csv(HEADER + "Mlijeko,1,1.29,\n")
        assert product.barcode == "stub-chain:1"
        assert "stub-chain" in barcodes._chain_code_warned
    finally:
        barcodes._chain_code_warned.clear()


def test_empty_product_id_raises_and_drops_the_row():
    crawler = _OptionalIdCrawler()
    # parse_csv_row raises: the synthesis is impossible, not just ugly.
    with pytest.raises(ValueError, match="without a product_id"):
        crawler.parse_csv_row({"Naziv": "Mlijeko", "Šifra": "", "MPC": "1.29"})
    # parse_csv logs and drops the row instead of writing "stub_chain:".
    assert crawler.parse_csv(HEADER + "Mlijeko,,1.29,\n") == []
    # A second row in the same file still parses.
    [product] = crawler.parse_csv(HEADER + "Mlijeko,,1.29,\nVoda,2,0.99,\n")
    assert product.product_id == "2"


def test_product_row_fallback_uses_the_same_guard():
    product = Product(
        product="Mlijeko",
        product_id="1",
        brand="",
        quantity="",
        unit="",
        price=Decimal("1.29"),
        unit_price=Decimal("1.29"),
        barcode="",
        category="",
    )
    assert product_row("spar", product)["barcode"] == "spar:1"

    product_nobarcode_id = product.model_copy(update={"product_id": ""})
    with pytest.raises(ValueError, match="without a product_id"):
        product_row("spar", product_nobarcode_id)


def test_parse_id_route_accepts_every_synthesized_code():
    # The contract, restated as a check: every synthesized code of every
    # registered chain with a web-safe charset matches the route's anchored
    # pattern `<chain>:\d[\d/]*` (parseId splits the URL at the last dash;
    # the ean half must match this pattern exactly).
    route_ean = re.compile(r"^[a-z0-9]+(?:[._][a-z0-9]+)*:\d[\d/]*$")
    for chain in _registered_chains():
        if chain in KNOWN_NON_WEB_CHAINS:
            continue
        code = synthesize_chain_code(chain, "3944/936")
        assert route_ean.match(code), f"{chain}: synthesized {code!r} would 404"
