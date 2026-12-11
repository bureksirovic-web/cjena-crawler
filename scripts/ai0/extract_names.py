"""AI0-ENRICH#1 (cjena-crawler#329): raw retailer name extract — READ-ONLY.

Writes two JSONL work queues for the AI-0 overnight enrichment pipeline
(epic #305). The database is only ever read: every statement is a SELECT,
executed inside a repeatable-read READ ONLY transaction.

Queues
------
1. Product queue (``out_path``): one row per (chain, raw_name) with the
   distinct aggregated ``ean``/``unit``/``quantity``, the ``brand`` and
   ``category`` when present, the two keys (below) and the provenance
   stamps (``source_row_hash``, ``prompt_version``, ``validator_version``,
   ``model_id``).
2. Store queue (``<out stem>.stores.jsonl``): one row per DISTINCT store —
   ``chain``, ``store``, ``address``, ``city`` — for the later clean-branch
   work. The queue is deduplicated by ``(chain, store)`` so a source
   duplicate (e.g. an absent/inconsistent ``UNIQUE(chain_id, code)``) can
   never emit two rows for one store; the deterministic winner is ONE WHOLE
   source row — the most complete one (more non-empty ``address``/``city``
   fields wins; whitespace-only counts as missing), ties broken by ``address``
   then ``city`` — so ``address`` and ``city`` are never mixed across
   duplicate records. Stores whose ``code`` is NULL/empty carry no name to
   clean: they are skipped and counted in the return value
   (``stores_skipped_no_code``), never dropped silently. That counter is a
   PER-SOURCE-ROW count (duplicate blank-code records each count), not a
   distinct-store count: blank codes carry no store identity to dedup by.

CAVEAT (verified read-only on the live DB): ``public.stores`` has NO name
column. The raw store identifier is therefore ``stores.code``, with
address/city as context. RC6-OPS reloads and the clean-branch work must
use this mapping. A second live-DB caveat: the live ``chains`` table has
NO ``category`` column (the repo schema adds it via an ALTER that live has
not applied). The column is probed read-only at runtime and a NULL
placeholder is selected when absent, so the ticket's "category IF PRESENT"
is literally honored on both the migrated scratch schema and live.

Keys — which key invalidates what
---------------------------------
- Row identity ``key`` = sha256(``chain|raw_name``) (ticket formula,
  :func:`row_key`): dedup/grouping identity of a (chain, raw_name) pair.
  Store rows reuse the same formula with the store code as the raw name.
- Cache key ``work_key`` (amendment [B24], :func:`work_key`) = sha256 over
  the ordered nine parts: ``chain``, ``ean``, ``raw_name``, ``quantity``,
  ``unit``, ``source_row_hash``, ``prompt_version``, ``validator_version``,
  ``model_id``. A change in ANY part invalidates the cached proposal. The
  pipe notation is rendered as canonical JSON of the ordered parts: a
  literal pipe join would conflate values containing "|" (pinned by
  ``test_work_key_is_pipe_collision_free``).

Aggregation semantics
---------------------
Per (chain, raw_name) group the output fields are deterministic aggregates
of the group's source rows: ``ean``/``brand`` are the sorted distinct
non-empty values joined with ",". ``unit``/``quantity`` fall back from the
chain listing (``chain_products``) to the product master (``products``) —
the source value is cleaned first and the master value is used only when
the cleaned source is absent — and are emitted ONLY when every row of the
group agrees on one (unit, quantity) pair; otherwise both are null and
``unit_quantity_pairs`` preserves the sorted list of the pairs that
ACTUALLY occurred — including a (null, null) pair for rows lacking both —
so no unit/quantity combination that never existed is ever suggested and
no listing lacking a pair is hidden. ``brand`` aggregates BOTH the chain listing's brand and the
product-master brand (placeholder brands "no brand"/"nema brend"/""/"-"
count as absent), so a master brand is never discarded just because a
source brand is present; ``category`` aggregates BOTH ``chains.category``
and ``chain_products.category`` (sorted, comma-joined) so listing categories
are never discarded when ``chains.category`` is absent.
``source_row_hash`` fingerprints the RAW source rows (code, brand,
category, unit, quantity, ean, product brand, chain category) so any
source change invalidates the group even when the aggregates happen to
stay equal.

Run (from the repository root) with a READ-ONLY DSN::

    CJENA_AI0_EXTRACT_DSN=postgresql://cjena_ro:...@host/db \
        uv run python -m scripts.ai0.extract_names --out queue.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import asyncpg

# Batch version stamps (amendment [B24]): a change in any one of them — or
# of any other work_key part — invalidates cached proposals. Bump them via
# code review so invalidation is always a reviewed change.
PROMPT_VERSION = "1"
VALIDATOR_VERSION = "1"
MODEL_ID = "qwen"

# Placeholder brand text that must not count as a real brand (same set as
# scripts/product_display_names.py).
_PLACEHOLDER_BRANDS = frozenset({"", "-", "no brand", "nema brend"})

# Raw source fields per chain_products row; the product master contributes
# ean/brand/unit/quantity. All SELECT-only. ``{category_expr}`` is filled at
# runtime: the live DB's ``chains`` table has NO ``category`` column (the
# repo schema adds it via ALTER, which live has not applied yet), so the
# column existence is probed read-only and a NULL placeholder is selected
# when absent — the ticket's "category IF PRESENT" is literally true.
_PRODUCT_QUERY_TEMPLATE = """
SELECT c.code AS chain,
       cp.name AS raw_name,
       cp.code AS source_code,
       cp.brand AS source_brand,
       cp.category AS source_category,
       cp.unit AS source_unit,
       cp.quantity AS source_quantity,
       p.ean AS ean,
       p.brand AS product_brand,
       p.unit AS product_unit,
       p.quantity AS product_quantity,
       {category_expr} AS chain_category
