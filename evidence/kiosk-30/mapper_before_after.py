#!/usr/bin/env python3
"""Measured before/after for cjena-hr#30: run the job repo's offline town
mapper (cjena_etl/towns.py, deterministic, no network) twice against
identical inputs, differing only in enrichment/stores.csv:

  before = the registry at this branch's git HEAD (736 kiosk rows empty)
  after  = the fixed working-tree registry (city/address/zipcode filled)

Outputs go to evidence/kiosk-30/ so the job repo's official data/mapping
files are never touched (that is the mapping lane's file, cjena-hr#69).
"""

from __future__ import annotations

import csv
import importlib.util
import sys
from collections import Counter
from pathlib import Path

JOB_ROOT = Path("/home/tomi/Research/jobs/2026-12-06-cjena-hr")
sys.path.insert(0, str(JOB_ROOT))
spec = importlib.util.spec_from_file_location(
    "towns", JOB_ROOT / "cjena_etl" / "towns.py"
)
assert spec is not None and spec.loader is not None
towns = importlib.util.module_from_spec(spec)
sys.modules["towns"] = towns
spec.loader.exec_module(towns)

EV = Path(__file__).resolve().parent


def run(registry: Path, prefix: str) -> None:
    # The mapper module is loaded dynamically, so ty cannot resolve its
    # attributes statically; setattr/getattr keep the script type-clean
    # without weakening the check (the attributes exist - the run below
    # fails loudly otherwise).
    setattr(towns, "STORES_CSV", registry)
    setattr(towns, "OUT_STORE_TOWN", EV / f"{prefix}_store_town.csv")
    setattr(towns, "OUT_RESIDUAL", EV / f"{prefix}_residual.csv")
    setattr(towns, "OUT_AUDIT", EV / f"{prefix}_mapping_audit.csv")
    assert getattr(towns, "selftest")() == [], "mapper selftest failed"
    getattr(towns, "run")()


def kiosk_stats(path: Path) -> dict:
    rows = [
        r for r in csv.DictReader(open(path)) if r["chain_code"] in ("tisak", "inovine")
    ]
    return {
        "rows": len(rows),
        "methods": dict(Counter(r["method"] for r in rows)),
        "confidence": dict(Counter(r["confidence"] for r in rows)),
        "empty_city": sum(1 for r in rows if not r["city"].strip()),
    }


run(EV / "registry_before.csv", "before")
run(Path(__file__).resolve().parents[2] / "enrichment" / "stores.csv", "after")

bt = {
    (r["chain_code"], r["store_code"]): r
    for r in csv.DictReader(open(EV / "before_store_town.csv"))
    if r["chain_code"] in ("tisak", "inovine")
}
at = {
    (r["chain_code"], r["store_code"]): r
    for r in csv.DictReader(open(EV / "after_store_town.csv"))
    if r["chain_code"] in ("tisak", "inovine")
}
changed = [k for k in bt if bt[k]["town_slug"] != at[k]["town_slug"]]
print("kiosk rows (736)")
print("before:", kiosk_stats(EV / "before_store_town.csv"))
print("after: ", kiosk_stats(EV / "after_store_town.csv"))
print("rows whose town changed:", len(changed))
print(
    f"conf>=0.98: before {sum(1 for r in bt.values() if float(r['confidence']) >= 0.98)}"
    f" -> after {sum(1 for r in at.values() if float(r['confidence']) >= 0.98)}"
)
for p in ("before_store_town.csv", "after_store_town.csv"):
    rows = list(csv.DictReader(open(EV / p)))
    print(
        p,
        "geocode rows across all chains:",
        sum(1 for r in rows if r["method"] == "geocode"),
        "of",
        len(rows),
    )
