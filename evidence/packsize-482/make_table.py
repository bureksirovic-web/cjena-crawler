"""Build the #482 BEFORE/AFTER staple-set table (name, pack, €/kg|l|kom)."""

import json
import sys

sys.path.insert(0, ".")
from service.pack_size import canonicalise_pack, QuantityFamily

BASE_UNIT = {"mass": "kg", "volume": "L", "piece": "kom"}
LABEL = {"kg": "€/kg", "L": "€/l", "kom": "€/kom"}

QUERIES = [
    "mlijeko",
    "kruh",
    "jaja",
    "ulje",
    "secjer",
    "brasno",
    "kava",
    "toaletni_papir",
    "deterdzent",
    "pelene",
    "cokolino",
    "cedevita",
    "coca_cola",
]


def fmt(pack_row):
    """One line: chain | name | canonical pack | before label | after label."""
    ch = pack_row
    name = ch.get("name") or "?"
    cp = canonicalise_pack(name=name, quantity=ch.get("quantity"), unit=ch.get("unit"))
    if not cp.trusted or cp.family is None or cp.size is None:
        return None
    size = float(cp.size)
    canon = f"{size:g} {'kg' if cp.family is QuantityFamily.MASS else 'l' if cp.family is QuantityFamily.VOLUME else 'kom'}"
    # BEFORE: what the old code published (unit/base_quantity/unit_price_min as captured)
    bu = ch.get("before_unit")
    bbq = ch.get("before_base_quantity")
    bup = ch.get("before_unit_price_min")
    before = f"unit={bu or '?'}, bq={bbq}, up={bup}"
    au = ch.get("unit")
    abq = ch.get("base_quantity")
    aup = ch.get("unit_price_min")
    after = f"{au}, bq={abq}, up={round(aup, 2) if aup else None} {LABEL.get(au, '')}"
    return f"| {ch.get('chain')} | {name} | {canon} | {before} | {after} |"


def load(tag, q, t):
    return json.load(open(f"evidence/packsize-482/{tag}_search_{q}_{t}.json"))


lines = []
for q in QUERIES:
    for t in ("djakovo", "zagreb"):
        b = {p["ean"]: p for p in load("before", q, t)["products"]}
        a = {p["ean"]: p for p in load("after", q, t)["products"]}
        lines.append(f"\n### {q} — {t}\n")
        lines.append(
            "| chain | name | canonical pack | BEFORE (unit, base_quantity, unit_price) | AFTER (unit, base_quantity, unit_price, label) |"
        )
        lines.append("|---|---|---|---|---|")
        shown = 0
        for ean, pa in a.items():
            pb = b.get(ean)
            if not pb:
                continue
            for cha in pa["chains"]:
                chb = next(
                    (c for c in pb["chains"] if c["chain"] == cha["chain"]), None
                )
                if not chb:
                    continue
                merged = dict(cha)
                merged["before_unit"] = chb.get("unit")
                merged["before_base_quantity"] = chb.get("base_quantity")
                merged["before_unit_price_min"] = chb.get("unit_price_min")
                row = fmt(merged)
                if row and shown < 6:
                    lines.append(row)
                    shown += 1
        if shown == 0:
            lines.append("| — | (no comparable rows) | — | — | — |")

open("evidence/packsize-482/staple_table_before_after.md", "w").write(
    "\n".join(lines) + "\n"
)
print("written", len(lines), "lines")
