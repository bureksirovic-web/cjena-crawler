"""Build and roll back deterministic product-category snapshots in scratch PostgreSQL."""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import os
import re
import unicodedata
from collections import Counter
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import asyncpg
import yaml

DDL = (
    Path(__file__).resolve().parents[2]
    / "service/db/migrations/2026-12-11_product_category_scratch.sql"
)
SCRATCH = re.compile(r"cjena_scratchdb_[0-9]+_[a-z0-9]+")
FOOD = {"hrana", "pice", "pakirana hrana i pice", "svjezi odjeli", "hladeno i smrznuto"}
NON_FOOD = {
    "kozmetika",
    "sredstva za ciscenje",
    "proizvodi za kucanstvo",
    "toaletne potrepstine",
    "neprehrana",
    "kucne potrepstine",
    "ambalaza",
}
WEAK_PARENTS = {"voce_povrce", "meso"}

# OFF tags that are hierarchy ancestors rather than specific leaves (crawler
# issue #405, CAT-3). off_map.yaml stays a flat tag->leaf map, so this set
# carries the knowledge of which OFF tags are mere ancestors and must be
# tolerated (not quarantined as `unmapped_off`) when they appear alongside a
# mapped leaf. Derived from the Open Food Facts dump via
# evidence/cat3-offmap-405/derive_off_ancestors.py: a tag U is an ancestor of a
# mapped tag T when U precedes T in >=90% of chains containing both (>=3
# chains); the union over all mapped tags, restricted to tags observed among
# the top10k EANs. Some entries are themselves mapped tags (a mapped tag can
# ancestor another mapped tag); off_map takes precedence, so that is harmless.
OFF_ANCESTORS = {
    "en:Aperitiefhapjes",
    "en:Chips",
    "en:alcoholic-beverages",
    "en:appetizers",
    "en:aromatic-plants",
    "en:artificially-sweetened-beverages",
    "en:baby-drinks",
    "en:baby-foods",
    "en:bars",
    "en:bee-products",
    "en:beef",
    "en:beef-and-its-products",
    "en:beers",
    "en:berries",
    "en:beverage-preparations",
    "en:beverages",
    "en:beverages-and-beverages-preparations",
    "en:biscuits",
    "en:biscuits-and-cakes",
    "en:biscuits-and-crackers",
    "en:bodybuilding-supplements",
    "en:bonbons",
    "en:breads",
    "en:breakfast-cereals",
    "en:breakfasts",
    "en:cakes",
    "en:candies",
    "en:canned-fishes",
    "en:canned-foods",
    "en:canned-meals",
    "en:canned-plant-based-foods",
    "en:canned-seafood",
    "en:capsules",
    "en:carbonated-drinks",
    "en:carbonated-fruit-soft-drink",
    "en:carbonated-soft-drinks-without-fruit-juice",
    "en:carbonated-waters",
    "en:cereal-bars",
    "en:cereal-based-dishes",
    "en:cereal-based-drinks",
    "en:cereal-flours",
    "en:cereal-grains",
    "en:cereal-pastas",
    "en:cereal-semolinas",
    "en:cereals-and-potatoes",
    "en:cereals-and-their-products",
    "en:cheeses",
    "en:chicken-and-its-products",
    "en:chips-and-fries",
    "en:chocolate-bars",
    "en:chocolate-based-cakes",
    "en:chocolate-biscuits",
    "en:chocolate-candies",
    "en:chocolate-covered-nuts-and-fruits",
    "en:chocolate-desserts",
    "en:chocolate-milks",
    "en:chocolate-molds",
    "en:chocolates",
    "en:christmas-foods-and-drinks",
    "en:cocoa-and-chocolate-powders",
    "en:cocoa-and-its-products",
    "en:cocoa-powders",
    "en:coconuts-and-their-products",
    "en:coffee-beans",
    "en:coffee-drinks",
    "en:coffees",
    "en:colas",
    "en:condiments",
    "en:confectioneries",
    "en:cooked-charcuterie",
    "en:cooking-helpers",
    "en:corn-chips",
    "en:cow-cheeses",
    "en:crackers-appetizers",
    "en:cream-cheeses",
    "en:creams",
    "en:crisps",
    "en:culinary-plants",
    "en:dairies",
    "en:dairy-desserts",
    "en:dairy-drinks",
    "en:dairy-substitutes",
    "en:dark-chocolates",
    "en:dehydrated-beverages",
    "en:dessert-mixes",
    "en:desserts",
    "en:diet-beverages",
    "en:diet-sodas",
    "en:dietary-supplements",
    "en:dips",
    "en:distilled-beverages",
    "en:dried-meals",
    "en:dried-plant-based-foods",
    "en:dried-products",
    "en:dried-products-to-be-rehydrated",
    "en:durum-wheat-pasta",
    "en:easter-foods-and-drinks",
    "en:eaux-de-vie",
    "en:evaporated-milks",
    "en:extruded-cereals",
    "en:farming-products",
    "en:fats",
    "en:fatty-fishes",
    "en:fermented-dairy-desserts",
    "en:fermented-dairy-desserts-with-fruits",
    "en:fermented-drinks",
    "en:fermented-foods",
    "en:fermented-milk-drinks",
    "en:fermented-milk-products",
    "en:festive-foods",
    "en:filled-biscuits",
    "en:fishes",
    "en:fishes-and-their-products",
    "en:flakes",
    "en:flavoured-milks",
    "en:flavoured-soft-drinks",
    "en:flours",
    "en:food-additives",
    "en:fresh-cheeses",
    "en:fresh-foods",
    "en:fresh-plant-based-foods",
    "en:fromages-blancs-petit-suisses-and-skyr",
    "en:frozen-desserts",
    "en:frozen-foods",
    "en:frozen-fruits",
    "en:frozen-plant-based-foods",
    "en:frozen-sticks",
    "en:frozen-vegetables",
    "en:fruit-and-vegetable-preserves",
    "en:fruit-based-beverages",
    "en:fruit-based-foods",
    "en:fruit-based-foods-and-beverages",
    "en:fruit-confectioneries",
    "en:fruit-juices",
    "en:fruit-nectars",
    "en:fruit-preserves",
    "en:fruit-sodas",
    "en:fruit-soft-drinks",
    "en:fruit-yogurts",
    "en:fruits",
    "en:fruits-and-vegetables-based-foods",
    "en:fruits-based-foods",
    "en:functional-drinks",
    "en:hard-liquors",
    "en:hazelnuts",
    "en:herbal-teas",
    "en:herbs-and-spices",
    "en:hot-beverages",
    "en:ice-creams-and-sorbets",
    "en:instant-beverages",
    "en:jams",
    "en:juices-and-nectars",
    "en:leaf-vegetables",
    "en:legume-seeds",
    "en:legumes",
    "en:legumes-and-their-products",
    "en:meals",
    "en:meals-with-beef",
    "en:meals-with-fish",
    "en:meals-with-meat",
    "en:meat-preparations",
    "en:meats",
    "en:meats-and-their-products",
    "en:milk-substitutes",
    "en:milks",
    "en:milks-liquid-and-powder",
    "en:non-alcoholic-beverages",
    "en:non-dairy-desserts",
    "en:noodles",
    "en:nuts",
    "en:nuts-and-their-products",
    "en:olive-tree-products",
    "en:pasta-dishes",
    "en:pastas",
    "en:pastas-and-dumplings",
    "en:pastry-helpers",
    "en:pate",
    "en:pestos",
    "en:pickles",
    "en:plain-fermented-dairy-desserts",
    "en:plain-yogurts",
    "en:plant-based-beverages",
    "en:plant-based-foods",
    "en:plant-based-foods-and-beverages",
    "en:plant-based-milk-alternatives",
    "en:plant-based-pickles",
    "en:plant-based-spreads",
    "en:popcorn",
    "en:pork-and-its-products",
    "en:potato-crisps",
    "en:potatoes-and-their-products",
    "en:poultries",
    "en:premixed-alcoholic-beverages",
    "en:prepared-meats",
    "en:prepared-salads",
    "en:processed-vegetables",
    "en:products-for-specific-diets",
    "en:products-without-gluten",
    "en:puddings",
    "en:pulses",
    "en:pumpkin-and-squash-plant-products",
    "en:rice-dishes",
    "en:rices",
    "en:rillettes",
    "en:salads-with-egg-or-meat-or-fish",
    "en:salted-spreads",
    "en:salty-snacks",
    "en:salty-snacks-made-from-potato",
    "en:sandwiches",
    "en:sauces",
    "en:sausages",
    "en:seafood",
    "en:seeds",
    "en:skyrs",
    "en:snacks",
    "en:snacks-and-desserts-for-babies",
    "en:sodas",
    "en:soft-cheeses",
    "en:soft-drinks",
    "en:soups",
    "en:specific-products",
    "en:spices",
    "en:spreads",
    "en:spring-waters",
    "en:stuffed-pastas",
    "en:sugar-substitutes",
    "en:sweet-snacks",
    "en:sweet-spreads",
    "en:sweeteners",
    "en:syrups",
    "en:teas",
    "en:toasts",
    "en:tomatoes-and-their-products",
    "en:tunas",
    "en:unsweetened-beverages",
    "en:vegan-products",
    "en:vegetable-based-foods-and-beverages",
    "en:vegetable-fats",
    "en:vegetable-oils",
    "en:vegetables",
    "en:vegetables-based-foods",
    "en:waters",
    "en:wines",
    "en:wines-from-france",
    "en:yogurt-drinks",
    "en:yogurts",
    "fr:charcuteries-diverses",
}

