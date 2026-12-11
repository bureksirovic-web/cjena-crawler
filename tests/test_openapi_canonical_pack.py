"""tests/test_openapi_canonical_pack.py — cjena-crawler#399 (RC3 contract).

Issue #270 (RC3-T2) and #285/PR #383 (RC3-T3a) added the canonical pack
fields to the runtime RESPONSES of the public offer routes, but the routes'
OpenAPI schema never declared them, so ``app.openapi()`` — and therefore
``docs/openapi.json`` + ``web/lib/api-schema.ts`` on contract regeneration —
contained ZERO ``canonical_pack`` / ``unit_price_min`` /
``pack_quantity_conflict`` / ``wholesale_case`` / ``raw_name`` keys. The web
could not feature-detect ``canonical_pack`` from the generated types
(design RC3-T5/T6 depend on it; hr#1332 RC3-T5a).

These tests assert, from ``app.openapi()`` alone (no DB, no request):

1. ``canonical_pack`` appears in BOTH the chain-row schema and the
   basket-item schema (>= 2 occurrences in the serialized document), as a
   NULLABLE object carrying pack_count / inner_quantity / unit_base /
   evidence — null when the canonical pack is untrusted (no measurable
   size), per ``CanonicalPack.trusted`` in service/pack_size.py.
2. The chain rows carry ``pack_quantity_conflict`` (bool),
   ``wholesale_case`` (bool) and ``raw_name`` (string) — declared where the
   responses carry them.
3. Basket items carry the parity fields ``unit_price_min`` (nullable
   number), ``unit`` (nullable string) and ``base_quantity`` (nullable
   number), per ``_pack_parity_fields`` in service/routers/v2.py.

Tests-first evidence for #399: against the un-annotated schema every
"declared" assertion below failed (the keys were absent entirely); the
proving command in the ticket
``python -c "...assert s.count('canonical_pack')>=2"`` failed with count 0.
"""

import json

import pytest

from service.main import app


@pytest.fixture(scope="module")
def spec() -> dict:
    return app.openapi()


def _json_types(schema: dict) -> set[str]:
    """The set of JSON types a schema allows, resolving anyOf/oneOf/type lists.

    The assertions pin SEMANTICS (which types a field may hold), not the
    spelling of nullability (anyOf vs. type list vs. nullable: true).
    """
    out: set[str] = set()
    t = schema.get("type")
    if isinstance(t, list):
        out.update(t)
    elif isinstance(t, str):
        out.add(t)
    for key in ("anyOf", "oneOf"):
        for branch in schema.get(key, []):
            out.update(_json_types(branch))
    if schema.get("nullable") is True:
        out.add("null")
    return out


def _response_properties(spec: dict, path: str) -> dict:
    return spec["paths"][path]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["properties"]


def _chain_row_properties(spec: dict) -> dict:
    """/v2/products/{ean}/ chains[] items — one chain row."""
    return _response_properties(spec, "/v2/products/{ean}/")["chains"]["items"][
        "properties"
    ]


def _search_chain_properties(spec: dict) -> dict:
    """/v2/search/ products[].chains[] items — one chain row."""
    return _response_properties(spec, "/v2/search/")["products"]["items"]["properties"][
        "chains"
    ]["items"]["properties"]


def _basket_item_properties(spec: dict) -> dict:
    """/v2/basket/ stores[].items[] items — one basket item."""
    return _response_properties(spec, "/v2/basket/")["stores"]["items"]["properties"][
        "items"
    ]["items"]["properties"]


def test_canonical_pack_occurs_at_least_twice_in_the_serialized_schema(spec):
    """Chain-row AND basket-item schemas must both declare canonical_pack.

    This is the ticket's proving condition (hr#1332 feature detection needs
    the field on both object shapes; the count >= 2 guards against a single
    stray declaration).
    """
    serialized = json.dumps(spec)
    assert serialized.count("canonical_pack") >= 2


