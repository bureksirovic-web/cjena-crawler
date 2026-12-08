"""Drift guard for ops/repair_boso_mojibake.py (cjena-hr#875).

The one-time stored-row repair script must never carry a second copy of the
cp1252-misread mapping: its SQL ``translate()`` pairs and its WHERE character
class are derived from ``crawler.store.boso.CP1252_MISREAD`` (the single
source of truth merged in crawler PR #157). These tests pin that derivation
so a future edit to the map — or to the script — that drifts apart fails
offline, before a live window. Text-level only: no database, no network.
"""

import importlib.util
import os

import pytest

from crawler.store.boso import CP1252_MISREAD, repair_cp1252_misread

SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "ops",
    "repair_boso_mojibake.py",
)


@pytest.fixture(scope="module")
def ops_script():
    spec = importlib.util.spec_from_file_location("repair_boso_mojibake", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_sql_translate_pairs_match_the_function_map(ops_script):
    assert ops_script.SQL_FROM == "".join(CP1252_MISREAD.keys())
    assert ops_script.SQL_TO == "".join(CP1252_MISREAD.values())
    assert len(ops_script.SQL_FROM) == len(CP1252_MISREAD)
    assert len(ops_script.SQL_TO) == len(CP1252_MISREAD)


def test_where_class_matches_the_function_map(ops_script):
    # The predicate that scopes the UPDATE must select exactly the characters
    # the mapping rewrites — no more (foreign è would be caught needlessly)
    # and no fewer (a misread character would survive the repair).
    assert ops_script.MOJIBAKE_CLASS == "[" + "".join(CP1252_MISREAD.keys()) + "]"


def test_backup_table_is_the_runbook_table(ops_script):
    assert ops_script.BACKUP_TABLE == "cjena.chain_products_name_pre875"


def test_script_repair_sample_matches_the_function(ops_script):
    # The dry-run's in-memory repair is the function itself; the issue's
    # verbatim example must round-trip through the script's own code path.
    assert repair_cp1252_misread("ŠEÆER KRIST 1 kg VIRO") == "ŠEĆER KRIST 1 kg VIRO"
    assert ops_script.repair_cp1252_misread is repair_cp1252_misread
