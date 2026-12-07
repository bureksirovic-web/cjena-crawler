"""Generic-line basket comparison — cjena-hr #278 (split A, API half).

The owner ask (issue bureksirovic-web/cjena-hr#278, promoted 2026-12-07):
paste a whole shopping list ("mlijeko 2, kruh, jaja 10, ulje 1l, ...") and
get the best store per line, the cheapest single store, the two-store split
and the full ranking — without searching item by item.

Contract (FROZEN — issue #278 comment 7493017093, 2026-12-07 20:48 CET):

    POST /v2/basket/lines   {town, lines:[{query, amount?, unit?} | {ean, qty}]}

Response (per contract):

    {"town": ..., "stores": [{"store_id", "store_name", "chain", "total",
      "lines": [{"line", "query", "chosen": {ean, name, pack, unit_price} |
      null, "price", "missing"}]}], "ranking": [{"store_id", "total"}],
     "split": {"store_a", "store_b", "total", "saving"} | null,
     "ambiguous": [{"line", "query", "suggestions": [{ean, name}, ...] <= 3}]}

Rules implemented exactly as agreed (no redesign):

- Per store, per line the CHEAPEST product matching the query under the F3
  relevance guard is chosen; the line is never silently dropped — a store
  without a match carries ``missing: true`` and ``price: null``.
- The F3 relevance guard is the whitelist: candidates come from the SAME
  match query as ``GET /v2/search/`` (``_search_matched_product_ids``,
  trigram + literal-substring), then the guard's tiering key decides
  eligibility. ``_apply_town_relevance_tiering`` is documented as a post-sort
  that "reorders rows, never adds or drops them", so the whitelist uses its
  two filterable components as predicates:
  1. priced-in-town (``_payload_priced_in_town``'s tier-0 component) —
     structural here: lines are priced exclusively against town store ids,
     so a candidate with a town price row is in tier 0 by construction;
  2. accessory demotion (``_payload_accessory_demoted``) — marker-word names
     ("VRČ ZA MLIJEKO" for query "mlijeko") drop out;
  3. word containment — every folded query word must appear as a whole
     folded word in the candidate's display name. This is the contract's
     "mlijeko must not match čokolada s mlijekom or mliječni napitak":
     neither display name contains the word "mlijeko" ("mlijekom" and
     "mliječni" are different words), while "MLIJEKO 2,4 L" does.
- Amount comparison uses the #482 canonical pack (service/pack_size.py):
  each candidate's unit price comes from ``_evaluate_offer`` (EUR per base
  unit of the family: kg / l / kom), and the line price is
  ``unit_price × requested amount`` (amount defaults to 1).
- ``unit`` (optional) restricts candidates to that unit's family
  (kg/g → mass, l/ml → volume, kom → piece); an unknown unit token is a
  422 field error.
- ``ambiguous`` carries at most 3 suggestions per unpinned (query) line
  with at least 2 eligible candidates priced in the town, ordered by the
  search relevance order. EAN lines are pinned and never ambiguous.
- EAN lines bypass the relevance guard entirely (exact product, as today);
  unknown EANs are reported, not fatal.
- Malformed lines are 422 with field-level errors (loc/msg per line field);
  a line carries exactly one of ``query`` / ``ean``.
- ``split`` follows the F8 familiarity threshold (issue #147): the pair is
  offered only when it saves >= max(€2.00, 5 % of the best single-store
  total); otherwise ``null`` ("null when splitting doesn't save"). Completion
  claims (no single store can finish the list) are exempt, mirroring
  GET /v2/basket/plan/. Ranking carries COMPLETE stores only (the F7 rule
  of GET /v2/basket/: an incomplete store can never win the ranking), sorted
  by total asc — "same ordering semantics as /v2/basket today".

Read-only by construction: every query runs on the SELECT-only v2 pool via
``service.routers.v2._v2db()``; no import, no session, no auth (public
endpoint — owner ruling: fully usable signed out). Bounded: <= 50 lines,
<= 20 match candidates per line, split evaluated over at most 80 nearest
stores (the same bound as /v2/basket/plan/, #180).

All handler logic lives here; ``service/routers/v2.py`` carries only the
thin route. The v2 helpers are imported lazily (function level) because
v2.py imports this module at module level — the cycle is broken at call
time, and tests can monkeypatch ``service.routers.v2._v2db`` exactly as
the existing router tests do.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import math
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field

from common.barcodes import normalize_barcode
from service.chain_names import chain_display_name
from service.pack_size import (
    QuantityFamily,
    ProductOffer,
    _evaluate_offer,
    _normalise_unit,
)

# ---------------------------------------------------------------------------
# Bounds (each mirrors an existing bounded surface of the API)
# ---------------------------------------------------------------------------

#: Same bound as GET /v2/basket/ (MAX_BASKET_ITEMS).
MAX_LINES = 50
#: Same bound as /v2/basket/plan/ qty (MAX_BASKET_LINE_QTY).
MAX_LINE_QTY = 999
#: A requested amount is a positive number up to the same bound.
MAX_LINE_AMOUNT = Decimal(999)
#: Match candidates fetched per query line (the search endpoint's default page).
MAX_LINE_MATCHES = 20
#: At most 3 suggestions per ambiguous line (contract).
MAX_SUGGESTIONS = 3
#: Split evaluated over the nearest N stores — the /v2/basket/plan/ bound (#180).
MAX_SPLIT_STORES = 80
#: F8 familiarity threshold (issue #147): saving >= max(€2.00, 5 % of best single).
SPLIT_MIN_SAVING_EUR = Decimal("2.00")
SPLIT_MIN_SAVING_PCT = Decimal("0.05")

#: Family base-unit labels for the "pack" / "unit_price" display strings.
_FAMILY_LABEL = {
    QuantityFamily.MASS: "kg",
    QuantityFamily.VOLUME: "l",
    QuantityFamily.PIECE: "kom",
}

_PRICE_QUANT = Decimal("0.01")


# ---------------------------------------------------------------------------
# Request model + line validation (422 field-level errors)
# ---------------------------------------------------------------------------


class BasketLinesRequest(BaseModel):
    """POST /v2/basket/lines body (contract comment 7493017093).

    ``lines`` items are validated field-by-field in ``_validate_lines`` so
    every malformed line produces a 422 entry pointing at the exact field
    (``lines[i].amount`` etc.) — FastAPI's own 422 covers ``town``/``lines``
    (missing, wrong type, empty list).
    """

    town: str = Field(..., min_length=1, max_length=200)
    lines: list[dict[str, Any]] = Field(..., min_length=1)


@dataclass(frozen=True)
class QueryLine:
    index: int
    query: str
    amount: Decimal
    unit: str | None
    family: QuantityFamily | None  # None when no unit was given


@dataclass(frozen=True)
class EanLine:
    index: int
    ean: str
    qty: int


class LineValidationError(Exception):
    """Field-level 422 errors; ``errors`` is FastAPI's native detail shape."""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        self.errors = errors
        super().__init__("malformed lines")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _validate_lines(raw_lines: list[Any]) -> list[QueryLine | EanLine]:
    """Validate every line; raise LineValidationError with field-level errors.

    A line carries exactly one of ``query`` / ``ean``. ``amount`` / ``unit``
    are optional (amount defaults to 1); ``qty`` is optional (defaults to 1).
    Unknown extra keys in a line dict are ignored (additive tolerance);
    wrong-typed or out-of-range values are 422 entries.
    """
    errors: list[dict[str, Any]] = []
    parsed: list[QueryLine | EanLine] = []
    if len(raw_lines) > MAX_LINES:
        errors.append(
            {
                "loc": ["lines"],
                "msg": f"at most {MAX_LINES} lines (the GET /v2/basket/ bound)",
            }
        )
        raise LineValidationError(errors)

    for i, raw in enumerate(raw_lines):
        loc = ["lines", i]
        if not isinstance(raw, dict):
            errors.append({"loc": loc, "msg": "line must be an object"})
            continue
        has_query = "query" in raw
        has_ean = "ean" in raw
        if has_query and has_ean:
            errors.append(
                {"loc": loc, "msg": "line must carry exactly one of 'query' or 'ean'"}
            )
            continue
        if not has_query and not has_ean:
            errors.append(
                {"loc": loc, "msg": "line must carry one of 'query' or 'ean'"}
            )
            continue

        if has_ean:
            ean_raw = raw.get("ean")
            if not isinstance(ean_raw, str) or not ean_raw.strip():
                errors.append(
                    {"loc": [*loc, "ean"], "msg": "ean must be a non-empty string"}
                )
                continue
            ean = normalize_barcode(ean_raw.strip()) or ean_raw.strip()
            qty_raw = raw.get("qty", 1)
            if isinstance(qty_raw, bool) or not isinstance(qty_raw, int):
                errors.append(
                    {
                        "loc": [*loc, "qty"],
                        "msg": "qty must be an integer (optional, default 1)",
                    }
                )
                continue
            if not (1 <= qty_raw <= MAX_LINE_QTY):
                errors.append(
                    {
                        "loc": [*loc, "qty"],
                        "msg": f"qty must be between 1 and {MAX_LINE_QTY}",
                    }
                )
                continue
            parsed.append(EanLine(index=i, ean=ean, qty=qty_raw))
            continue

        # query line
        query = raw.get("query")
        if not isinstance(query, str) or not query.strip():
            errors.append(
                {"loc": [*loc, "query"], "msg": "query must be a non-empty string"}
            )
            continue
        query = query.strip()
        if len(query) > 200:
            errors.append(
                {"loc": [*loc, "query"], "msg": "query must be at most 200 characters"}
            )
            continue

        amount_raw = raw.get("amount", 1)
        if amount_raw is None:
            amount_raw = 1
        if not _is_number(amount_raw):
            errors.append(
                {
                    "loc": [*loc, "amount"],
                    "msg": "amount must be a number (optional, default 1)",
                }
            )
            continue
        amount = Decimal(str(amount_raw))
        if amount <= 0 or amount > MAX_LINE_AMOUNT:
            errors.append(
                {
                    "loc": [*loc, "amount"],
                    "msg": f"amount must be a positive number up to {MAX_LINE_AMOUNT}",
                }
            )
            continue

        unit_raw = raw.get("unit")
        family: QuantityFamily | None = None
        unit: str | None = None
        if unit_raw is not None:
            if not isinstance(unit_raw, str):
                errors.append(
                    {"loc": [*loc, "unit"], "msg": "unit must be a string (optional)"}
                )
                continue
            normalised = _normalise_unit(unit_raw)
            if normalised is None:
                errors.append(
                    {
                        "loc": [*loc, "unit"],
                        "msg": f"unknown unit {unit_raw!r} (expected kg/g, l/ml or kom)",
                    }
                )
                continue
            family, _multiplier = normalised
            unit = unit_raw.strip().lower()

        parsed.append(
            QueryLine(index=i, query=query, amount=amount, unit=unit, family=family)
        )

    if errors:
        raise LineValidationError(errors)
    return parsed