def test_chain_row_schema_declares_canonical_pack_as_nullable_object(spec):
    chain = _chain_row_properties(spec)
    assert "canonical_pack" in chain, (
        "chain rows emit canonical_pack (service/routers/v2.py _aggregate_chains) "
        "but the route schema never declares it (#399)"
    )
    pack = chain["canonical_pack"]
    # Null when the canonical pack is untrusted (no measurable size):
    # CanonicalPack.trusted in service/pack_size.py — the schema must allow
    # null, not just object.
    assert {"object", "null"} <= _json_types(pack), pack
    object_branches = [
        branch
        for branch in ([pack] + pack.get("anyOf", []) + pack.get("oneOf", []))
        if branch.get("type") == "object"
    ]
    assert object_branches, f"canonical_pack must carry an object branch: {pack}"
    declared = object_branches[0].get("properties", {})
    # The record shape fixed by docs/contracts/pack-unit-price.md rule 1:
    # pack_count, inner_quantity, unit_base, evidence.
    assert {"pack_count", "inner_quantity", "unit_base", "evidence"} <= set(declared)
    assert "integer" in _json_types(declared["pack_count"])
    assert "number" in _json_types(declared["inner_quantity"])
    assert "string" in _json_types(declared["unit_base"])
    assert "string" in _json_types(declared["evidence"])


def test_chain_row_schema_declares_conflict_wholesale_and_raw_name(spec):
    """Chain rows emit these three (#270/#285); the schema must declare them."""
    chain = _chain_row_properties(spec)
    # pack_quantity_conflict = CanonicalPack.disagreement (bool).
    assert chain.get("pack_quantity_conflict", {}).get("type") == "boolean"
    # wholesale_case = CanonicalPack.wholesale_case (bool).
    assert chain.get("wholesale_case", {}).get("type") == "boolean"
    # raw_name = the listing's raw name (chain_products.name, NOT NULL string).
    assert chain.get("raw_name", {}).get("type") == "string"


def test_chain_row_schema_declares_unit_price_min_and_base_quantity(spec):
    """Chain rows emit unit_price_min/base_quantity (pack-unit-price contract)."""
    chain = _chain_row_properties(spec)
    assert {"number", "null"} <= _json_types(chain.get("unit_price_min", {}))
    assert {"number", "null"} <= _json_types(chain.get("base_quantity", {}))


def test_search_route_declares_the_same_chain_row_fields(spec):
    """/v2/search/ exposes the same chain rows as /v2/products/{ean}/."""
    search_chain = _search_chain_properties(spec)
    chain = _chain_row_properties(spec)
    for key in (
        "canonical_pack",
        "pack_quantity_conflict",
        "wholesale_case",
        "raw_name",
        "unit_price_min",
    ):
        assert key in search_chain, f"/v2/search/ chain rows must declare {key} (#399)"
        assert search_chain[key] == chain[key], (
            f"{key} declared differently on /v2/search/ vs /v2/products/{{ean}}/"
        )


def test_basket_item_schema_declares_canonical_pack_and_parity_fields(spec):
    """Basket items carry the #285 parity fields; the schema must declare them."""
    item = _basket_item_properties(spec)
    # canonical_pack — same nullable object shape as the chain rows.
    assert "canonical_pack" in item, (
        "basket items emit canonical_pack via _pack_parity_fields (#285) but "
        "the route schema never declares it (#399)"
    )
    assert {"object", "null"} <= _json_types(item["canonical_pack"])
    # unit_price_min — nullable number (min price per base unit).
    assert {"number", "null"} <= _json_types(item.get("unit_price_min", {}))
    # unit — nullable string (base unit, "L" legacy spelling included).
    assert {"string", "null"} <= _json_types(item.get("unit", {}))
    # base_quantity — nullable number (pack_count x inner_quantity in unit).
    assert {"number", "null"} <= _json_types(item.get("base_quantity", {}))


def test_the_three_offer_routes_declare_identical_item_objects(spec):
    """The repo's shared item-object design (pinned also by
    tests/test_town_offers_264.py::test_openapi_documents_offer_locations):
    chain rows and basket items are ONE object type across the three routes,
    so the canonical fields declared there reach every consumer identically.
    """
    assert _chain_row_properties(spec) == _search_chain_properties(spec)
    assert _chain_row_properties(spec) == _basket_item_properties(spec)
