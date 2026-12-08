"""Merge Open Food Facts and chain fact sources into one canonical record.

Issue #178 (product facts). Owner ruling 2026-12-08:

* facts are keyed by the EXACT valid EAN — GS1 check digit included — never
  by product name (see :func:`common.barcodes.is_valid_ean`);
* a field is taken from Open Food Facts if present, else from the first chain
  that has it; conflicts between sources are LOGGED (warning) and Open Food
  Facts wins;
* one canonical record per EAN (``product_info.ean`` is the primary key);
* FACTS only (EU 1169/2011): chain photos are never re-hosted, marketing
  descriptions and ratings are never copied. Open Food Facts images are
  CC-BY-SA and carry attribution (``image_license``); where Open Food Facts
  has no image, ``image_url`` is NULL and the UI shows no image plus a
  "Pogledaj u trgovini" link to the chain page.

Canonical nutrition shape
-------------------------
The EU 1169/2011 nutrition declaration per 100 g/ml, flat::

    {"per": "100 g/ml", "energy_kJ": ..., "energy_kcal": ..., "fat_g": ...,
     "saturates_g": ..., "carbohydrates_g": ..., "sugars_g": ...,
     "protein_g": ..., "salt_g": ...}

Both source schemas are normalised into it before merging:

* Open Food Facts uses raw keys (``fat``, ``saturated-fat``, ``proteins``,
  ``salt``, ``energy-kcal``, ``energy-kj``, ``carbohydrates``, ``sugars``)
  and ``per`` = ``"100g/100ml"`` — mapped by :data:`OFF_NUTRIENT_MAP`;
* the chain staging shape nests the declaration under ``values`` with the
  canonical keys already (``fat_g``, ``protein_g``, ...) — unwrapped by
  :func:`_chain_nutrition`.

Non-declaration keys present in a source (micronutrients such as iron or
calcium, ``nutriscore_grade``, the chain's ``labels_as_printed``) are dropped
from the canonical record: the UI renders the declaration table only. They
remain available in the staging source databases if a later lane needs them.

Merge granularity
-----------------
``nutrition`` merges per nutrient (the finest "field"): a nutrient Open Food
Facts carries wins; a nutrient only a chain carries is filled from the first
chain that has it; a nutrient both carry with different values is a conflict —
logged, Open Food Facts wins. Every other column (``brand``, ``ingredients``,
``allergens``, ...) merges as a whole field under the same rule.

Image exception (owner ruling #178): ``image_url`` / ``image_license`` are
taken from Open Food Facts ONLY. The displayed image is the OFF image
(CC-BY-SA + attribution); a chain staging row may carry an image_url LINK
POINTER (never re-hosted) with no license, but that is not a displayable
image, so it never fills in. Where OFF has no image these stay NULL and the
UI shows no image plus a "Pogledaj u trgovini" link to the chain page.

Allergen values are normalised by stripping the Open Food Facts ``en:``
language prefix (``en:gluten`` -> ``gluten``); chain values are taken as-is.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from common.barcodes import is_restricted, is_valid_ean, normalize_barcode

logger = logging.getLogger(__name__)

# Columns of public.product_info that merge as whole fields under the generic
# "OFF if present, else first chain" rule. image_url / image_license are NOT
# here — they are OFF-only (see _IMAGE_FIELDS below and the module docstring).
_FACT_FIELDS = (
    "brand",
    "net_qty",
    "ingredients",
    "allergens",
    "storage",
    "origin",
    "producer",
)

# Owner ruling 2026-12-08 (#178): the DISPLAYED image is the Open Food Facts
# image only (CC-BY-SA, with attribution). Where OFF has no image the UI shows
# no image and a "Pogledaj u trgovini" link to the chain page. A chain staging
# row may carry an image_url LINK POINTER (never re-hosted) with no license;
# that pointer is not a displayable image, so image_url / image_license are
# taken from Open Food Facts ONLY and never fall back to a chain.
_IMAGE_FIELDS = ("image_url", "image_license")

# Open Food Facts nutrition keys -> canonical EU 1169/2011 declaration keys.
OFF_NUTRIENT_MAP = {
    "energy-kj": "energy_kJ",
    "energy-kcal": "energy_kcal",
    "fat": "fat_g",
    "saturated-fat": "saturates_g",
    "carbohydrates": "carbohydrates_g",
    "sugars": "sugars_g",
    "proteins": "protein_g",
    "salt": "salt_g",
}

#: Canonical declaration keys (the UI table rows), in EU 1169/2011 order.
CANONICAL_NUTRIENT_KEYS = (
    "energy_kJ",
    "energy_kcal",
    "fat_g",
    "saturates_g",
    "carbohydrates_g",
    "sugars_g",
    "protein_g",
    "salt_g",
)

#: Canonical ``per`` value; Open Food Facts "100g/100ml" normalises to this.
CANONICAL_PER = "100 g/ml"


def canonical_ean(ean: str | None) -> str | None:
    """The canonical product_info key for ``ean``, or None if not a real EAN.

    A source row matches only if its barcode is a real GTIN with a valid GS1
    check digit (owner ruling: exact valid EAN, never a name) AND is not a GS1
    Restricted Circulation Number (in-store codes are chain-scoped, issue #35
    policy — merging them across sources could collide). The check digit is
    validated on the code AS PUBLISHED; the returned key is the normalised
    (leading-zero-stripped) form, matching ``public.products.ean``.
    """
    if not is_valid_ean(ean) or is_restricted(ean):
        return None
    return normalize_barcode(ean)


def _clean_str(value: Any) -> str | None:
    """Trim to a non-empty string, or None when absent/blank."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _clean_allergens(value: Any) -> list[str] | None:
    """Normalise an allergen list: strip the Open Food Facts ``en:`` prefix."""
    if value is None:
        return None
    if isinstance(value, str):
        # A single string or a comma-separated list from a text source.
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = [str(part).strip() for part in value]
    else:
        return None
    cleaned = [item[len("en:") :] if item.startswith("en:") else item for item in items]
    cleaned = [item for item in cleaned if item]
    return cleaned or None


