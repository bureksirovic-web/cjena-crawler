"""BEFORE/AFTER contradiction count for cjena-hr #482 (read-only evidence).

For every chain row in the captured search results, canonicalise the pack
from the row's own name/quantity/unit (the fix's parser) and check what the
API published:
  - a row CONTRADICTS its name when the canonical pack is trusted and the
    published unit/base_quantity/unit_price label disagrees with it
    (wrong dimension, wrong size, or a label not equal to price/size).
Counted over all rows of all 26 captures, before and after.
"""

import json
import glob
import sys

sys.path.insert(0, ".")
from service.pack_size import canonicalise_pack

BASE = {"kg", "L", "kom"}


def check(tag):
    total = contra = trusted = 0
    examples = []
    for f in sorted(glob.glob(f"evidence/packsize-482/{tag}_search_*.json")):
        d = json.load(open(f))
        for p in d["products"]:
            for ch in p["chains"]:
                total += 1
                cp = canonicalise_pack(
                    name=ch.get("name"),
                    quantity=ch.get("quantity"),
                    unit=ch.get("unit"),
                    context=ch.get("chain"),
                )
                if not cp.trusted or cp.family is None or cp.size is None:
                    continue
                trusted += 1
                pub_unit = ch.get("unit")
                bq = ch.get("base_quantity")
                upm = ch.get("unit_price_min")
                mp = ch.get("min_price")
                size = float(cp.size)
                bad = []
                if (
                    pub_unit not in BASE
                    or pub_unit
                    != {"mass": "kg", "volume": "L", "piece": "kom"}[cp.family.value]
                ):
                    bad.append(f"unit={pub_unit!r} (name says {cp.family.value})")
                if bq is None or abs(bq - size) > max(abs(size), 1e-9) * 0.01 + 1e-9:
                    bad.append(f"base_quantity={bq} (name says {size})")
                if upm is not None and mp:
                    want = mp / size
                    if abs(upm - want) > want * 0.02 + 0.01:
                        bad.append(f"unit_price_min={upm} (price/size={want:.4f})")
                if bad:
                    contra += 1
                    if len(examples) < 8:
                        examples.append(
                            f"  {ch.get('chain')} | {ch.get('name')!r} | {'; '.join(bad)}"
                        )
    return total, trusted, contra, examples


for tag in ("before", "after"):
    total, trusted, contra, ex = check(tag)
    print(
        f"{tag.upper()}: {total} chain rows, {trusted} with a trusted name pack, {contra} contradicting their name"
    )
    for e in ex:
        print(e)