# ---------------------------------------------------------------------------
# Relevance whitelist — the F3 guard predicates (v2.py), applied per contract
# ---------------------------------------------------------------------------


def _fold(s: str) -> str:
    """Lower-case + strip diacritics — the F3 guard's folding
    (``v2._fold_diacritics``)."""
    decomposed = unicodedata.normalize("NFD", s)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).lower()


def _passes_word_whitelist(display_name: str, query: str) -> bool:
    """Contract example guard: every folded query word must appear as a whole
    folded word in the candidate display name.

    "mlijeko" -> "ČOKOLADA S MLIJEKOM" fails ("mlijekom" != "mlijeko");
    "mlijeko" -> "MLIJEČNI NAPITAK" fails; "mlijeko" -> "MLIJEKO 2,4 L" passes.
    """
    query_words = set(_fold(query).split())
    name_words = set(_fold(display_name).split())
    return query_words <= name_words


def _passes_accessory_guard(display_name: str, query: str) -> bool:
    """The accessory-demotion predicate of the F3 guard
    (``v2._payload_accessory_demoted``): marker-word names ("VRČ ZA MLIJEKO")
    drop out of the whitelist; marker words contained in the query itself are
    exempt (#218)."""
    from service.routers import v2 as v2mod

    return not v2mod._payload_accessory_demoted({"name": display_name}, query)


