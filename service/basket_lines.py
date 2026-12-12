"""Read-only generic and exact grocery basket comparison.

The canonical route and the query-parameter alias share this handler. Generic
lines compare the checkout cost of whole packs. Exact EAN lines charge the
retailer's pack price times the pack count.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import math
import re
from dataclasses import dataclass, replace
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from typing import Any

from asyncpg import QueryCanceledError
from fastapi import HTTPException
from pydantic import BaseModel, Field

from common.barcodes import normalize_barcode
from service.chain_names import chain_display_name
from service.listing_queries import fold_name as _fold
from service.listing_queries import listing_rules
from service.pack_size import (
    QuantityFamily,
    _normalise_unit,
    _parse_quantity,
    canonicalise_pack,
    is_missing_or_fallback_unit_price,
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
#: Match candidates fetched per query line (per retailer).
MAX_LINE_MATCHES = 48
#: At most 3 suggestions per ambiguous line (contract).
MAX_SUGGESTIONS = 3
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
    multiplier: Decimal = Decimal(1)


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
        if not amount.is_finite() or amount <= 0 or amount > MAX_LINE_AMOUNT:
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
        multiplier = Decimal(1)
        if unit_raw is not None:
            if not isinstance(unit_raw, str):
                errors.append(
                    {"loc": [*loc, "unit"], "msg": "unit must be a string (optional)"}
                )
                continue
            normalised = _normalise_unit(unit_raw)
            unit = unit_raw.strip().lower()
            if normalised is None and unit != "pak":
                errors.append(
                    {
                        "loc": [*loc, "unit"],
                        "msg": f"unknown unit {unit_raw!r} (expected kg/g, l/ml, kom or pak)",
                    }
                )
                continue
            if normalised is not None:
                family, multiplier = normalised

        parsed.append(QueryLine(i, query, amount, unit, family, multiplier))

    if errors:
        raise LineValidationError(errors)
    return parsed


# ---------------------------------------------------------------------------
# Relevance whitelist — the F3 guard predicates (v2.py), applied per contract
# ---------------------------------------------------------------------------


# Common price-list abbreviations that name the same grocery item.
_QUERY_NAMES = {
    "toaletni papir": (
        "toaletni papir",
        "toalet papir",
        "toal papir",
        "wc papir",
        "papir wc",
        "papir toaletni",
        "t p",
        "tp",
    ),
    "deterdzent": ("deterdzent", "detergent", "det"),
    # Boso's milk listings abbreviate the word to "mlije" (cjena-hr#1142,
    # regression #1235): "MLIJE DUKAT 1 l TRAJ.2,8% PET" must answer a
    # "mlijeko" basket line.
    "mlijeko": ("mlijeko", "mlije"),
    # A1-BUCKETS#3 (crawler#309): bucket synonyms — the qualifier tokens
    # (fat percentage, flour type, egg size) are protected: an alternate's
    # whole-word set must be a subset of the listing name's words.
    "mlijeko 2,8": (
        "mlijeko 2,8",
        "trajno mlijeko 2,8",
        "mlijeko uht 2,8",
        "mlijeko 2.8",
    ),
    "brasno t-550": (
        "brasno t 550",
        "brasno tip 550",
        "brasno glatko 550",
    ),
    "jaja m": (
        "jaja m",
        "jaja vel m",
        "jaja velicina m",
    ),
}
# The generic term "za" is exempt only in these product-use phrases.
_DETERGENT_USES = re.compile(r"\bza (?:rublje|pranje|posude|sude)\b")
_STAPLE_EXCLUSIONS = {
    "mlijeko": "djecje dojencad mlijecni cokolada coksa sapun med prahu",
    "jaja": "deko dekor naljepnice rezac boja set ukras kalup gastro vreca vreci vrecici cokoladna cokoladno kinder cm",
    "ulje": "motorno motor transmisiono etericno masazno",
    "toaletni papir": "vl vlazni vlazne maramice",
    "kava": "salica bijela napitak",
    "secer": "gastro vanilin vanilija rum",
    "pelene": "tetra visekratne",
}
# Croatian inflections cannot be enumerated word-for-word: "VLAŽANI" slipped
# past the exact list above and wet wipes won as cheapest for "toaletni
# papir" (cjena-hr#1502 defect 2, issue #353). A stem prefix matches every
# inflected form ("vlaz*" = vlažan/vlažna/vlažno/vlažni/vlažne/vlažani ...;
# note the stem is "vlaz", not "vlazn" — "vlazani" inflects before the -n).
# Stems are per-term: they demote only inside this guard, never on the
# search side, and never for other queries.
_STEM_EXCLUSIONS = {
    "toaletni papir": ("vlaz",),
}
# These staples have a natural dimension even when a quantity has no unit.
_STAPLE_FAMILIES = {
    "mlijeko": QuantityFamily.VOLUME,
    "ulje": QuantityFamily.VOLUME,
    "jaja": QuantityFamily.PIECE,
    "toaletni papir": QuantityFamily.PIECE,
    "pelene": QuantityFamily.PIECE,
    "kava": QuantityFamily.MASS,
    "brasno": QuantityFamily.MASS,
    "kruh": QuantityFamily.MASS,
    "secer": QuantityFamily.MASS,
}


# Typical retail packs when the list does not specify a quantity.
_RETAIL_PACKS = {
    "kruh": (Decimal("0.25"), Decimal("1.5")),
    "brasno": (Decimal("0.5"), Decimal(2)),
    "kava": (Decimal("0.1"), Decimal(1)),
    "toaletni papir": (Decimal(4), Decimal(32)),
    "pelene": (Decimal(10), Decimal(100)),
    "deterdzent": (Decimal("0.25"), Decimal(5)),
}


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", _fold(text))


# A1-BUCKETS#3 (crawler#309): retail names write percentages with a decimal
# comma ("2,8") and some listings use a dot ("2.8"). Punctuation splitting
# turns both into the tokens {"2", "8"}, so set-subset matching would let
# "MLIJEKO 8,2% 1L" pass a "mlijeko 2,8" line (the digits reorder). Fix:
# normalise the comma to a dot ("2,8" -> "2.8") and keep a digit-dot-digit
# as ONE token, so "2,8" and "2.8" are the protected token "2.8", distinct
# from "8.2" (digits reorder), "3.2" and a bare "28" (fix round: stripping
# the separator instead would collapse "28" onto "2,8" — over-match).
# Non-digit dots stay separators as before ("T.P." -> {"t", "p"}), so the
# existing abbreviations keep matching. Scope: the whitelist predicate only
# — _words keeps its punctuation-splitting tokenization, because the DB-side
# anchor patterns it feeds must still match the raw "2,8" inside listing
# names.
_DECIMAL_COMMA = re.compile(r"(?<=\d),(?=\d)")
_WHITELIST_WORD = re.compile(r"\d+\.\d+|[^\W_]+")


def _whitelist_words(text: str) -> list[str]:
    return _WHITELIST_WORD.findall(_DECIMAL_COMMA.sub(".", _fold(text)))


def _query_names(query: str) -> tuple[str, ...]:
    return _QUERY_NAMES.get(_fold(query), (query,))


def _passes_word_whitelist(display_name: str, query: str) -> bool:
    name_words = set(_whitelist_words(display_name))
    return any(
        (words := set(_whitelist_words(name))) and words <= name_words
        for name in _query_names(query)
    )


def _passes_accessory_guard(display_name: str, query: str) -> bool:
    from service.routers import v2 as v2mod

    folded = _fold(display_name)
    term = _fold(query)
    if term == "deterdzent":
        folded = _DETERGENT_USES.sub("", folded)
    exclusions = _STAPLE_EXCLUSIONS.get(term, "").split()
    name_words = _words(folded)
    if set(name_words).intersection(exclusions):
        return False
    if any(
        word.startswith(stem)
        for stem in _STEM_EXCLUSIONS.get(term, ())
        for word in name_words
    ):
        return False
    return not v2mod._payload_accessory_demoted({"name": folded}, query)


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


async def _resolve_stores(
    town_slug: str, town: dict[str, Any], radius_km: float | None
) -> list[dict[str, Any]]:
    """The town's stores, deduped by store_id — the same store_town query as
    GET /v2/basket/ (plus lat/lon for the split cap, as /v2/basket/plan/)."""
    from service.routers import v2 as v2mod

    if radius_km is not None:
        lat, lon = town.get("lat"), town.get("lon")
        if lat is None or lon is None:
            raise HTTPException(status_code=422, detail="Town has no coordinates")
        rows = await v2mod._v2db().fetch(
            """
            SELECT s.id AS store_id, c.id AS chain_id, c.code AS chain_code,
                   s.code AS store_code, s.address, s.lat, s.lon, s.city,
                   earth_distance(s.earth_point, ll_to_earth($2, $3)) AS distance_m
            FROM public.stores s
            JOIN public.chains c ON c.id = s.chain_id
            WHERE s.earth_point IS NOT NULL
              AND s.earth_point && earth_box(ll_to_earth($2, $3), $1)
              AND earth_distance(s.earth_point, ll_to_earth($2, $3)) <= $1
            ORDER BY c.code, s.code
            """,
            radius_km * 1000,
            float(lat),
            float(lon),
        )
        return [dict(row) for row in rows]

    rows = await v2mod._v2db().fetch(
        f"""
        WITH scope AS ({v2mod._TOWN_SETTLEMENTS_BY_SLUG})
        SELECT s.id AS store_id, c.id AS chain_id, c.code AS chain_code,
               s.code AS store_code,
               COALESCE(s.address, st.address) AS address, settlement.name AS city,
               COALESCE(st.lat, s.lat) AS lat, COALESCE(st.lon, s.lon) AS lon
        FROM cjena.store_town st
        JOIN cjena.towns settlement ON settlement.slug = st.town_slug
        JOIN public.chains c ON c.code = st.chain_code
        JOIN public.stores s ON s.chain_id = c.id AND s.code = st.store_code
        WHERE st.town_slug IN (SELECT slug FROM scope)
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