def off_nutrition(nutrition: Any) -> dict[str, Any]:
    """Normalise an Open Food Facts nutrition blob into the canonical shape.

    Unknown/None input yields an empty dict. Only the declared EU 1169/2011
    keys are kept (see module docstring); ``per`` is normalised to
    :data:`CANONICAL_PER` when it denotes the 100 g/ml basis.
    """
    if not isinstance(nutrition, dict):
        return {}
    out: dict[str, Any] = {}
    for off_key, canon_key in OFF_NUTRIENT_MAP.items():
        if off_key in nutrition and nutrition[off_key] is not None:
            out[canon_key] = nutrition[off_key]
    per = nutrition.get("per")
    if isinstance(per, str) and per.replace(" ", "") in ("100g/100ml", "100g/100 mL"):
        out["per"] = CANONICAL_PER
    return out


def _chain_nutrition(nutrition: Any) -> dict[str, Any]:
    """Normalise a chain staging nutrition blob into the canonical shape.

    The chain staging shape nests the declaration under ``values`` with the
    canonical keys already; a flat dict with canonical keys is also accepted.
    ``labels_as_printed`` and other non-declaration keys are dropped.
    """
    if not isinstance(nutrition, dict):
        return {}
    values = nutrition.get("values")
    source = values if isinstance(values, dict) else nutrition
    out: dict[str, Any] = {}
    for key in CANONICAL_NUTRIENT_KEYS:
        if key in source and source[key] is not None:
            out[key] = source[key]
    per = source.get("per") or nutrition.get("per")
    if isinstance(per, str) and per.replace(" ", "") in ("100g/100ml", "100g/ml"):
        out["per"] = CANONICAL_PER
    return out


def _same(a: Any, b: Any) -> bool:
    """Value equality for conflict detection (lists compared order-insensitively)."""
    if isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)):
        return sorted(map(str, a)) == sorted(map(str, b))
    return a == b


def _clean_field(row: dict[str, Any] | None, field: str) -> Any:
    """Clean one fact column from a staging row: ``allergens`` as a list, the
    rest as a trimmed string; None when the row or column is absent/blank."""
    if not row:
        return None
    raw = row.get(field)
    return _clean_allergens(raw) if field == "allergens" else _clean_str(raw)