# ---------------------------------------------------------------------------
# Formatting helpers (contract display strings)
# ---------------------------------------------------------------------------


def _fmt_decimal(value: Decimal, places: int) -> str:
    """Croatian decimal comma formatting ("1,43")."""
    q = Decimal(1).scaleb(-places)
    return f"{value.quantize(q, rounding=ROUND_HALF_UP):f}".replace(".", ",")


def _fmt_unit_price(unit_price: Decimal, family: QuantityFamily) -> str:
    return f"{_fmt_decimal(unit_price, 2)} €/{_FAMILY_LABEL[family]}"


def _fmt_pack(base_quantity: Decimal, family: QuantityFamily) -> str:
    """Pack display in the family's base unit ("2,4 l", "0,5 kg", "10 kom");
    trailing zeros trimmed."""
    text = _fmt_decimal(base_quantity, 3).rstrip("0").rstrip(",")
    return f"{text} {_FAMILY_LABEL[family]}"


# ---------------------------------------------------------------------------
# Store / price plumbing (reuses the v2 router helpers — read-only pool)
# ---------------------------------------------------------------------------


async def _resolve_stores(town_slug: str) -> list[dict[str, Any]]:
    """The town's stores, deduped by store_id — the same store_town query as
    GET /v2/basket/ (plus lat/lon for the split cap, as /v2/basket/plan/)."""
    from service.routers import v2 as v2mod

    rows = await v2mod._v2db().fetch(
        """
        SELECT s.id AS store_id, c.code AS chain_code, s.code AS store_code,
               COALESCE(s.address, st.address) AS address,
               COALESCE(st.lat, s.lat) AS lat, COALESCE(st.lon, s.lon) AS lon
        FROM cjena.store_town st
        JOIN public.chains c ON c.code = st.chain_code
        JOIN public.stores s ON s.chain_id = c.id AND s.code = st.store_code
        WHERE st.town_slug = $1
        ORDER BY c.code, s.code
        """,
        town_slug,
    )
    seen: dict[int, dict[str, Any]] = {}
    for r in rows:
        d = dict(r)
        seen.setdefault(d["store_id"], d)
    return list(seen.values())