def _requested_family(line: QueryLine) -> QuantityFamily | None:
    # Shorthand such as "jaja 10" counts eggs. Other unitless lines
    # (and explicit "pak" lines) count retail packs.
    if line.unit is None and _fold(line.query) == "jaja":
        return QuantityFamily.PIECE
    return line.family


def _pack_count(line: QueryLine, candidate: _Candidate) -> int:
    amount = line.amount * line.multiplier
    if _requested_family(line) is not None:
        amount /= candidate.pack_base
    return math.ceil(amount)


@lru_cache(maxsize=4096)
def _pack(
    name: str,
    quantity: str | None,
    unit: str | None,
    chain_code: str | None,
    unit_price_missing_or_fallback: bool,
):
    return canonicalise_pack(
        name,
        quantity,
        unit,
        chain_code=chain_code,
        unit_price_missing_or_fallback=unit_price_missing_or_fallback,
    )


def _offer_pack(
    name: str, cp: dict[str, Any], row: dict[str, Any], chain_code: str | None
) -> tuple[QuantityFamily, Decimal] | None:
    canonical = _pack(
        name,
        cp.get("quantity"),
        cp.get("unit"),
        chain_code,
        chain_code == "pivac" and is_missing_or_fallback_unit_price(row),
    )
    if canonical.family is not None and canonical.size is not None:
        return canonical.family, canonical.size
    from service.routers import v2 as v2mod

    quantity = _parse_quantity(cp.get("quantity") or "")
    unit = _normalise_unit(cp.get("unit"))
    # Some retailers publish a one-unit reference quantity alongside a
    # per-piece sales unit (Stridon milk: 1 L / kom). Use the existing
    # cross-unit evidence check before trusting an exactly implied pack size.
    if unit is not None and unit[0] is QuantityFamily.PIECE:
        basis = v2mod._unit_price_base_unit(
            [row], {cp["id"]: cp}, cp.get("quantity"), "kom"
        )
        if basis is not None:
            family = v2mod._PUBLISHED_FAMILY[basis]
            price = Decimal(str(row["eff_price"]))
            rate = Decimal(str(row["unit_price"]))
            implied = price / rate
            size = implied.quantize(Decimal("0.001"))
            if size > 0 and size * rate == price:
                return family, size
    if quantity is None or unit is None:
        return None
    value, suffix = quantity
    family, scale = _normalise_unit(suffix) or unit
    size = value * scale
    if size <= 0 or (family is QuantityFamily.PIECE and size % 1):
        return None
    return family, size