def merge_product_info(
    ean: str,
    off: dict[str, Any] | None,
    chains: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any] | None:
    """Merge one EAN's Open Food Facts row and chain rows into a canonical record.

    ``off`` is the Open Food Facts staging row (or None). ``chains`` is an
    ordered list of ``(chain_code, staging_row)`` — order decides "the first
    chain that has it". Returns the canonical ``product_info`` record (a dict
    ready for :func:`upsert_product_info`), or None when no source carries any
    fact for ``ean``.

    Rule (owner ruling): a field is taken from Open Food Facts if present,
    else from the first chain that has it; conflicts are logged and Open Food
    Facts wins. ``sources`` records per-field provenance so the UI can show
    the source and date of each field.
    """
    key = canonical_ean(ean)
    if key is None:
        logger.warning("product_info: skipping EAN %r — not a valid GTIN", ean)
        return None

    record: dict[str, Any] = {"ean": key}
    sources: dict[str, Any] = {}

    def _retrieved(row: dict[str, Any] | None) -> str | None:
        """Best-available retrieval date from a staging row's sources blob.

        Handles both staging shapes: a flat blob with a date key (Open Food
        Facts: ``dump_date`` / ``fetched_at``) and a chain-keyed blob whose
        values are dicts (``{"konzum": {"lastmod": ..., "fetched_at": ...}}``).
        """
        if not isinstance(row, dict):
            return None
        blob = row.get("sources")
        if isinstance(blob, str):
            try:
                blob = json.loads(blob)
            except (ValueError, TypeError):
                return None
        date_keys = ("fetched_at", "lastmod", "dump_date", "retrieved")
        if isinstance(blob, dict):
            for key_name in date_keys:
                val = blob.get(key_name)
                if isinstance(val, str) and val:
                    return val[:10]
            # Chain-keyed shape: look inside each sub-dict.
            for sub in blob.values():
                if isinstance(sub, dict):
                    for key_name in date_keys:
                        val = sub.get(key_name)
                        if isinstance(val, str) and val:
                            return val[:10]
        return None

    # --- whole-field merge (brand, ingredients, allergens, ...) -------------
    chain_lookup = dict(chains)
    for field in _FACT_FIELDS:
        off_val = _clean_field(off, field)
        chain_vals = [(code, _clean_field(row, field)) for code, row in chains]
        chain_vals = [(code, val) for code, val in chain_vals if val is not None]

        # Winner: Open Food Facts if present, else the first chain that has it.
        # chain_vals entries are (code, val), so unpack code first.
        if off_val is not None:
            chosen_val, chosen_src = off_val, "off"
        elif chain_vals:
            chosen_src, chosen_val = chain_vals[0]
        else:
            chosen_val, chosen_src = None, None

        # Conflict logging — only when two sources BOTH carry the field and
        # disagree. OFF-vs-chain: every chain that differs from OFF. Chain-vs-
        # chain (OFF absent): every later chain that differs from the winner.
        if off_val is not None:
            for code, val in chain_vals:
                if not _same(val, off_val):
                    logger.warning(
                        "product_info conflict: EAN %s field %r — off=%r vs "
                        "chain %s=%r; keeping off",
                        key,
                        field,
                        off_val,
                        code,
                        val,
                    )
        elif len(chain_vals) > 1:
            winner_val = chain_vals[0][1]
            for code, val in chain_vals[1:]:
                if not _same(val, winner_val):
                    logger.warning(
                        "product_info conflict: EAN %s field %r — chain %s=%r "
                        "vs chain %s=%r; keeping first",
                        key,
                        field,
                        chain_vals[0][0],
                        winner_val,
                        code,
                        val,
                    )

        if chosen_val is not None:
            record[field] = chosen_val
            sources[field] = {
                "source": chosen_src,
                "retrieved": _retrieved(
                    off if chosen_src == "off" else chain_lookup.get(chosen_src)
                ),
            }

    # --- image: Open Food Facts ONLY (owner ruling #178) ---------------------
    # The displayed image is the OFF image (CC-BY-SA + attribution). A chain
    # image_url link pointer (no license) is never promoted: where OFF has no
    # image these stay None and the UI shows no image + "Pogledaj u trgovini".
    for field in _IMAGE_FIELDS:
        off_val = _clean_str(off.get(field)) if off else None
        if off_val is not None:
            record[field] = off_val
            sources[field] = {"source": "off", "retrieved": _retrieved(off)}

    # --- nutrition: per-nutrient merge --------------------------------------
    off_nut = off_nutrition(off.get("nutrition")) if off else {}
    merged_nut: dict[str, Any] = {}
    nut_sources: dict[str, str] = {}
    for nutrient in CANONICAL_NUTRIENT_KEYS:
        if nutrient in off_nut:
            merged_nut[nutrient] = off_nut[nutrient]
            nut_sources[nutrient] = "off"
        else:
            for chain_code, chain_row in chains:
                chain_nut = _chain_nutrition(chain_row.get("nutrition"))
                if nutrient in chain_nut:
                    merged_nut[nutrient] = chain_nut[nutrient]
                    nut_sources[nutrient] = chain_code
                    break
    # Conflict logging at nutrient level.
    if off_nut:
        for chain_code, chain_row in chains:
            chain_nut = _chain_nutrition(chain_row.get("nutrition"))
            for nutrient, off_val in off_nut.items():
                if nutrient == "per":
                    continue
                if nutrient in chain_nut and not _same(chain_nut[nutrient], off_val):
                    logger.warning(
                        "product_info conflict: EAN %s nutrition %s — off=%r vs "
                        "chain %s=%r; keeping off",
                        key,
                        nutrient,
                        off_val,
                        chain_code,
                        chain_nut[nutrient],
                    )
    if "per" not in merged_nut:
        # Basis is a property of the declaration, not a nutrient: default to
        # the canonical 100 g/ml only when at least one nutrient is present.
        if merged_nut:
            merged_nut["per"] = CANONICAL_PER
    if merged_nut:
        record["nutrition"] = merged_nut
        sources["nutrition"] = {
            nutrient: {
                "source": src,
                "retrieved": _retrieved(off if src == "off" else chain_lookup.get(src)),
            }
            for nutrient, src in nut_sources.items()
        }

    if not record.keys() - {"ean"}:
        return None  # no fact at all for this EAN
    record["sources"] = sources
    return record


