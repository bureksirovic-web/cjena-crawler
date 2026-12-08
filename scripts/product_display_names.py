"""Count retailer abbreviations and backfill canonical display names (#889).

From the repository root, set CJENA_DISPLAY_NAME_DSN in the environment.

    uv run python -m scripts.product_display_names extract > abbreviations.tsv
    uv run python -m scripts.product_display_names build --dictionary reviewed.tsv
    uv run python -m scripts.product_display_names build --dictionary reviewed.tsv --apply

Extract and build previews use read-only transactions. Apply requires the
889_product_display_name.sql migration and must run after the retailer import.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import os
import re
import sys
import unicodedata
from collections import Counter
from collections.abc import AsyncIterable, Mapping
from pathlib import Path
from typing import Any

import asyncpg

from common.barcodes import global_ean_key

_DOTTED = re.compile(r"(?<!\w)[^\W\d_]{2,12}\.")
_CHAIN_TAGS = re.compile(r"(?:\.spar|_OC|\*L)(?!\w)", re.IGNORECASE)
_LIDL_TAG = re.compile(r"(?<!\w)SK\d+(?!\w)", re.IGNORECASE)
_POSITIVE_NUMBER = r"\d+(?:[.,]\d+)?"
_PACK_SIZE = re.compile(
    rf"(?<![\w/])(?:\d+\s*[x×]\s*)?{_POSITIVE_NUMBER}\s*"
    r"(?:kg|g|dag|ml|cl|dl|l|kom(?:ad[ai]?)?|pcs)(?!\w)",
    re.IGNORECASE,
)
_PACK_COUNT = re.compile(r"(?<![\w./])(?:[2-9]|[1-9]\d)\s*/\s*1(?![\w./])")
_WORD = re.compile(r"[^\W_]+")
_MISSING_BRANDS = {"", "-", "no brand", "nema brend"}
# Spar's two otherwise identical legal titles describe distinct products.
# https://www.tokmanni.fi/maapahkinavoi-spar-350-g-creamy-8710671203939
# https://www.tokmanni.fi/maapahkinavoi-spar-350-g-crunchy-8710671203953
_VERIFIED_TITLES = {
    "8710671203939": ("Maslac od kikirikija, glatki", "SPAR"),
    "8710671203953": ("Maslac od kikirikija, hrskavi", "SPAR"),
}


async def abbreviation_candidates(
    names: AsyncIterable[str], limit: int = 1000
) -> list[tuple[str, int, str]]:
    """Rank dotted tokens by occurrence count and give one stable example."""
    counts: Counter[str] = Counter()
    examples: dict[str, str] = {}
    async for raw in names:
        name = _CHAIN_TAGS.sub(" ", unicodedata.normalize("NFC", raw))
        for match in _DOTTED.finditer(name):
            token = match[0].casefold()
            counts[token] += 1
            if token not in examples or raw < examples[token]:
                examples[token] = raw
    ranked = sorted(counts, key=lambda token: (-counts[token], token))[:limit]
    return [(token, counts[token], examples[token]) for token in ranked]


def load_abbreviations(path: Path) -> dict[str, str]:
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.reader(
            (line for line in source if not line.startswith("#")), delimiter="\t"
        )
        if next(reader, None) != ["abbrev", "expansion", "example"]:
            raise ValueError(f"{path}: expected abbrev, expansion and example columns")
        abbreviations = {}
        for token, expansion, _ in reader:
            token = unicodedata.normalize("NFC", token.strip()).casefold()
            expansion = unicodedata.normalize("NFC", expansion.strip())
            if not token or not expansion or token in abbreviations:
                raise ValueError(f"{path}: empty or duplicate abbreviation {token!r}")
            abbreviations[token] = expansion
        return abbreviations


def _expansion_pattern(abbreviations: Mapping[str, str]) -> re.Pattern[str]:
    alternatives = [
        re.escape(token) + ("" if token.endswith(".") else r"(?!\w)")
        for token in sorted(abbreviations, key=lambda token: (-len(token), token))
    ]
    if not alternatives:
        return re.compile(r"(?!)")
    return re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + ")", re.IGNORECASE)


def _normalise_name(
    raw_name: str,
    brand: str | None,
    chain: str | None,
    abbreviations: Mapping[str, str],
    expansion_pattern: re.Pattern[str],
) -> tuple[str, str]:
    name = unicodedata.normalize("NFC", raw_name)
    brand = " ".join(unicodedata.normalize("NFC", brand or "").split())
    if brand.casefold() in _MISSING_BRANDS:
        brand = ""
    name = _CHAIN_TAGS.sub(" ", name)
    if chain == "lidl":
        name = _LIDL_TAG.sub(" ", name)
    if brand:
        brand_pattern = r"(?<!\w)" + re.escape(brand).replace(r"\ ", r"\s+") + r"(?!\w)"
        name = re.sub(brand_pattern, " ", name, flags=re.IGNORECASE)
    name = expansion_pattern.sub(
        lambda match: f" {abbreviations.get(match[0].casefold(), match[0])} ", name
    )
    name = _PACK_SIZE.sub(" ", name)
    name = _PACK_COUNT.sub(" ", name)
    name = re.sub(r"\(\s*\)|\[\s*\]", " ", name)
    name = re.sub(r"\s+([.,])", r"\1", " ".join(name.split())).strip(" ,.;:_/–-*")
    name = _WORD.sub(
        lambda match: match[0]
        if any(char.isdigit() for char in match[0])
        else match[0].lower(),
        name,
    )
    return name[:1].upper() + name[1:], brand


async def build_display_names(
    rows: AsyncIterable[Mapping[str, Any]], abbreviations: Mapping[str, str]
) -> dict[int, str | None]:
    """Choose one title from all listings of an EAN, independent of row order."""
    pattern = _expansion_pattern(abbreviations)
    keys: dict[int, int | str] = {}
    best: dict[int | str, tuple[int, int, bool, int, str]] = {}
    async for row in rows:
        product_id = row["product_id"]
        ean = global_ean_key(row["ean"])
        key = ean or product_id
        keys[product_id] = key
        if not row["name"]:
            continue
        verified = _VERIFIED_TITLES.get(ean or "")
        if verified:
            name, brand = verified
        else:
            name, brand = _normalise_name(
                row["name"], row["brand"], row["chain"], abbreviations, pattern
            )
        if not name:
            continue
        display = f"{name} – {brand}" if brand else name
        score = (
            -len(_DOTTED.findall(name)),
            len(set(_WORD.findall(name.casefold()))),
            bool(brand),
            len(name),
            display,
        )
        if key not in best or score > best[key]:
            best[key] = score
    return {pid: best[key][-1] if key in best else None for pid, key in keys.items()}


async def _extract(conn: asyncpg.Connection, limit: int) -> None:
    rows = conn.cursor("SELECT name FROM public.chain_products")
    candidates = await abbreviation_candidates(
        (row["name"] async for row in rows), limit
    )
    writer = csv.writer(sys.stdout, delimiter="\t", lineterminator="\n")
    writer.writerow(["abbrev", "frequency", "example"])
    writer.writerows(candidates)


async def _build(conn: asyncpg.Connection, dictionary: Path, apply: bool) -> str:
    abbreviations = load_abbreviations(dictionary)
    rows = conn.cursor("""
        SELECT p.id AS product_id, p.ean, cp.name,
               COALESCE(NULLIF(cp.brand, ''), p.brand) AS brand, c.code AS chain
        FROM public.products p
        LEFT JOIN public.chain_products cp ON cp.product_id = p.id
        LEFT JOIN public.chains c ON c.id = cp.chain_id
    """)
    names = await build_display_names(rows, abbreviations)
    summary = f"{sum(name is not None for name in names.values())} of {len(names)} products have a canonical title"
    if apply:
        await conn.execute("""
            CREATE TEMP TABLE display_names_889 (id integer PRIMARY KEY, name text)
            ON COMMIT DROP
        """)
        await conn.copy_records_to_table(
            "display_names_889", records=names.items(), schema_name="pg_temp"
        )
        status = await conn.execute("""
            UPDATE public.products p SET display_name = n.name
            FROM pg_temp.display_names_889 n
            WHERE p.id = n.id AND p.display_name IS DISTINCT FROM n.name
        """)
        return f"{status}\n{summary}"
    return summary


async def _run(args: argparse.Namespace, dsn: str) -> None:
    conn = await asyncpg.connect(dsn)
    try:
        apply = args.command == "build" and args.apply
        async with conn.transaction(isolation="repeatable_read", readonly=not apply):
            if args.command == "extract":
                await _extract(conn, args.limit)
                return
            summary = await _build(conn, args.dictionary, apply)
        print(summary)
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    extract = sub.add_parser("extract", help="export frequent dotted tokens as TSV")
    extract.add_argument("--limit", type=int, default=1000)
    build = sub.add_parser("build", help="preview or apply canonical titles")
    build.add_argument("--dictionary", type=Path, required=True)
    build.add_argument("--apply", action="store_true", help="write canonical titles")
    args = parser.parse_args()
    dsn = os.getenv("CJENA_DISPLAY_NAME_DSN")
    if not dsn:
        parser.error("set CJENA_DISPLAY_NAME_DSN")
    if args.command == "extract" and args.limit < 1:
        parser.error("--limit must be positive")
    asyncio.run(_run(args, dsn))


if __name__ == "__main__":
    main()
