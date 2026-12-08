"""Offline tests for scripts/konzum_facts.py (cjena-crawler#178, PR #190).

No live DB and no network: the robots matcher is a pure function, and the
S2-2 ordering invariant is tested by monkeypatching the module's write_facts.
"""

import asyncio
import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "konzum_facts.py"
_spec = importlib.util.spec_from_file_location("konzum_facts", _SCRIPT)
assert _spec is not None and _spec.loader is not None
kf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(kf)


# ---------------------------------------------------------------------------
# S2-1: robots.txt Disallow matching must not fail open on a trailing slash.
# ---------------------------------------------------------------------------


def test_robots_trailing_slash_disallow_blocks():
    # The S2-1 regression: "Disallow: /web/products/" is a prefix of every
    # product page path, so it must block even though it is not a prefix of
    # the bare "/web/products" path.
    robots = "User-agent: *\nDisallow: /web/products/\n"
    assert kf.robots_blocks_products(robots) == ["/web/products/"]


def test_robots_exact_disallow_blocks():
    robots = "User-agent: *\nDisallow: /web/products\n"
    assert kf.robots_blocks_products(robots) == ["/web/products"]


def test_robots_prefix_without_slash_blocks():
    robots = "User-agent: *\nDisallow: /web\n"
    assert kf.robots_blocks_products(robots) == ["/web"]


def test_robots_unrelated_disallow_allows():
    robots = "User-agent: *\nDisallow: /checkout\nDisallow: /user\n"
    assert kf.robots_blocks_products(robots) == []


def test_robots_empty_disallow_allows():
    # An empty Disallow value allows everything (robots.txt spec).
    robots = "User-agent: *\nDisallow:\n"
    assert kf.robots_blocks_products(robots) == []


def test_robots_other_user_agent_group_ignored():
    # A Disallow under a different agent group does not apply to us.
    robots = "User-agent: Googlebot\nDisallow: /web/products/\n"
    assert kf.robots_blocks_products(robots) == []


def test_robots_live_konzum_file_allows():
    # The real robots.txt fetched during the run disallows only checkout/cart/
    # orders/user/account/api/password/newsletter/shopping/buying/favorites/
    # autonomna-trgovina; none of these is a prefix of /web/products.
    robots = (
        "User-agent: *\n"
        "Disallow: /checkout\nDisallow: /cart\nDisallow: /orders\n"
        "Disallow: /user\nDisallow: /account\nDisallow: /api\n"
        "Disallow: /password\nDisallow: /newsletter\n"
        "Disallow: /shopping_preferences\nDisallow: /buying_lists\n"
        "Disallow: /user_aliases\nDisallow: /favorites\n"
        "Disallow: /autonomna-trgovina\n"
    )
    assert kf.robots_blocks_products(robots) == []


# ---------------------------------------------------------------------------
# S2-2: progress records are written only AFTER the staging DB write succeeds.
# ---------------------------------------------------------------------------


def test_flush_batch_writes_progress_only_after_db_write(monkeypatch, tmp_path):
    # Falsification: if write_facts raises, the batch's progress records must
    # NOT be appended, so a re-run re-processes the URL instead of dropping
    # its facts. (Sync test using asyncio.run, matching the repo's style;
    # pytest-asyncio is not a dependency.)
    recs = [{"url": "https://www.konzum.hr/web/products/x", "status": "ok"}]

    async def boom(*args, **kwargs):
        raise RuntimeError("simulated DB failure")

    async def scenario_raise():
        monkeypatch.setattr(kf, "write_facts", boom)
        with pytest.raises(RuntimeError):
            await kf.flush_batch(
                tmp_path, "postgresql://staging", [{"ean": "1"}], [], recs
            )

    asyncio.run(scenario_raise())
    progress_file = tmp_path / "progress.jsonl"
    assert not progress_file.exists() or progress_file.read_text() == ""

    # Now a successful write must append the progress record.
    async def ok_write(*args, **kwargs):
        return None

    async def scenario_ok():
        monkeypatch.setattr(kf, "write_facts", ok_write)
        await kf.flush_batch(tmp_path, "postgresql://staging", [{"ean": "1"}], [], recs)

    asyncio.run(scenario_ok())
    assert progress_file.exists()
    assert "https://www.konzum.hr/web/products/x" in progress_file.read_text()


# ---------------------------------------------------------------------------
# EAN check-digit validation (match rule: EXACT valid EAN only).
# ---------------------------------------------------------------------------


def test_ean_check_digit():
    assert kf.ean_check_digit_ok("3838900802342")  # Active Zone Skyr
    assert not kf.ean_check_digit_ok("3838900802343")  # wrong check digit
    assert not kf.ean_check_digit_ok("abc")
    assert not kf.ean_check_digit_ok("123")  # too short