def _display_name(product_id: int, cp_rows: list[dict[str, Any]]) -> str | None:
    """Deterministic display name: the minimum of the product's non-null
    chain_products names (the #218 finding-2 rule, as _build_products_response)."""
    names = [r["name"] for r in cp_rows if r["product_id"] == product_id and r["name"]]
    return min(names) if names else None


# ---------------------------------------------------------------------------
# Per-line candidate evaluation
# ---------------------------------------------------------------------------


@dataclass
class _Candidate:
    """One eligible (product, price row) observation at one store."""

    store_id: int
    product_id: int
    ean: str | None
    name: str
    cp_id: int
    eff_price: Decimal
    unit_price: Decimal
    family: QuantityFamily
    pack_base: Decimal  # pack size in the family's base unit (implied)


def _evaluate_candidate(
    row: dict[str, Any],
    cp_by_id: dict[int, dict[str, Any]],
    product_by_id: dict[int, dict[str, Any]],
    display_by_product: dict[int, str | None],
    family_filter: QuantityFamily | None,
) -> _Candidate | None:
    """Unit-price a price row through the #482 canonical pack machinery
    (``pack_size._evaluate_offer``); None when the row cannot be priced per
    unit or falls outside the line's family."""
    cp = cp_by_id.get(row["chain_product_id"])
    if cp is None:
        return None
    product = product_by_id.get(cp["product_id"])
    if product is None:
        return None
    eff = row.get("eff_price")
    if eff is None:
        return None
    offer = ProductOffer(
        product_id=cp["product_id"],
        code=cp.get("code"),
        chain=None,
        name=display_by_product.get(cp["product_id"]),
        price=Decimal(str(eff)),
        quantity=cp.get("quantity"),
        unit=cp.get("unit"),
    )
    unit_price, family, _reason = _evaluate_offer(offer)
    if unit_price is None or family is None:
        return None
    if family_filter is not None and family != family_filter:
        return None
    # Pack size in base units implied by the canonical unit price
    # (eff / unit_price); the displayed unit_price and pack stay consistent.
    pack_base = (Decimal(str(eff)) / unit_price).quantize(Decimal("0.001"))
    return _Candidate(
        store_id=row["store_id"],
        product_id=cp["product_id"],
        ean=product.get("ean"),
        name=display_by_product.get(cp["product_id"]) or "",
        cp_id=cp["id"],
        eff_price=Decimal(str(eff)),
        unit_price=unit_price,
        family=family,
        pack_base=pack_base,
    )


