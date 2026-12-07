"""Issue #511: chains.category contract tests (NN 101/2026 retail coverage).

The field-name contract lives on issue #491 (comments 7494686520 and
7494806867): column ``chains.category VARCHAR(20)``, NULL behaves as
grocery, 11 allowed values. These tests pin the mapping module against
the agreed domain, against the real crawler registry, and against the
schema file, so a drift in any of the three fails loud.

Run (from the repo root):
    uv run --frozen pytest tests/test_chain_categories.py -v
"""

from __future__ import annotations

from pathlib import Path

from crawler.crawl import CRAWLERS
from service.chain_categories import (
    CATEGORIES,
    CHAIN_CATEGORIES,
    get_chain_category,
)


def test_all_chain_categories_are_allowed_values():
    # (a) every value in CHAIN_CATEGORIES is in CATEGORIES
    unknown = set(CHAIN_CATEGORIES.values()) - CATEGORIES
    assert unknown == set(), f"categories outside CATEGORIES: {unknown}"


def test_every_crawler_chain_has_explicit_category():
    # (b) every CRAWLERS key has an explicit CHAIN_CATEGORIES entry
    missing = [code for code in CRAWLERS if code not in CHAIN_CATEGORIES]
    assert missing == [], f"CRAWLERS chains without category: {missing}"


def test_get_chain_category_known_planned_chain():
    # (c) planned electronics chain resolves to its agreed category
    assert get_chain_category("emmezeta") == "electronics_home"


def test_get_chain_category_unknown_chain_is_other():
    # (c) fail-closed default: unknown chains are "other", never grocery
    assert get_chain_category("NOPE") == "other"


def test_get_chain_category_lookup_is_case_insensitive():
    # (c) lookup is case- and whitespace-insensitive
    assert get_chain_category("  Emmezeta ") == "electronics_home"
    assert get_chain_category("DM") == "drugstore"


def test_psql_sql_has_additive_category_column():
    # (d) the schema file carries the additive, idempotent ALTER
    sql = (
        Path(__file__).resolve().parents[1] / "service" / "db" / "psql.sql"
    ).read_text()
    assert "ADD COLUMN IF NOT EXISTS category" in sql