def _evaluate_candidate(
    row: dict[str, Any],
    cp_by_id: dict[int, dict[str, Any]],
    product_by_id: dict[int, dict[str, Any]],
    family_filter: QuantityFamily | None,
    chain_code: str | None,
) -> _Candidate | None:
    """Price a matched retailer listing in its canonical pack dimension."""
    cp = cp_by_id.get(row["chain_product_id"])
    if cp is None:
        return None
    product = product_by_id.get(cp["product_id"])
    if product is None:
        return None
    eff = row.get("eff_price")
    if eff is None:
        return None
    price = Decimal(str(eff))
    if price <= 0:
        return None
    name = cp["name"]
    pack = _offer_pack(name, cp, row, chain_code)
    if pack is None:
        return None
    family, pack_base = pack
    if pack_base <= 0:
        return None
    if family is QuantityFamily.PIECE and pack_base > 1:
        quantity = _parse_quantity(cp.get("quantity") or "")
        if quantity and Decimal(0) < quantity[0] < Decimal(1):
            # Retailers publish both piece and multipack prices under pack-
            # sized names. A fractional quantity does not prove a pack price.
            return None
    if family_filter is not None and family != family_filter:
        return None
    unit_price = price / pack_base
    return _Candidate(
        store_id=row["store_id"],
        product_id=cp["product_id"],
        ean=product.get("ean"),
        name=name,
        cp_id=cp["id"],
        eff_price=price,
        unit_price=unit_price,
        family=family,
        pack_base=pack_base,
    )