FROM public.chain_products cp
JOIN public.chains c ON c.id = cp.chain_id
LEFT JOIN public.products p ON p.id = cp.product_id
"""

# public.stores has NO name column: the raw store identifier is stores.code
# (see module docstring). All SELECT-only. Stores whose code is NULL/empty
# carry no name to clean, so they are skipped and counted (never silent).
# The ORDER BY is a TOTAL order on the projected columns so that keeping the
# first row per (chain, store) in extract() is deterministic AND picks ONE
# WHOLE source row as the winner: completeness first (more non-empty
# address/city wins — BTRIM'd, so whitespace-only counts as missing), then
# address, then city. Ranking the fields independently (the old sort) could
# combine an address from one duplicate record with a city from another, and
# ranking on the raw value (the old NULLIF without BTRIM) treated a
# whitespace-only address/city as complete (Luna FIX).
_STORE_QUERY = """
SELECT c.code AS chain, s.code AS store, s.address, s.city
FROM public.stores s
JOIN public.chains c ON c.id = s.chain_id
ORDER BY c.code, s.code,
         (CASE WHEN NULLIF(BTRIM(s.address), '') IS NOT NULL THEN 1 ELSE 0 END
          + CASE WHEN NULLIF(BTRIM(s.city), '') IS NOT NULL THEN 1 ELSE 0 END) DESC,
         NULLIF(BTRIM(s.address), '') NULLS LAST, NULLIF(BTRIM(s.city), '') NULLS LAST