async def _query_line_candidates(
    line: QueryLine,
    store_ids: list[int],
    today: dt.date,
) -> tuple[list[_Candidate], list[dict[str, Any]]]:
    """Eligible candidates for one query line + its suggestion entries.

    Match set = the F3 search match (``_search_matched_product_ids``), then
    the whitelist predicates (word containment + accessory guard). Prices are
    scoped to the town's stores only. Suggestions: up to MAX_SUGGESTIONS
    distinct eligible products priced in the town, in search relevance order.
    """
    from service.routers import v2 as v2mod

    if not store_ids:
        return [], []
    db = v2mod._v2db()
    matched = await v2mod._search_matched_product_ids(
        line.query, MAX_LINE_MATCHES, None, True
    )
    if not matched:
        return [], []
    product_rows = await db.fetch(
        "SELECT id, ean, brand, name, quantity, unit FROM public.products "
        "WHERE id = ANY($1::int[])",
        [pid for pid, _ in matched],
    )
    product_by_id = {r["id"]: dict(r) for r in product_rows}
    cp_rows = await db.fetch(
        """
        SELECT id, chain_id, product_id, code, name, brand, category, unit, quantity
        FROM public.chain_products
        WHERE product_id = ANY($1::int[])
        """,
        [pid for pid, _ in matched],
    )
    cp_rows = [dict(r) for r in cp_rows]
    display_by_product = {pid: _display_name(pid, cp_rows) for pid in product_by_id}

    # Whitelist: word containment + accessory guard (the filterable components
    # of the F3 tiering key; tier-0 "priced in town" is structural — prices
    # below are scoped to town stores).
    eligible_ids: set[int] = set()
    for pid in product_by_id:
        name = display_by_product.get(pid)
        if not name:
            continue
        if _passes_word_whitelist(name, line.query) and _passes_accessory_guard(
            name, line.query
        ):
            eligible_ids.add(pid)
    if not eligible_ids:
        return [], []
    cp_ids = [r["id"] for r in cp_rows if r["product_id"] in eligible_ids]
    if not cp_ids:
        return [], []
    price_rows = await v2mod._latest_prices(cp_ids, today, store_ids)
    cp_by_id = {r["id"]: r for r in cp_rows}
    candidates = [
        cand
        for cand in (
            _evaluate_candidate(
                row, cp_by_id, product_by_id, display_by_product, line.family
            )
            for row in price_rows
        )
        if cand is not None
    ]

    # Suggestions: distinct eligible products priced in the town, capped at
    # MAX_SUGGESTIONS, in search relevance order (the match order).
    priced_products = {c.product_id for c in candidates}
    suggestions: list[dict[str, Any]] = []
    for pid, _score in matched:  # relevance order preserved
        if pid in priced_products and len(suggestions) < MAX_SUGGESTIONS:
            name = display_by_product.get(pid)
            if name:
                suggestions.append({"ean": product_by_id[pid].get("ean"), "name": name})
    return candidates, suggestions