async def _query_line_candidates(
    line: QueryLine,
    store_ids: list[int],
    chain_ids: list[int],
    today: dt.date,
    chain_by_store: dict[int, str],
) -> tuple[dict[int, _Candidate], list[dict[str, Any]]]:
    from service.routers import v2 as v2mod

    rules = listing_rules(line.query, basket=True)
    # Use an indexed name anchor, then check the retailer's own description.
    anchors = []
    matches_all = []
    if rules.required_name:
        required = rules.required_name.replace(r"\b", r"\y")
        anchors.append(rf"\y{rules.anchor}\y" if rules.anchor else required)
        matches_all.append(required)
    else:
        for name in _query_names(line.query):
            words = _words(name)
            anchor = max(words, key=len, default="")
            if len(anchor) < 3:
                continue
            anchors.append(r"\m" + anchor + r"\M")
            matches_all.append(
                "^" + "".join(r"(?=.*\m" + word + r"\M)" for word in words)
            )
    if not store_ids or not anchors:
        return {}, []
    db = v2mod._v2db()
    matched = await v2mod._search_matched_product_ids(
        line.query,
        MAX_LINE_MATCHES,
        chain_ids,
        False,
        store_ids=store_ids,
        price_date=today,
        basket_patterns=("|".join(anchors), "|".join(matches_all)),
    )
    fuzzy_only = not matched
    if fuzzy_only:
        if rules.required_name:
            return {}, []
        # Relaxed text and fuzzy matches are suggestions only.
        matched = await v2mod._search_matched_product_ids(
            line.query, 12, chain_ids, False, store_ids=store_ids, price_date=today
        )
        if not matched:
            matched = await v2mod._search_matched_product_ids(
                line.query, 12, chain_ids, True, store_ids=store_ids, price_date=today
            )
        if not matched:
            return {}, []

    ids = [pid for pid, _ in matched]
    product_rows = await db.fetch(
        "SELECT id, ean FROM public.products WHERE id = ANY($1::int[])", ids
    )
    product_by_id = {r["id"]: dict(r) for r in product_rows}
    cp_rows = await db.fetch(
        """
        SELECT id, product_id, code, name, category, unit, quantity
        FROM public.chain_products
        WHERE product_id = ANY($1::int[])
          AND ($2::int[] IS NULL OR chain_id = ANY($2::int[]))
        """,
        ids,
        chain_ids,
    )
    cp_by_id = {
        row["id"]: dict(row)
        for row in cp_rows
        if row["name"]
        and rules.accepts(row["name"], row.get("category"))
        and (
            rules.required_name
            or fuzzy_only
            or _passes_word_whitelist(row["name"], line.query)
        )
        and _passes_accessory_guard(row["name"], line.query)
    }
    price_rows = await v2mod._latest_prices(list(cp_by_id), today, store_ids)
    staple_family = (
        QuantityFamily.VOLUME
        if rules.anchor
        else _STAPLE_FAMILIES.get(_fold(line.query))
    )
    requested_family = _requested_family(line)
    family = requested_family or staple_family
    groups: dict[tuple[Any, ...], tuple[_Candidate | None, list[tuple[int, int]]]] = {}
    for ordinal, row in enumerate(price_rows):
        store_id = row["store_id"]
        chain = chain_by_store.get(store_id)
        if fuzzy_only:
            key = (ordinal,)
        else:
            quote = (
                row.get("eff_price"),
                row.get("regular_price"),
                row.get("special_price"),
                row.get("unit_price"),
            )
            # Preserve the input types and precision used by pack inference.
            key = (
                row["chain_product_id"],
                chain,
                *((type(value), str(value)) for value in quote),
            )
        if key not in groups:
            groups[key] = (
                _evaluate_candidate(row, cp_by_id, product_by_id, family, chain),
                [],
            )
        candidate, occurrences = groups[key]
        if candidate is not None:
            occurrences.append((ordinal, store_id))
    comparable = [
        (cand, occurrences) for cand, occurrences in groups.values() if cand is not None
    ]
    if not comparable:
        return {}, []
    scores = dict(matched)
    head_ranks = {
        cp_id: rules.head_rank(cp["name"], cp.get("category"))
        for cp_id, cp in cp_by_id.items()
    }
    if requested_family is None:
        bounds = _RETAIL_PACKS.get(_fold(line.query))
        if bounds is not None:
            comparable = [
                (cand, occurrences)
                for cand, occurrences in comparable
                if bounds[0] <= cand.pack_base <= bounds[1]
            ]
    if family is None and comparable:
        coverage: dict[QuantityFamily, set[int]] = {}
        for cand, occurrences in comparable:
            coverage.setdefault(cand.family, set()).update(
                store_id for _, store_id in occurrences
            )
        family = max(
            comparable,
            key=lambda group: (
                len(coverage[group[0].family]),
                -head_ranks[group[0].cp_id],
                scores[group[0].product_id],
                -group[0].cp_id,
            ),
        )[0].family
    priced = [
        (cand, occurrences, _pack_count(line, cand))
        for cand, occurrences in comparable
        if cand.family == family
    ]
    best: dict[int, _Candidate] = {}
    if not fuzzy_only:
        winners: dict[
            int, tuple[tuple[int, Decimal, Decimal, int], int, _Candidate]
        ] = {}
        for cand, occurrences, count in priced:
            rank = (
                head_ranks[cand.cp_id],
                count * cand.eff_price,
                cand.unit_price,
                cand.cp_id,
            )
            for ordinal, store_id in occurrences:
                incumbent = winners.get(store_id)
                # The original stable sort breaks equal ranks by input order,
                # even when rows for different quote groups were interleaved.
                if incumbent is None or (rank, ordinal) < incumbent[:2]:
                    winners[store_id] = (rank, ordinal, cand)
        for store_id, (_, _, cand) in sorted(
            winners.items(), key=lambda item: item[1][:2]
        ):
            best[store_id] = (
                cand if cand.store_id == store_id else replace(cand, store_id=store_id)
            )
    suggestions: dict[str, dict[str, Any]] = {}
    for cand, _, count in sorted(
        priced,
        key=lambda group: (
            head_ranks[group[0].cp_id],
            -scores[group[0].product_id],
            group[0].cp_id,
        ),
    ):
        if cand.ean and cand.ean not in suggestions:
            suggestions[cand.ean] = {
                "ean": cand.ean,
                "name": cand.name,
                "pack": _fmt_pack(cand.pack_base, cand.family),
                "pack_quantity": float(cand.pack_base),
                "pack_count": count,
                "unit": _FAMILY_LABEL[cand.family],
            }
            if len(suggestions) == MAX_SUGGESTIONS:
                break
    return best, list(suggestions.values())