Decision = tuple[str | None, str | None, float, str | None]


def fold(value: str) -> str:
    value = unicodedata.normalize("NFKD", value.lower().replace("đ", "d"))
    value = "".join(c for c in value if not unicodedata.combining(c))
    value = re.sub(r"(?<=\d),(?=\d)", ".", value)
    value = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", value)
    return re.sub(r"[^a-z0-9&.]+", " ", value).strip()


def phrase_pattern(phrase: str) -> re.Pattern[str]:
    phrase = " ".join(fold(phrase).split())
    if not phrase:
        raise ValueError("taxonomy contains an empty phrase")
    last_token = phrase.rsplit(" ", 1)[-1]
    boundary = (
        r"(?![a-z0-9&])"
        if len(last_token) <= 4 and not re.search(r"\.\d", last_token)
        else ""
    )
    return re.compile(r"(?<![a-z0-9&])" + re.escape(phrase) + boundary)


class Classifier:
    def __init__(self, leaves: list[dict[str, Any]], off_map: dict[str, str]):
        self.off_map = off_map
        self.leaves = {leaf["id"]: leaf for leaf in leaves}
        if not leaves or len(self.leaves) != len(leaves):
            raise ValueError("taxonomy needs unique leaf IDs")
        if off_map.keys() & {""} or set(off_map.values()) - self.leaves.keys():
            raise ValueError("OFF map contains a blank tag or unknown leaf")
        self.non_food_leaves = {
            leaf_id
            for leaf_id, leaf in self.leaves.items()
            if "non_food" in leaf.get("flags", [])
        }
        self.rules = [
            (
                leaf["id"],
                leaf["parent"] not in WEAK_PARENTS,
                [(len(fold(p)), phrase_pattern(p)) for p in leaf["inc"]],
                [phrase_pattern(p) for p in leaf.get("exc", [])],
            )
            for leaf in leaves
        ]

    def __call__(self, name: str, retailer_category: str, off_tags: str) -> Decision:
        name = " ".join(fold(name).split())
        categories = {
            " ".join(fold(part).split()) for part in retailer_category.split(";")
        }
        food, non_food = bool(categories & FOOD), bool(categories & NON_FOOD)
        if food and non_food:
            return None, None, 0, "retailer_conflict"
        allowed = self.leaves.keys()
        if food != non_food:
            allowed = (
                self.non_food_leaves if non_food else allowed - self.non_food_leaves
            )
        tags = {tag for tag in map(str.strip, re.split(r"[;,]", off_tags)) if tag}
        unmapped_tags = tags - self.off_map.keys()
        if unmapped_tags - OFF_ANCESTORS:
            return None, None, 0, "unmapped_off"
        off = {self.off_map[tag] for tag in tags if tag in self.off_map}
        if off - allowed:
            return None, None, 0, "retailer_off_conflict"
        if len(off) > 1:
            return None, None, 0, "ambiguous_off"

        best: tuple[bool, int] | None = None
        winners: set[str] = set()
        for leaf_id, strong, includes, excludes in self.rules:
            if leaf_id not in allowed or any(regex.search(name) for regex in excludes):
                continue
            length = max(
                (size for size, regex in includes if regex.search(name)), default=0
            )
            if not length:
                continue
            score = strong, length
            if best is None or score > best:
                best, winners = score, {leaf_id}
            elif score == best:
                winners.add(leaf_id)

        if off:
            if winners and winners != off:
                return None, None, 0, "off_rule_conflict"
            return next(iter(off)), "off", 0.9, None
        if len(winners) == 1:
            return next(iter(winners)), "rule", 0.8, None
        return None, None, 0, "ambiguous_rule" if winners else "no_match"