"""


async def _chains_has_category(conn: asyncpg.Connection) -> bool:
    """READ-ONLY probe: does ``public.chains`` have a ``category`` column?"""
    return bool(
        await conn.fetchval(
            "SELECT EXISTS ("
            "  SELECT 1 FROM information_schema.columns"
            "  WHERE table_schema = 'public' AND table_name = 'chains'"
            "  AND column_name = 'category')"
        )
    )


def row_key(raw_name: str, chain: str) -> str:
    """Row identity (ticket formula): sha256 of ``chain|raw_name``.

    Note the argument order — (raw_name, chain) — per the ticket signature.
    """
    return hashlib.sha256(f"{chain}|{raw_name}".encode("utf-8")).hexdigest()


def _json_safe(value: Any) -> Any:
    """Deterministic JSON-safe form for non-JSON types in hashed fields.

    Luna FIX (#357): asyncpg returns ``decimal.Decimal`` for NUMERIC columns
    (e.g. ``products.quantity`` is DECIMAL(10,3)), and ``json.dumps`` raises
    ``TypeError`` on those — which would abort extraction. Every hashed
    field is now normalized through this ``default=`` hook: ``str()`` is
    deterministic, and ``str(Decimal("1.000")) == "1.000"``, so a NUMERIC
    column holding X hashes IDENTICALLY to a VARCHAR column storing "X" —
    a value-preserving schema drift cannot change source_row_hash/work_key.
    """
    return str(value)


def work_key(
    *,
    chain: str,
    ean: str | None,
    raw_name: str,
    quantity: str | None,
    unit: str | None,
    source_row_hash: str,
    prompt_version: str,
    validator_version: str,
    model_id: str,
) -> str:
    """Cache key (amendment [B24]): sha256 over the ordered nine parts.

    The pipe notation of the amendment is rendered as canonical JSON of the
    ordered parts — collision-free, because a literal pipe join would
    conflate values containing "|". A change in ANY part invalidates the
    cached proposal.
    """
    parts: list[Any] = [
        chain,
        ean,
        raw_name,
        quantity,
        unit,
        source_row_hash,
        prompt_version,
        validator_version,
        model_id,
    ]
    canonical = json.dumps(
        parts, ensure_ascii=False, separators=(",", ":"), default=_json_safe
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class _ProductGroup:
    """Deterministic aggregates accumulated for one (chain, raw_name)."""

    source_rows: list[list[Any]] = field(default_factory=list)
    eans: set[str] = field(default_factory=set)
    # Luna FIX (#357): the (unit, quantity) pairs that ACTUALLY occurred in
    # the group's source rows (after cleaning/fallback), never the
    # cross-product of independently aggregated units and quantities. Every
    # row contributes its pair, including partial pairs like (unit, None)
    # and (None, quantity), and the (None, None) pair for rows lacking both.
    pairs: set[tuple[str | None, str | None]] = field(default_factory=set)
    brands: set[str] = field(default_factory=set)
    # Luna FIX (#357): aggregate ALL available category sources — the chain's
    # ``chains.category`` AND each listing's ``chain_products.category`` — so
    # listing categories are never discarded when chains.category is absent.
    categories: set[str] = field(default_factory=set)


def _clean(value: Any) -> str | None:
    """Empty/whitespace-only values are absent; everything else is stripped."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _real_brand(value: Any) -> str | None:
    """A brand only counts when it is not placeholder text."""
    cleaned = _clean(value)
    if cleaned is None or cleaned.casefold() in _PLACEHOLDER_BRANDS:
        return None
    return cleaned


def _add_row(group: _ProductGroup, row: Any) -> None:
    """Fold one source row into the group's aggregates."""
    group.source_rows.append(
        [
            row["source_code"],
            row["source_brand"],
            row["source_category"],
            row["source_unit"],
            row["source_quantity"],
            row["ean"],
            row["product_brand"],
            # Luna FIX (#357): the emitted ``category`` aggregates BOTH
            # chains.category (``chain_category``) and chain_products.category
            # (``source_category``, field 3). Both raw values are hashed here,
            # so a change in EITHER source changes source_row_hash -> work_key,
            # invalidating the cached proposal.
            row["chain_category"],
            # Luna FIX (#357): the emitted (unit, quantity) pair falls back to
            # the product-master values when the source row lacks them, so the
            # RAW master fields are hashed too. Without them a master-only
            # change could leave work_key unchanged and reuse a stale
            # proposal (the flat fields are null for conflicting-pair groups,
            # so work_key would not notice the change any other way).
            row["product_unit"],
            row["product_quantity"],
        ]
    )
    ean = _clean(row["ean"])
    if ean is not None:
        group.eans.add(ean)
    # Luna FIX (#357): clean the SOURCE value first, then fall back to the
    # CLEANED product-master value — symmetric for unit and quantity. The
    # old quantity guard tested the RAW product value's nullness, so a
    # whitespace-only source quantity could be treated as "present" and skip
    # a valid master fallback, emitting no quantity despite a valid master
    # value.
    unit = _clean(row["source_unit"]) or _clean(row["product_unit"])
    quantity = _clean(row["source_quantity"]) or _clean(row["product_quantity"])
    # Luna FIX (#357): preserve the (unit, quantity) pair that ACTUALLY
    # occurred in this source row; the two fields are no longer aggregated
    # independently, which could emit combinations that never existed (e.g.
    # unit "L,kg" next to quantity "1,5" suggesting an "L"->"5" pairing).
    # The pair is preserved EVEN WHEN BOTH ARE ABSENT (Luna FIX): a group
    # with one known pair plus rows lacking both is no longer treated as
    # unambiguous, so the flat fields are emitted only when every row
    # agrees.
    group.pairs.add((unit, quantity))
    # Luna FIX (#357): aggregate BOTH valid brand sources per row (the chain
    # listing's brand AND the product-master brand) before deduplicating. The
    # old COALESCE-style pick discarded the product-master brand whenever a
    # non-placeholder source brand was present, so duplicate rows of the same
    # (chain, raw_name) with different source brands also lost the master
    # brand that other rows' sources would have surfaced.
    source_brand = _real_brand(row["source_brand"])
    if source_brand is not None:
        group.brands.add(source_brand)
    product_brand = _real_brand(row["product_brand"])
    if product_brand is not None:
        group.brands.add(product_brand)
    # Luna FIX (#357): aggregate BOTH category sources per row — the chain's
    # ``chains.category`` AND the listing's ``chain_products.category`` — so
    # listing categories survive when chains.category is absent (the live DB
    # case). The old code took only the FIRST row's chain_category and left
    # every product category null when that column did not exist.
    chain_category = _clean(row["chain_category"])
    if chain_category is not None:
        group.categories.add(chain_category)
    source_category = _clean(row["source_category"])
    if source_category is not None:
        group.categories.add(source_category)


def _source_row_hash(rows: list[list[Any]]) -> str:
    """sha256 over the sorted canonical JSON of the group's raw source rows.

    Luna FIX (#357): ``default=_json_safe`` so a NUMERIC source column
    (asyncpg -> ``decimal.Decimal``) hashes instead of raising ``TypeError``;
    the normalized string form keeps the hash stable across value-preserving
    schema drift.
    """
    canonical = sorted(
        json.dumps(row, ensure_ascii=False, separators=(",", ":"), default=_json_safe)
        for row in rows
    )
    return hashlib.sha256("\n".join(canonical).encode("utf-8")).hexdigest()


def _joined(values: set[str]) -> str | None:
    """Sorted distinct values joined with ","; None when the set is empty."""
    return ",".join(sorted(values)) if values else None


async def extract(conn: asyncpg.Connection, out_path: Path) -> dict[str, Any]:
    """Write both work queues; READ-ONLY, idempotent.

    Returns ``{"products": <rows>, "products_skipped_no_name": <rows>,
    "stores": <rows>, "stores_skipped_no_code": <rows>,
    "store_path": <path>}``. Running twice against the same database
    produces byte-identical files (groups and aggregate sets are sorted;
    files are truncated, not appended).
    """
    out_path = Path(out_path)
    store_path = out_path.with_name(f"{out_path.stem}.stores.jsonl")

    async with conn.transaction(isolation="repeatable_read", readonly=True):
        category_expr = (
            "c.category" if await _chains_has_category(conn) else "NULL::text"
        )
        product_query = _PRODUCT_QUERY_TEMPLATE.format(category_expr=category_expr)
        groups: dict[tuple[str, str], _ProductGroup] = {}
        # Luna FIX (#357): chain_products.name is NOT NULL in the repo schema,
        # but a NULL/blank name would crash the sorted() below (TypeError:
        # '<' not supported between 'str' and 'NoneType' once one chain has
        # both kinds of row) and row_key(None, chain) would collide with the
        # literal name "None" (same sha256 of "chain|None"). Skip and count
        # such rows per-source-row, mirroring stores_skipped_no_code. The raw
        # value is kept untouched for the surviving rows (ticket spec:
        # key = sha256(chain|raw_name)), so existing output is unchanged.
        products_skipped_no_name = 0
        async for row in conn.cursor(product_query):
            if _clean(row["raw_name"]) is None:
                products_skipped_no_name += 1
                continue
            group_id = (row["chain"], row["raw_name"])
            group = groups.get(group_id)
            if group is None:
                group = groups[group_id] = _ProductGroup()
            _add_row(group, row)
        stores: list[dict[str, Any]] = []
        stores_skipped = 0
        # Luna FIX (#357): guarantee ONE row per distinct (chain, store) even
        # if the source has duplicates (e.g. the UNIQUE(chain_id, code)
        # constraint is absent/inconsistent). _STORE_QUERY is ordered so the
        # FIRST row per (chain, store) is ONE WHOLE source row — the most
        # complete (non-empty address/city first), ties by address then city —
        # so address/city are never mixed across duplicate records; we keep
        # only that one row.
        seen_stores: set[tuple[str, str]] = set()
        async for row in conn.cursor(_STORE_QUERY):
            store = _clean(row["store"])
            if store is None:
                # No code -> no raw store name to clean; counted, not silent.
                # Per-SOURCE-ROW count (Luna FIX #357): blank codes carry no
                # store identity, so duplicates are each counted, not deduped.
                stores_skipped += 1
                continue
            pair = (row["chain"], store)
            if pair in seen_stores:
                continue
            seen_stores.add(pair)
            stores.append(
                {
                    "chain": row["chain"],
                    "store": store,
                    # Luna FIX (#357): emit CLEANED address/city (stripped;
                    # whitespace-only becomes None), matching the BTRIM-based
                    # completeness ranking, so unusable context is never sent
                    # downstream.
                    "address": _clean(row["address"]),
                    "city": _clean(row["city"]),
                }
            )

    product_rows: list[dict[str, Any]] = []
    for chain, raw_name in sorted(groups):
        group = groups[(chain, raw_name)]
        row_hash = _source_row_hash(group.source_rows)
        ean = _joined(group.eans)
        brand = _joined(group.brands)
        # Luna FIX (#357): category aggregates BOTH chains.category and
        # chain_products.category (sorted, comma-joined), so listing
        # categories are never discarded when chains.category is absent.
        # Deterministic: same input rows -> same output.
        category = _joined(group.categories)
        # Luna FIX (#357): the flat unit/quantity fields are emitted ONLY
        # when every row of the group agrees on one (unit, quantity) pair
        # (rows lacking both contribute a (null, null) pair, so a group with
        # one known pair plus missing rows is NOT unambiguous); otherwise
        # both are null and the actual pairs are preserved in
        # ``unit_quantity_pairs`` (sorted, deterministic). This removes any
        # suggestion of a unit/quantity combination that never existed.
        pairs = sorted(group.pairs, key=lambda p: (p[0] or "", p[1] or ""))
        if len(pairs) == 1:
            unit, quantity = pairs[0]
        else:
            unit = quantity = None
        product_rows.append(
            {
                "chain": chain,
                "raw_name": raw_name,
                "ean": ean,
                "unit": unit,
                "quantity": quantity,
                "unit_quantity_pairs": [[u, q] for u, q in pairs] or None,
                "brand": brand,
                "category": category,
                "key": row_key(raw_name, chain),
                "work_key": work_key(
                    chain=chain,
                    ean=ean,
                    raw_name=raw_name,
                    quantity=quantity,
                    unit=unit,
                    source_row_hash=row_hash,
                    prompt_version=PROMPT_VERSION,
                    validator_version=VALIDATOR_VERSION,
                    model_id=MODEL_ID,
                ),
                "source_row_hash": row_hash,
                "prompt_version": PROMPT_VERSION,
                "validator_version": VALIDATOR_VERSION,
                "model_id": MODEL_ID,
            }
        )

    _write_jsonl(out_path, product_rows)
    _write_jsonl(
        store_path,
        [{**store, "key": row_key(store["store"], store["chain"])} for store in stores],
    )
    return {
        "products": len(product_rows),
        "products_skipped_no_name": products_skipped_no_name,
        "stores": len(stores),
        "stores_skipped_no_code": stores_skipped,
        "store_path": str(store_path),
    }


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, default=_json_safe) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="product queue JSONL path; the store queue is written beside it",
    )
    args = parser.parse_args()
    dsn = os.getenv("CJENA_AI0_EXTRACT_DSN")
    if not dsn:
        parser.error("set CJENA_AI0_EXTRACT_DSN (a read-only DSN)")

    async def go() -> dict[str, Any]:
        conn = await asyncpg.connect(dsn)
        try:
            return await extract(conn, args.out)
        finally:
            await conn.close()

    result = asyncio.run(go())
    print(f"products: {result['products']} -> {args.out}")
    if result["products_skipped_no_name"]:
        print(
            f"products skipped (no usable name): {result['products_skipped_no_name']}"
        )
    print(f"stores: {result['stores']} -> {result['store_path']}")


if __name__ == "__main__":
    main()