async def _ean_line_prices(
    line: EanLine,
    store_ids: list[int],
    today: dt.date,
    chain_by_store: dict[int, str],
) -> tuple[dict[int, dict[str, Any]], bool, dict[str, list[int]]]:
    """Per-store price for one exact EAN line (bypasses the relevance guard).

    Returns ({store_id: {"chosen": payload|None, "price": float|None}},
    product_found, listings). ``listings`` maps the line's EAN to its
    chain_product ids so the caller can run the nearby fallback
    (``_nearby_prices_for_missing``, cjena-crawler#275) without re-querying
    the catalog. The chosen price row is the deterministic cheapest per
    (store, ean) (``_cheapest_price_rows``, cjena-crawler#36), priced at
    eff × qty.
    """
    from service.routers import v2 as v2mod

    out: dict[int, dict[str, Any]] = {
        sid: {"chosen": None, "price": None} for sid in store_ids
    }
    if not store_ids:
        return out, False, {}
    db = v2mod._v2db()
    prod_rows = await db.fetch(
        "SELECT id, ean, brand, name, quantity, unit FROM public.products "
        "WHERE ean = ANY($1::text[])",
        [line.ean],
    )
    if not prod_rows:
        return out, False, {}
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
        # Listing required for the nearby lookup (PR #362 finding 1): the
        # fallback keys on chain_product listing ids (v2._nearby_prices_for_
        # missing matches ``listing.id = ANY(...)``) and prices hang off
        # listings via chain_product_id, so a catalog product with zero
        # listings has zero offers anywhere — nearby included. product_found
        # stays True (the EAN is known, never an unknown_ean); the empty id
        # list flows into the fallback input and yields no nearby. Pinned by
        # tests/test_basket_lines.py::test_ean_with_a_catalog_product_but_no_
        # listings_stays_missing_without_nearby.
        return out, True, {}
    listings = {line.ean: [r["id"] for r in cp_rows]}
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
        name = cp.get("name") or display or ean
        pack = _offer_pack(name, cp, row, chain_by_store.get(store_id))
        eff_price = Decimal(str(eff))
        price = (eff_price * line.qty).quantize(_PRICE_QUANT, rounding=ROUND_HALF_UP)
        out[store_id] = {
            "chosen": {
                "ean": product["ean"],
                "name": name,
                "pack": _fmt_pack(pack[1], pack[0]) if pack else None,
                "price": float(eff_price),
                "unit_price": _fmt_unit_price(eff_price / pack[1], pack[0])
                if pack
                else None,
            },
            "price": float(price),
        }

    return out, True, listings