async def _ean_line_prices(
    line: EanLine,
    store_ids: list[int],
    today: dt.date,
) -> tuple[dict[int, dict[str, Any]], bool]:
    """Per-store price for one exact EAN line (bypasses the relevance guard).

    Returns ({store_id: {"chosen": payload|None, "price": float|None}},
    product_found). The chosen price row is the deterministic cheapest per
    (store, ean) (``_cheapest_price_rows``, cjena-crawler#36), priced at
    eff × qty.
    """
    from service.routers import v2 as v2mod

    out: dict[int, dict[str, Any]] = {
        sid: {"chosen": None, "price": None} for sid in store_ids
    }
    if not store_ids:
        return out, False
    db = v2mod._v2db()
    prod_rows = await db.fetch(
        "SELECT id, ean, brand, name, quantity, unit FROM public.products "
        "WHERE ean = ANY($1::text[])",
        [line.ean],
    )
    if not prod_rows:
        return out, False
    product = dict(prod_rows[0])
    cp_rows = await db.fetch(
        """
        SELECT id, chain_id, product_id, code, name, brand, category, unit, quantity
        FROM public.chain_products
        WHERE product_id = ANY($1::int[])
        """,
        [product["id"]],
    )
    cp_rows = [dict(r) for r in cp_rows]
    if not cp_rows:
        return out, True
    price_rows = await v2mod._latest_prices(
        [r["id"] for r in cp_rows], today, store_ids
    )
    ean_by_cp = {r["id"]: product["ean"] for r in cp_rows}
    index = v2mod._cheapest_price_rows(price_rows, ean_by_cp)
    display = _display_name(product["id"], cp_rows) or product.get("name")
    for (store_id, ean), row in index.items():
        if ean != line.ean:
            continue
        eff = row.get("eff_price")
        if eff is None:
            continue
        cp = next(r for r in cp_rows if r["id"] == row["chain_product_id"])
        offer = ProductOffer(
            product_id=product["id"],
            code=cp.get("code"),
            chain=None,
            name=display,
            price=Decimal(str(eff)),
            quantity=cp.get("quantity"),
            unit=cp.get("unit"),
        )
        unit_price, family, _reason = _evaluate_offer(offer)
        price = (Decimal(str(eff)) * line.qty).quantize(
            _PRICE_QUANT, rounding=ROUND_HALF_UP
        )
        out[store_id] = {
            "chosen": {
                "ean": product["ean"],
                "name": display,
                "pack": _fmt_pack(
                    (Decimal(str(eff)) / unit_price).quantize(Decimal("0.001")), family
                )
                if unit_price is not None and family is not None
                else None,
                "unit_price": _fmt_unit_price(unit_price, family)
                if unit_price is not None and family is not None
                else None,
            },
            "price": float(price),
        }
    return out, True


# ---------------------------------------------------------------------------
# Split (F8) + ranking
# ---------------------------------------------------------------------------


def _split_store_pool(
    stores: list[dict[str, Any]], town: dict[str, Any]
) -> list[dict[str, Any]]:
    """Stores eligible for the split evaluation: the nearest MAX_SPLIT_STORES
    stores to the town centre (deterministic: distance, then store_id; the
    #180 bound), or all stores when the town has fewer."""
    if len(stores) <= MAX_SPLIT_STORES:
        return stores
    t_lat, t_lon = town.get("lat"), town.get("lon")

    def _dist(s: dict[str, Any]) -> float:
        if (
            t_lat is None
            or t_lon is None
            or s.get("lat") is None
            or s.get("lon") is None
        ):
            return math.inf
        return math.hypot(
            float(s["lat"]) - float(t_lat), float(s["lon"]) - float(t_lon)
        )

    return sorted(stores, key=lambda s: (_dist(s), s["store_id"]))[:MAX_SPLIT_STORES]


