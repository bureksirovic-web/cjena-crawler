"""Registry completeness tests (cjena-crawler#632, registry lane).

The crawler registry has three parts that must stay in sync:

1. ``crawler.crawl.CRAWLERS`` — the crawl registry. Every price-list adapter
   under ``crawler/store/`` must be registered here, or its code is dead
   weight (never crawled; issue #632).
2. ``service.chain_categories.CHAIN_CATEGORIES`` — every registered chain
   needs an explicit category (NN 101/2026 grocery-search exclusion).
3. ``service.chain_names.CHAIN_DISPLAY_NAMES`` — every registered chain
   needs a display name, or the UI shows its raw code.

Adapter discovery is AST-based so it needs no imports and cannot trigger
network access: a module is an adapter when it defines a class with a
string ``CHAIN`` attribute. Non-adapter modules (base, cities, models,
output, utils) are excluded by name.
"""

import ast
from pathlib import Path

from crawler.crawl import CRAWLERS
from service.chain_categories import CATEGORIES, CHAIN_CATEGORIES
from service.chain_names import CHAIN_DISPLAY_NAMES

STORE_DIR = Path(__file__).resolve().parents[1] / "crawler" / "store"

# Modules in crawler/store/ that are not price-list adapters.
NON_ADAPTER_MODULES = {"__init__", "base", "cities", "models", "output", "utils"}

# The adapters merged 2026-12-07/08 that #632 and the board follow-ups
# asked the registry lane to register (PRs #80, #82, #85, #87, #89, #90).
MERGED_TONIGHT = {
    "bauhaus",  # #85
    "tokic",  # #80
    "emmezeta",  # #82
    "skolska_knjiga",  # #87
    "hocu_knjigu",  # #90
    "intersport",  # #89
}


def _adapter_chain_codes() -> set[str]:
    """Chain codes defined by ``CHAIN = "..."`` in crawler/store/*.py."""
    codes: set[str] = set()
    for path in sorted(STORE_DIR.glob("*.py")):
        if path.stem in NON_ADAPTER_MODULES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for stmt in node.body:
                if not isinstance(stmt, ast.Assign):
                    continue
                targets = {t.id for t in stmt.targets if isinstance(t, ast.Name)}
                if "CHAIN" not in targets:
                    continue
                if isinstance(stmt.value, ast.Constant) and isinstance(
                    stmt.value.value, str
                ):
                    codes.add(stmt.value.value)
    return codes


def test_no_adapter_file_is_unregistered():
    unregistered = sorted(_adapter_chain_codes() - set(CRAWLERS))
    assert unregistered == [], f"adapter files missing from CRAWLERS: {unregistered}"


def test_no_crawler_entry_without_adapter_file():
    # The reverse direction: every CRAWLERS key comes from a real adapter.
    ghost = sorted(set(CRAWLERS) - _adapter_chain_codes())
    assert ghost == [], f"CRAWLERS keys with no adapter file: {ghost}"


def test_merged_tonight_adapters_are_registered():
    missing = sorted(MERGED_TONIGHT - set(CRAWLERS))
    assert missing == [], f"adapters merged tonight not in CRAWLERS: {missing}"


def test_every_crawler_chain_has_category():
    missing = [code for code in CRAWLERS if code not in CHAIN_CATEGORIES]
    assert missing == [], f"CRAWLERS chains without category: {missing}"


def test_every_crawler_chain_has_display_name():
    missing = [code for code in CRAWLERS if code not in CHAIN_DISPLAY_NAMES]
    assert missing == [], f"CRAWLERS chains without display name: {missing}"


def test_registered_categories_are_allowed_values():
    bad = {code: cat for code, cat in CHAIN_CATEGORIES.items() if cat not in CATEGORIES}
    assert bad == {}, f"chain categories outside CATEGORIES: {bad}"


def test_crawler_key_matches_adapter_chain_attribute():
    # CRAWLERS keys are the adapters' own CHAIN attributes, not typos.
    mismatched = {
        code: cls.CHAIN for code, cls in CRAWLERS.items() if cls.CHAIN != code
    }
    assert mismatched == {}, (
        f"CHAIN attribute disagrees with registry key: {mismatched}"
    )