async def _nearby_line_prices(
    town_slug: str,
    stores: list[dict[str, Any]],
    listings_by_ean: dict[str, list[int]],
    today: dt.date,
) -> dict[str, dict[str, Any]]:
    """Nearest ≤20 km offer for EAN lines no in-scope store priced (#275).

    Astra B5 override: the nearby store is NOT added to the list's store
    set — this is a per-line suggestion, priced by the caller as
    eff × qty. Reuses ``v2._TownOfferScope`` and
    ``v2._nearby_prices_for_missing`` (same candidate scan, radius and
    200-store ceiling as the product/search/basket routes).

    Returns {ean: {"eff_price": float, "chain": str, "store_code": str,
    "town_name": str|None, "distance_km": float|None}}.
    """
    from service.routers import v2 as v2mod

    town = await v2mod._resolve_town_with_mapping(town_slug)
    if town is None:
        return {}
    # The list's own stores define the scope that nearby candidates must
    # stay outside of; no chain filter applies to a shopping list.
    scope = v2mod._TownOfferScope(
        town, {s["store_id"]: s for s in stores if "store_id" in s}, None
    )
    key_by_listing = {
        cp_id: ean for ean, cp_ids in listings_by_ean.items() for cp_id in cp_ids
    }
    if not key_by_listing:
        return {}
    # `latest` is empty on purpose: every EAN in listings_by_ean was
    # resolved as having no in-scope price, so nothing is priced yet.
    nearby_rows = await v2mod._nearby_prices_for_missing(
        scope, key_by_listing, [], today, False
    )
    nearby_stores = await scope.nearby_stores()
    out: dict[str, dict[str, Any]] = {}
    for row in nearby_rows:
        ean = key_by_listing[row["chain_product_id"]]
        if ean in out or row.get("eff_price") is None:
            continue
        store = nearby_stores.get(row["store_id"]) or scope.stores.get(row["store_id"])
        if store is None:
            continue
        meters = store.get("distance_m")
        out[ean] = {
            "eff_price": float(row["eff_price"]),
            "chain": store.get("chain_code"),
            "store_code": store.get("store_code"),
            "town_name": store.get("town_name"),
            "distance_km": round(float(meters) / 1000, 2)
            if meters is not None
            else None,
        }
    return out


# ---------------------------------------------------------------------------
# Split (F8) + ranking
# ---------------------------------------------------------------------------


def _compute_split(
    prices_by_store: dict[int, dict[int, float]],
    line_count: int,
    best_single_total: float | None,
) -> dict[str, Any] | None:
    """Find the cheapest covering pair and apply the existing F8 threshold."""
    # Different branches with the same prices and missing lines yield the
    # same split, so only the lowest store ID in each group can win.
    unavailable = math.inf
    unique: dict[tuple[float, ...], tuple[int, int]] = {}
    for store_id, prices in sorted(prices_by_store.items()):
        if not prices:
            continue
        vector = tuple(
            round(prices[i] * 100) if i in prices else unavailable
            for i in range(line_count)
        )
        coverage = sum(1 << i for i in prices)
        unique.setdefault(vector, (store_id, coverage))

    full_coverage = (1 << line_count) - 1
    options = list(unique.items())
    best_pair: tuple[float, int, int] | None = None
    for i, (left, (a, cover_a)) in enumerate(options):
        for right, (b, cover_b) in options[i + 1 :]:
            if (cover_a | cover_b) != full_coverage:
                continue
            cents = sum(min(x, y) for x, y in zip(left, right))
            key = (cents, a, b)
            if best_pair is None or key < best_pair:
                best_pair = key

    if best_pair is None:
        return None
    cents, a, b = best_pair
    total_f = cents / 100
    if best_single_total is None:
        return {"store_a": a, "store_b": b, "total": total_f, "saving": None}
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


