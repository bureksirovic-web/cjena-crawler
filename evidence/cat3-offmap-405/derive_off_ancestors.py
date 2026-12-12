"""Derive the OFF hierarchy-ancestor tag set used by Classifier.__call__.

off_map.yaml stays a flat tag->leaf map, so knowledge of which OFF tags are
mere hierarchy ancestors (and must therefore be tolerated, not quarantined as
`unmapped_off`) lives in scripts/ai0/category_batch.py as OFF_ANCESTORS.

Derivation (data-driven, from the Open Food Facts dump + top10k join):
  For every tag that off_map.yaml maps to a leaf, collect its OFF ancestors
  (tag U is an ancestor of T when U precedes T in >=90% of chains containing
  both and the pair appears in >=3 chains). Union those ancestors, then keep
  only the ones actually observed among the top10k EANs (the only tags the
  batch classifier ever sees). The result is a conservative ancestor set:
  broad categories like en:dairies/en:snacks/en:cereal-grains/en:coffees are
  included; leaf tags are excluded unless they genuinely ancestor another
  mapped tag.

Run:  python3 derive_off_ancestors.py   (prints the OFF_ANCESTORS literal)
"""

import csv
import gzip
from collections import defaultdict

OFF = (
    "/home/tomi/Research/jobs/2026-12-06-cjena-hr/off-data/"
    "en.openfoodfacts.org.products.csv.gz"
)
TOP = "/home/tomi/Research/jobs/2026-12-06-cjena-hr/categories-20261211/top10k.csv"

# Tags that data/off_map.yaml maps to a leaf (probe set for ancestor search).
MAPPED = [
    "en:skyrs",
    "en:plain-skyrs",
    "en:rices",
    "en:beers",
    "en:lagers",
    "en:instant-coffees",
    "en:coffee-capsules",
    "en:crisps",
    "en:chips",
    "en:potato-crisps",
    "en:pastas",
    "en:dry-pastas",
    "en:waters",
    "en:spring-waters",
    "en:mineral-waters",
    "en:fruit-juices",
    "en:colas",
    "en:energy-drinks",
    "en:teas",
    "en:herbal-teas",
    "en:soups",
    "en:canned-tunas",
    "en:jams",
    "en:milk-chocolates",
    "en:dark-chocolates",
    "en:chocolates",
    "en:ice-creams",
    "en:biscuits",
]

ean_set = set()
with open(TOP, newline="", encoding="utf-8", errors="replace") as f:
    for row in csv.reader(f):
        if len(row) >= 2 and row[1].strip():
            ean_set.add(row[1].strip())

observed = set()
chains = []
with gzip.open(OFF, "rt", encoding="utf-8") as f:
    reader = csv.reader(f, delimiter="\t")
    header = next(reader)
    ci, ti = header.index("code"), header.index("categories_tags")
    for row in reader:
        if len(row) <= ti:
            continue
        tags = [t.strip() for t in row[ti].split(",") if t.strip()]
        if not tags:
            continue
        chains.append(tags)
        if len(row) > ci and row[ci].strip() in ean_set:
            observed.update(tags)

co = defaultdict(lambda: [0, 0])  # (ancestor, descendant) -> [before, after]
for chain in chains:
    pos = {}
    for i, t in enumerate(chain):
        pos.setdefault(t, i)
    for t in set(chain):
        for u in set(chain) - {t}:
            pair = co[(u, t)]
            if pos[u] < pos[t]:
                pair[0] += 1
            else:
                pair[1] += 1

union = set()
for mapped_tag in MAPPED:
    for (u, t), (before, after) in co.items():
        if t == mapped_tag and before >= 3 and before / (before + after) >= 0.90:
            if u in observed:
                union.add(u)

print(f"# {len(union)} ancestor tags (co-occurrence union, observed in top10k)")
for tag in sorted(union):
    print(f'    "{tag}",')