def evaluate(
    path: Path,
    labels: dict[int, str | None],
    candidates: dict[int, Decision],
    previous: dict[int, str | None],
    has_baseline: bool,
) -> dict[str, Any]:
    regressions = [
        pid
        for pid, leaf in labels.items()
        if pid in previous and previous[pid] == leaf and candidates[pid][0] != leaf
    ]
    if regressions:
        raise ValueError(
            f"{path.name}: regression on {len(regressions)} labelled products"
        )
    return {
        "cases": len(labels),
        "baseline_correct": (
            sum(
                pid in previous and previous[pid] == leaf
                for pid, leaf in labels.items()
            )
            if has_baseline
            else None
        ),
        "candidate_correct": sum(
            candidates[pid][0] == leaf for pid, leaf in labels.items()
        ),
        "regressions": len(regressions),
    }


async def scratch_only(conn: asyncpg.Connection) -> None:
    if not SCRATCH.fullmatch(await conn.fetchval("SELECT current_database()")):
        raise ValueError("product category writes require a scratch database")


async def lock_head(conn: asyncpg.Connection) -> int | None:
    return (
        await conn.fetchrow(
            "SELECT batch_id FROM public.product_category_head WHERE singleton FOR UPDATE"
        )
    )["batch_id"]


async def build(
    conn: asyncpg.Connection,
    classify: Classifier,
    source: Path,
    reference: Path,
    holdout: Path,
) -> dict[str, Any]:
    await scratch_only(conn)
    candidates: dict[int, Decision] = {}
    with source.open(newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        if reader.fieldnames != ["product_id", "name", "retailer_category", "off_tags"]:
            raise ValueError("invalid source CSV header")
        for row in reader:
            pid = int(row["product_id"])
            if pid <= 0 or pid in candidates:
                raise ValueError("source needs unique positive product IDs")
            candidates[pid] = classify(
                row["name"], row["retailer_category"], row["off_tags"]
            )

    evaluations = {}
    for split, path in (("reference", reference), ("holdout", holdout)):
        raw = path.read_bytes()
        labels = {int(pid): leaf for pid, leaf in json.loads(raw).items()}
        if not labels or labels.keys() - candidates.keys():
            raise ValueError(f"{split} must be nonempty and covered by the source")
        if any(
            leaf is not None and leaf not in classify.leaves for leaf in labels.values()
        ):
            raise ValueError(f"{split} contains an unknown leaf")
        evaluations[split] = path, labels, hashlib.sha256(raw).hexdigest()
    if evaluations["reference"][1].keys() & evaluations["holdout"][1].keys():
        raise ValueError("reference and holdout overlap")

    assignments = []
    quarantine = []
    for pid, (leaf, provenance, confidence, reason) in candidates.items():
        if reason is None:
            assignments.append((pid, leaf, provenance, Decimal(str(confidence))))
        else:
            quarantine.append((pid, reason))
    report: dict[str, Any] = {
        "products": len(candidates),
        "assigned": len(assignments),
        "quarantined": len(quarantine),
        "provenance": dict(Counter(row[2] for row in assignments)),
        "reasons": dict(Counter(row[1] for row in quarantine)),
    }
    eval_ids = [pid for _, labels, _ in evaluations.values() for pid in labels]
    async with conn.transaction():
        parent = await lock_head(conn)
        if parent is not None:
            frozen_reference = await conn.fetchval(
                """
                SELECT report->'reference'->>'sha256'
                FROM public.product_category_batch WHERE id = $1
                """,
                parent,
            )
            if evaluations["reference"][2] != frozen_reference:
                raise ValueError(
                    "frozen reference digest differs from the active batch"
                )
        previous = {
            row["product_id"]: row["leaf_id"]
            for row in await conn.fetch(
                """
                SELECT product_id, leaf_id FROM public.product_category_active
                WHERE product_id = ANY($1::integer[])
                UNION ALL
                SELECT product_id, NULL FROM public.product_category_quarantine_active
                WHERE product_id = ANY($1::integer[])
                """,
                eval_ids,
            )
        }
        for split, (path, labels, digest) in evaluations.items():
            report[split] = {
                "sha256": digest,
                **evaluate(path, labels, candidates, previous, parent is not None),
            }
        batch_id = await conn.fetchval(
            "INSERT INTO public.product_category_batch (previous_id, report) VALUES ($1, $2) RETURNING id",
            parent,
            json.dumps(report),
        )
        await conn.copy_records_to_table(
            "product_category",
            schema_name="public",
            columns=("batch_id", "product_id", "leaf_id", "provenance", "confidence"),
            records=((batch_id, *row) for row in assignments),
        )
        await conn.copy_records_to_table(
            "product_category_quarantine",
            schema_name="public",
            columns=("batch_id", "product_id", "reason"),
            records=((batch_id, *row) for row in quarantine),
        )
        await conn.execute(
            "UPDATE public.product_category_head SET batch_id = $1", batch_id
        )
    return {"batch_id": batch_id, "previous_batch_id": parent, **report}


async def rollback(conn: asyncpg.Connection, expected_batch_id: int) -> int | None:
    await scratch_only(conn)
    async with conn.transaction():
        active = await lock_head(conn)
        if active != expected_batch_id:
            raise ValueError("rollback target is not the active batch")
        parent = await conn.fetchval(
            "SELECT previous_id FROM public.product_category_batch WHERE id = $1",
            active,
        )
        await conn.execute(
            "UPDATE public.product_category_head SET batch_id = $1", parent
        )
    return parent


async def run(args: argparse.Namespace) -> dict[str, Any]:
    dsn = os.environ["CJENA_CATEGORY_SCRATCH_DSN"]
    url = urlsplit(dsn)
    database = unquote(url.path.removeprefix("/"))
    if url.scheme not in {"postgresql", "postgres"} or not SCRATCH.fullmatch(database):
        raise ValueError("DSN must explicitly name a scratch database")
    conn = await asyncpg.connect(dsn, database=database)
    try:
        if args.command == "init":
            await scratch_only(conn)
            await conn.execute(DDL.read_text(encoding="utf-8"))
            return {"initialized": True}
        if args.command == "rollback":
            return {"active_batch_id": await rollback(conn, args.batch_id)}
        taxonomy = yaml.safe_load(args.taxonomy.read_text(encoding="utf-8"))
        off_map = (
            yaml.safe_load(args.off_map.read_text(encoding="utf-8"))
            if args.off_map
            else {}
        )
        return await build(
            conn,
            Classifier(taxonomy["leaves"], off_map),
            args.source,
            args.reference,
            args.holdout,
        )
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init")
    commands.add_parser("rollback").add_argument("batch_id", type=int)
    builder = commands.add_parser("build")
    for option in ("taxonomy", "source", "reference", "holdout"):
        builder.add_argument(f"--{option}", type=Path, required=True)
    builder.add_argument("--off-map", type=Path)
    print(json.dumps(asyncio.run(run(parser.parse_args())), sort_keys=True))


if __name__ == "__main__":
    main()