def _compute_split(
    stores: list[dict[str, Any]],
    town: dict[str, Any],
    prices_by_store: dict[int, dict[int, float]],
    line_count: int,
    best_single_total: float | None,
) -> dict[str, Any] | None:
    """Two-store split with the F8 familiarity threshold (#147).

    ``prices_by_store[store_id][line_index]`` — only priced lines present.
    A pair is eligible when, together, it prices EVERY line; its total is the
    sum of per-line minima. The pair is recommended (returned) only when it
    saves >= max(€2.00, 5 % of the best single-store total); when no single
    store completes the list the completion claim is exempt (mirrors
    /v2/basket/plan/) and the cheapest covering pair is returned with
    ``saving: null``. Otherwise None ("null when splitting doesn't save").
    """
    pool = _split_store_pool(stores, town)
    ids = [s["store_id"] for s in pool]
    best_pair: tuple[float, int, int] | None = None
    for a_i, a in enumerate(ids):
        pa = prices_by_store.get(a, {})
        for b in ids[a_i + 1 :]:
            pb = prices_by_store.get(b, {})
            total = 0.0
            covered = True
            for li in range(line_count):
                va, vb = pa.get(li), pb.get(li)
                if va is None:
                    if vb is None:
                        covered = False
                        break
                    total += vb
                elif vb is None:
                    total += va
                else:
                    total += min(va, vb)
            if not covered:
                continue
            total_f = float(
                Decimal(str(total)).quantize(_PRICE_QUANT, rounding=ROUND_HALF_UP)
            )
            key = (total_f, a, b)
            if best_pair is None or key < best_pair:
                best_pair = key
    if best_pair is None:
        return None
    total_f, a, b = best_pair
    if best_single_total is None:
        return {
            "store_a": min(a, b),
            "store_b": max(a, b),
            "total": total_f,
            "saving": None,
        }
    single = Decimal(str(best_single_total))
    saving = single - Decimal(str(total_f))
    threshold = max(SPLIT_MIN_SAVING_EUR, single * SPLIT_MIN_SAVING_PCT)
    if saving < threshold:
        return None
    return {
        "store_a": min(a, b),
        "store_b": max(a, b),
        "total": total_f,
        "saving": float(saving.quantize(_PRICE_QUANT, rounding=ROUND_HALF_UP)),
    }


# ---------------------------------------------------------------------------
# The handler
# ---------------------------------------------------------------------------


