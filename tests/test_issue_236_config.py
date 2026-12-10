"""Regression coverage for Luna FIX round 5 on crawler PR #236:
Settings._positive_float must reject NaN and the infinities.

``value <= 0`` does not catch them (``NaN <= 0`` and ``inf <= 0`` are both
False), so a NaN ``V2_LOOKUP_CACHE_TTL_SECONDS`` would never expire a cache
entry — unauthenticated /v2 callers could then hold stale town/store
mappings indefinitely.
"""

import pytest


@pytest.mark.parametrize(
    "bad",
    ["nan", "-nan", "inf", "-inf", "+inf", "1e400", "0", "-1", "-0.5"],
)
def test_settings_reject_non_finite_or_non_positive_ttl(monkeypatch, bad):
    from service.config import Settings

    monkeypatch.setenv("V2_LOOKUP_CACHE_TTL_SECONDS", bad)
    with pytest.raises(ValueError):
        Settings()


def test_settings_accept_finite_positive_ttl(monkeypatch):
    from service.config import Settings

    monkeypatch.setenv("V2_LOOKUP_CACHE_TTL_SECONDS", "12.5")
    assert Settings().v2_lookup_cache_ttl_seconds == 12.5
