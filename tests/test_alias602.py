"""POST /v2/basket-lines/ alias tests — cjena-hr #602 (demo blocker).

The web frontend's primary CTA posts ``POST /api/v2/basket-lines/?town=<slug>``
with body ``{lines}`` (web/components/PasteListPanel.tsx LIVE_URL); the API
only had ``POST /v2/basket/lines`` (body ``{town, lines}``), so the frontend
fell back to invented mock prices. The alias route must be behaviour-
identical to the canonical one: same handler, same response JSON, same
404/422 behaviour.

Offline by construction: the fake-DB harness is REUSED from
tests/test_basket_lines.py (``_make_client``), so both routes are exercised
against the same fakes and their outputs compared byte-for-byte.

Targeted tests only (per the #602 brief): alias-vs-canonical identity,
unknown town → same error shape, malformed body → 422 field errors. The
full suite is NOT re-run here.
"""

from __future__ import annotations

from decimal import Decimal

from test_basket_lines import _make_client


def _fixture(monkeypatch):
    """The happy-path fixture from test_basket_lines (two stores, milk line
    priced in store 1 only, bread missing everywhere)."""
    town = {
        "id": 1,
        "slug": "fakestown",
        "name": "Fakestown",
        "lat": 45.0,
        "lon": 18.0,
    }
    stores = [
        {
            "store_id": 1,
            "chain_code": "lidl",
            "store_code": "S1",
            "address": "Ulica 1",
            "lat": 45.0,
            "lon": 18.0,
        },
        {
            "store_id": 2,
            "chain_code": "spar",
            "store_code": "S2",
            "address": "Ulica 2",
            "lat": 45.1,
            "lon": 18.1,
        },
    ]
    products = [
        {"id": 10, "ean": "111", "name": None},
        {"id": 40, "ean": "444", "name": None},
    ]
    chain_products = [
        {
            "id": 100,
            "product_id": 10,
            "code": "c10",
            "name": "MLIJEKO 2,4 L",
            "unit": "L",
            "quantity": "2,4",
        },
        {
            "id": 400,
            "product_id": 40,
            "code": "c40",
            "name": "KRUH",
            "unit": "kg",
            "quantity": "0,5",
        },
    ]
    prices = {100: {1: Decimal("2.40")}}
    matches = {"mlijeko": [(10, 0.9)], "kruh": [(40, 0.8)]}
    return _make_client(
        monkeypatch, town, stores, products, chain_products, prices, matches
    )


def test_alias_returns_identical_json_to_canonical(monkeypatch):
    """Same body + same town → byte-identical response from both routes."""
    client = _fixture(monkeypatch)
    lines = [{"query": "mlijeko", "amount": 2}, {"query": "kruh"}]

    canonical = client.post(
        "/v2/basket/lines", json={"town": "fakestown", "lines": lines}
    )
    alias = client.post("/v2/basket-lines/?town=fakestown", json={"lines": lines})

    assert canonical.status_code == 200, canonical.text
    assert alias.status_code == 200, alias.text
    assert alias.json() == canonical.json()
    # sanity: the fixture really priced the milk line (not an empty answer)
    assert (
        canonical.json()["stores"][0]["lines"][0]["chosen"]["name"] == "MLIJEKO 2,4 L"
    )


def test_alias_accepts_frozen_contract_body_shape(monkeypatch):
    """A body that also carries ``town`` (the frozen contract shape) posts to
    the alias unchanged; the query parameter is the single source of truth."""
    client = _fixture(monkeypatch)
    lines = [{"query": "mlijeko"}]

    canonical = client.post(
        "/v2/basket/lines", json={"town": "fakestown", "lines": lines}
    )
    alias = client.post(
        "/v2/basket-lines/?town=fakestown",
        json={"town": "fakestown", "lines": lines},
    )
    assert canonical.status_code == 200
    assert alias.status_code == 200, alias.text
    assert alias.json() == canonical.json()
    assert alias.json()["town"] == "fakestown"


def test_alias_unknown_town_same_error_shape(monkeypatch):
    """Unknown town slug → 404 with the SAME detail the canonical route gives
    (the handler's 'Town <slug> not found'), not a different alias error."""
    client = _fixture(monkeypatch)
    lines = [{"query": "mlijeko"}]

    canonical = client.post(
        "/v2/basket/lines", json={"town": "nowhere", "lines": lines}
    )
    alias = client.post("/v2/basket-lines/?town=nowhere", json={"lines": lines})

    assert canonical.status_code == 404
    assert alias.status_code == 404
    assert alias.json() == canonical.json()
    assert alias.json()["detail"] == "Town 'nowhere' not found"


def test_alias_malformed_body_422_field_errors(monkeypatch):
    """Malformed lines → 422 with field-level errors, identical to the
    canonical route's."""
    client = _fixture(monkeypatch)

    canonical = client.post(
        "/v2/basket/lines",
        json={"town": "fakestown", "lines": [{"query": "mlijeko", "amount": "abc"}]},
    )
    alias = client.post(
        "/v2/basket-lines/?town=fakestown",
        json={"lines": [{"query": "mlijeko", "amount": "abc"}]},
    )
    assert canonical.status_code == 422
    assert alias.status_code == 422
    assert alias.json() == canonical.json()
    assert any(e["loc"] == ["lines", 0, "amount"] for e in alias.json()["detail"])

    # empty lines list → 422 (pydantic min_length), same as canonical
    r = client.post("/v2/basket-lines/?town=fakestown", json={"lines": []})
    assert r.status_code == 422

    # missing town query parameter → 422 (FastAPI query-required error)
    r = client.post("/v2/basket-lines/", json={"lines": [{"query": "mlijeko"}]})
    assert r.status_code == 422
    assert any(e["loc"] == ["query", "town"] for e in r.json()["detail"]), r.text