async def basket_lines_response(town: str, lines: list[Any]) -> dict[str, Any]:
    """Build the full POST /v2/basket/lines response (contract comment
    7493017093). Raises HTTPException 404 (unknown town) / 422 (malformed
    lines)."""
    from service.routers import v2 as v2mod

    try:
        parsed = _validate_lines(lines)
    except LineValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors) from exc

    town_row = await v2mod._resolve_town(town)
    if town_row is None:
        raise HTTPException(status_code=404, detail=f"Town '{town}' not found")

    stores = await _resolve_stores(town)
    store_ids = [s["store_id"] for s in stores]
    today = dt.date.today()

    query_lines = [ql for ql in parsed if isinstance(ql, QueryLine)]
    ean_lines = [el for el in parsed if isinstance(el, EanLine)]

    # Query lines: match + whitelist + price, each line independently (the
    # pool serialises beyond its size; wall time stays ~one search round).
    query_results = await asyncio.gather(
        *(_query_line_candidates(ql, store_ids, today) for ql in query_lines)
    )
    candidates_by_line: dict[int, list[_Candidate]] = {}
    suggestions_by_line: dict[int, list[dict[str, Any]]] = {}
    for line, (cands, suggs) in zip(query_lines, query_results):
        candidates_by_line[line.index] = cands
        suggestions_by_line[line.index] = suggs

    ean_results = await asyncio.gather(
        *(_ean_line_prices(el, store_ids, today) for el in ean_lines)
    )
    ean_by_line: dict[int, dict[int, dict[str, Any]]] = {}
    unknown_eans: list[str] = []
    for line, (res, found) in zip(ean_lines, ean_results):
        ean_by_line[line.index] = res
        if not found:
            unknown_eans.append(line.ean)

    # Per-store line payloads + totals (F7: incomplete stores never rank).
    stores_out: list[dict[str, Any]] = []
    prices_by_store: dict[int, dict[int, float]] = {}
    for store in stores:
        sid = store["store_id"]
        line_payloads: list[dict[str, Any]] = []
        store_prices: dict[int, float] = {}
        for line in parsed:
            payload_line: dict[str, Any] = {"line": line.index}
            if isinstance(line, QueryLine):
                payload_line["query"] = line.query
                payload_line["ean"] = None
                payload_line["amount"] = float(line.amount)
                payload_line["unit"] = line.unit
                best: _Candidate | None = None
                for cand in candidates_by_line.get(line.index, []):
                    if cand.store_id != sid:
                        continue
                    key = (cand.unit_price, cand.eff_price, cand.product_id, cand.cp_id)
                    if best is None or key < (
                        best.unit_price,
                        best.eff_price,
                        best.product_id,
                        best.cp_id,
                    ):
                        best = cand
                if best is None:
                    payload_line.update(
                        {"chosen": None, "price": None, "missing": True}
                    )
                else:
                    price = (best.unit_price * line.amount).quantize(
                        _PRICE_QUANT, rounding=ROUND_HALF_UP
                    )
                    store_prices[line.index] = float(price)
                    payload_line.update(
                        {
                            "chosen": {
                                "ean": best.ean,
                                "name": best.name,
                                "pack": _fmt_pack(best.pack_base, best.family),
                                "unit_price": _fmt_unit_price(
                                    best.unit_price, best.family
                                ),
                            },
                            "price": float(price),
                            "missing": False,
                        }
                    )
            else:  # EanLine
                payload_line["query"] = None
                payload_line["ean"] = line.ean
                payload_line["amount"] = float(line.qty)
                payload_line["unit"] = None
                hit = ean_by_line.get(line.index, {}).get(sid)
                if hit is None or hit["chosen"] is None or hit["price"] is None:
                    payload_line.update(
                        {"chosen": None, "price": None, "missing": True}
                    )
                else:
                    store_prices[line.index] = hit["price"]
                    payload_line.update(
                        {
                            "chosen": hit["chosen"],
                            "price": hit["price"],
                            "missing": False,
                        }
                    )
            line_payloads.append(payload_line)

        complete = all(not lp["missing"] for lp in line_payloads)
        total = (
            float(
                sum(
                    (Decimal(str(p)) for p in store_prices.values()), Decimal("0")
                ).quantize(_PRICE_QUANT, rounding=ROUND_HALF_UP)
            )
            if complete
            else None
        )
        prices_by_store[sid] = store_prices
        chain_name = chain_display_name(store["chain_code"])
        stores_out.append(
            {
                "store_id": sid,
                # Contract example ("SPIN Đakovo"): chain display name + town
                # name (stores carry no name column).
                "store_name": f"{chain_name} {town_row['name']}",
                "store_code": store.get("store_code"),
                "address": store.get("address"),
                "chain": store["chain_code"],
                "chain_name": chain_name,
                "complete": complete,
                "missing_count": sum(1 for lp in line_payloads if lp["missing"]),
                "total": total,
                "lines": line_payloads,
            }
        )

    # Ranking: COMPLETE stores only, total asc (the GET /v2/basket/ F7 rule).
    ranking = [
        {"store_id": s["store_id"], "total": s["total"]}
        for s in sorted(
            (s for s in stores_out if s["complete"]),
            key=lambda s: (s["total"], s["store_id"]),
        )
    ]
    best_single_total = ranking[0]["total"] if ranking else None

    split = _compute_split(
        stores_out, town_row, prices_by_store, len(parsed), best_single_total
    )

    ambiguous = [
        {
            "line": line.index,
            "query": line.query,
            "suggestions": suggestions_by_line[line.index],
        }
        for line in query_lines
        if len(suggestions_by_line.get(line.index, [])) >= 2
    ]

    return {
        "town": town,
        "town_name": town_row["name"],
        "as_of": today.isoformat(),
        "stores": stores_out,
        "ranking": ranking,
        "split": split,
        "ambiguous": ambiguous,
        "unknown_eans": unknown_eans,
        "rule": (
            "Per store per line: the cheapest product matching the query under "
            "the F3 relevance guard (search match set + accessory demotion + "
            "whole-word containment; 'mlijeko' never matches 'čokolada s "
            "mlijekom'). Price = canonical unit_price (€/kg|l|kom, #482 pack "
            "module) × requested amount. A line is never dropped: missing "
            "stores carry missing:true. Ranking = complete stores only, total "
            "asc (F7). Split = F8 familiarity threshold (#147): offered only "
            "when it saves >= max(€2.00, 5 % of the best single total), else "
            "null. Ambiguous: <=3 suggestions per unpinned line with >=2 "
            "eligible candidates."
        ),
    }