# ---------------------------------------------------------------------------
# Database helpers (asyncpg). The endpoint reader degrades gracefully when the
# operator has not applied the migration yet; the pipeline writer upserts.
# ---------------------------------------------------------------------------

_PRODUCT_INFO_COLUMNS = (
    "ean",
    "brand",
    "net_qty",
    "ingredients",
    "allergens",
    "nutrition",
    "storage",
    "origin",
    "producer",
    "image_url",
    "image_license",
    "sources",
    "updated_at",
)


async def fetch_product_info(pool: Any, ean: str | None) -> dict[str, Any] | None:
    """The canonical record for ``ean``, or None (missing table => None).

    ``ean`` is expected in canonical (normalized) form — pass it through
    :func:`canonical_ean` first; None (not a valid GTIN) yields None. Returns
    None — not an error — when ``public.product_info`` does not exist yet, so
    ``/v2/products/{ean}/`` keeps serving prices before the operator applies
    the issue #178 migration (additive field, never a 500).
    """
    import asyncpg

    if not ean:
        return None
    try:
        row = await pool.fetchrow(
            "SELECT ean, brand, net_qty, ingredients, allergens, nutrition, "
            "storage, origin, producer, image_url, image_license, sources, "
            "updated_at FROM public.product_info WHERE ean = $1",
            ean,
        )
    except (
        asyncpg.exceptions.UndefinedTableError,
        asyncpg.exceptions.UndefinedColumnError,
        asyncpg.exceptions.InvalidSchemaNameError,
    ):
        return None
    if row is None:
        return None
    data = dict(row)
    # jsonb columns come back as dicts via asyncpg's default codec; normalise
    # nutrition/sources to plain JSON types for the response.
    for key in ("nutrition", "sources"):
        val = data.get(key)
        if isinstance(val, str):
            try:
                data[key] = json.loads(val)
            except (ValueError, TypeError):
                data[key] = None
    if data.get("updated_at") is not None:
        data["updated_at"] = data["updated_at"].isoformat()
    return data


async def upsert_product_info(conn: Any, record: dict[str, Any]) -> None:
    """Insert or update one canonical record (one row per EAN)."""
    await conn.execute(
        """
        INSERT INTO public.product_info
            (ean, brand, net_qty, ingredients, allergens, nutrition, storage,
             origin, producer, image_url, image_license, sources, updated_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, CURRENT_TIMESTAMP)
        ON CONFLICT (ean) DO UPDATE SET
            brand = EXCLUDED.brand,
            net_qty = EXCLUDED.net_qty,
            ingredients = EXCLUDED.ingredients,
            allergens = EXCLUDED.allergens,
            nutrition = EXCLUDED.nutrition,
            storage = EXCLUDED.storage,
            origin = EXCLUDED.origin,
            producer = EXCLUDED.producer,
            image_url = EXCLUDED.image_url,
            image_license = EXCLUDED.image_license,
            sources = EXCLUDED.sources,
            updated_at = CURRENT_TIMESTAMP
        """,
        record["ean"],
        record.get("brand"),
        record.get("net_qty"),
        record.get("ingredients"),
        record.get("allergens"),
        json.dumps(record["nutrition"])
        if record.get("nutrition") is not None
        else None,
        record.get("storage"),
        record.get("origin"),
        record.get("producer"),
        record.get("image_url"),
        record.get("image_license"),
        json.dumps(record.get("sources") or {}),
    )