async def basket_lines_response(
    town: str, lines: list[Any], radius_km: float | None = None
) -> dict[str, Any]:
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

    stores = await _resolve_stores(town, town_row, radius_km)
    store_ids = [s["store_id"] for s in stores]
    chain_by_store = {s["store_id"]: s["chain_code"] for s in stores}
    chain_ids = sorted({s["chain_id"] for s in stores if "chain_id" in s})
    today = dt.date.today()

    query_lines = [ql for ql in parsed if isinstance(ql, QueryLine)]
    ean_lines = [el for el in parsed if isinstance(el, EanLine)]

    # Repeated entries still get their own output line. Share their reads and
    # leave room in the pool for concurrent requests to other endpoints.
    slots = asyncio.Semaphore(4)
    query_keys = [(line.query, line.amount, line.unit) for line in query_lines]
    ean_keys = [(line.ean, line.qty) for line in ean_lines]

    async def query_result(line: QueryLine):
        async with slots:
            return await _query_line_candidates(
                line, store_ids, chain_ids, today, chain_by_store
            )

    async def ean_result(line: EanLine):
        async with slots:
            return await _ean_line_prices(line, store_ids, today, chain_by_store)

    try:
        # TaskGroup cancels pending reads if one statement times out.
        async with asyncio.TaskGroup() as group:
            query_tasks = {
                key: group.create_task(query_result(line))
                for key, line in dict(zip(query_keys, query_lines)).items()
            }
            ean_tasks = {
                key: group.create_task(ean_result(line))
                for key, line in dict(zip(ean_keys, ean_lines)).items()
            }
    except ExceptionGroup as exc:
        if exc.split(QueryCanceledError)[1] is None:
            raise HTTPException(
                status_code=503, detail="Basket comparison timed out"
            ) from exc
        raise

    candidates_by_line: dict[int, dict[int, _Candidate]] = {}
    suggestions_by_line: dict[int, list[dict[str, Any]]] = {}
    for line, key in zip(query_lines, query_keys):
        candidates_by_line[line.index], suggestions_by_line[line.index] = query_tasks[
            key
        ].result()

    ean_by_line: dict[int, dict[int, dict[str, Any]]] = {}
    unknown_eans: list[str] = []
    # cjena-crawler#275: EAN lines with no in-scope price get a per-line
    # `nearby` suggestion (Astra B5: the nearby store is NOT added to the
    # list's store set; store set, totals and ranking stay unchanged).
    unresolved_listings: dict[str, list[int]] = {}
    # Per-LINE membership of the fallback input (PR #362 round-2 finding 1):
    # the lookup is keyed by EAN and shared by duplicate lines, but EVERY
    # unresolved line index is recorded so each one serializes the offer
    # independently below — a shared lookup must never collapse duplicate
    # lines into a single suggestion.
    unresolved_line_indexes: set[int] = set()
    for line, key in zip(ean_lines, ean_keys):
        result, found, listings = ean_tasks[key].result()
        ean_by_line[line.index] = result
        if not found:
            unknown_eans.append(line.ean)
        elif result and all(hit["chosen"] is None for hit in result.values()):
            # Every unresolved EAN enters the fallback input — including a
            # known product with no catalog listings, whose empty id list is
            # the honest "nothing to scan" answer (PR #362 finding 1; the
            # requirement is documented at the ``not cp_rows`` branch above).
            unresolved_line_indexes.add(line.index)
            unresolved_listings.setdefault(line.ean, listings.get(line.ean, []))

    nearby_offers: dict[str, dict[str, Any]] = {}
    if unresolved_listings:
        nearby_offers = await _nearby_line_prices(
            town, stores, unresolved_listings, today
        )

    # Dedicated per-line response structure (PR #362 round-2 finding 2;
    # Astra B5: a separate `nearby` object per unresolved line). One entry
    # per unresolved EAN line, addressed by its line index — including
    # duplicate lines of the same EAN, each serialized independently and
    # priced at its own qty (round-2 finding 1). This list is the canonical
    # carrier, so a client rendering one line per store can never miss a
    # suggestion; the per-cell `nearby` mirror below is a convenience
    # duplicate for inline rendering.
    nearby_suggestions: list[dict[str, Any]] = []
    for line in ean_lines:
        if line.index not in unresolved_line_indexes:
            continue
        offer = nearby_offers.get(line.ean)
        if offer is None:
            continue
        nearby_suggestions.append(
            {
                "line": line.index,
                "ean": line.ean,
                "chain": offer["chain"],
                "store_code": offer["store_code"],
                "town_name": offer["town_name"],
                "distance_km": offer["distance_km"],
                "price": float(
                    (Decimal(str(offer["eff_price"])) * line.qty).quantize(
                        _PRICE_QUANT, rounding=ROUND_HALF_UP
                    )
                ),
                "offer_scope": "nearby",
            }
        )

    # Per-store line payloads + totals (F7: incomplete stores never rank).
    stores_out: list[dict[str, Any]] = []
    prices_by_store: dict[int, dict[int, float]] = {}
    # nearby is a per-LINE suggestion (Astra B5), so it is serialized once
    # per line — on the first unresolved cell in store order — instead of
    # being duplicated into every unresolved store cell (PR #362 finding 2).
    nearby_attached: set[int] = set()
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
                best = candidates_by_line[line.index].get(sid)
                if best is None:
                    payload_line.update(
                        {"chosen": None, "price": None, "missing": True}
                    )
                else:
                    pack_count = _pack_count(line, best)
                    price = (best.eff_price * pack_count).quantize(
                        _PRICE_QUANT, rounding=ROUND_HALF_UP
                    )
                    store_prices[line.index] = float(price)
                    payload_line["unit"] = line.unit or (
                        "kom" if _requested_family(line) is not None else "pak"
                    )
                    payload_line["pack_count"] = pack_count
                    payload_line.update(
                        {
                            "chosen": {
                                "ean": best.ean,
                                "name": best.name,
                                "pack": _fmt_pack(best.pack_base, best.family),
                                "price": float(best.eff_price),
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
                payload_line["pack_count"] = line.qty
                payload_line["unit"] = None
                hit = ean_by_line.get(line.index, {}).get(sid)
                if hit is None or hit["chosen"] is None or hit["price"] is None:
                    payload_line.update(
                        {"chosen": None, "price": None, "missing": True}
                    )
                    # cjena-crawler#275: unresolved EAN lines carry the
                    # separate `nearby` suggestion (Astra B5). It never
                    # enters `price`/`missing`/totals — the store set is
                    # unchanged. Once per line (PR #362 finding 2): only the
                    # first unresolved cell in store order carries it. This
                    # is the cell MIRROR of the canonical per-line structure
                    # ``nearby_suggestions`` (PR #362 round-2 finding 2);
                    # duplicate lines of the same EAN each keep their own
                    # mirror, priced at their own qty (round-2 finding 1).
                    offer = nearby_offers.get(line.ean)
                    if offer is not None and line.index not in nearby_attached:
                        nearby_attached.add(line.index)
                        payload_line["nearby"] = {
                            "chain": offer["chain"],
                            "store_code": offer["store_code"],
                            "town_name": offer["town_name"],
                            "distance_km": offer["distance_km"],
                            "price": float(
                                (Decimal(str(offer["eff_price"])) * line.qty).quantize(
                                    _PRICE_QUANT, rounding=ROUND_HALF_UP
                                )
                            ),
                            "offer_scope": "nearby",
                        }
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
                "store_name": f"{chain_name} {store.get('city') or town_row['name']}",
                "distance_m": store.get("distance_m"),
                "store_code": store.get("store_code"),
                "address": store.get("address"),
                "chain": store["chain_code"],
                "chain_name": chain_name,
                "complete": complete,
                "missing_count": sum(1 for lp in line_payloads if lp["missing"]),
                "missing": [lp["line"] for lp in line_payloads if lp["missing"]],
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

    split = _compute_split(prices_by_store, len(parsed), best_single_total)

    ambiguous = [
        {
            "line": line.index,
            "query": line.query,
            "suggestions": suggestions_by_line[line.index],
        }
        for line in query_lines
        if len(suggestions_by_line[line.index]) >= 2
        or not candidates_by_line[line.index]
    ]

    return {
        "town": town,
        "town_name": town_row["name"],
        "radius_km": radius_km,
        "as_of": today.isoformat(),
        "stores": stores_out,
        "ranking": ranking,
        "split": split,
        "ambiguous": ambiguous,
        "nearby_suggestions": nearby_suggestions,
        "unknown_eans": unknown_eans,
        "rule": (
            "Per store per line: the cheapest product matching the query under "
            "the F3 relevance guard (search match set + accessory demotion + "
            "whole-word containment; 'mlijeko' never matches 'čokolada s "
            "mlijekom'). Price = pack price × whole packs required. Requests "
            "by weight, volume or piece round up to cover the amount. Unitless "
            "requests count packs, except 'jaja', which counts eggs. Missing "
            "stores carry missing:true. Ranking = complete stores only, total "
            "asc (F7). Split = F8 familiarity threshold (#147): offered only "
            "when it saves >= max(€2.00, 5 % of the best single total), else "
            "null. Ambiguous and unknown queries carry up to three "
            "suggestions. Exact EAN lines with no in-scope price carry one "
            "separate 'nearby' suggestion per line in the top-level "
            "nearby_suggestions list (addressed by line index; duplicate "
            "lines of the same EAN each get their own entry, priced at pack "
            "price × that line's qty — nearest offer within 20 km); the same "
            "object is mirrored on the line's first unresolved store cell "
            "for inline rendering. The store set, totals and ranking are "
            "unchanged by it (#275)."
        ),
    }
