"""Scratch evidence run for the Ljekarne Prima Pharme adapter (#429).

Runs PrimapharmeCrawler against the live site for a given date and prints
the store/product/price counts that feed the EXPECTED entry in
crawler/cli/daily.py, plus the exact post-dedupe counts as ChainWriter
writes them (prices.csv has at most one row per (store_id, product_id)).
Read-only network fetch of the chain's published price lists; writes
nothing except this transcript.

Run:  uv run --frozen python evidence/primapharme-429/scratch_counts.py 20261211
"""

import datetime
import logging
import sys
import tempfile
from pathlib import Path

# Run from anywhere: put the repo root on the path so `crawler` imports.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crawler.store.output import ChainWriter  # noqa: E402
from crawler.store.primapharme import PrimapharmeCrawler  # noqa: E402

logging.basicConfig(level=logging.INFO)

date_arg = sys.argv[1] if len(sys.argv) > 1 else None
if date_arg:
    run_date = datetime.date(int(date_arg[:4]), int(date_arg[4:6]), int(date_arg[6:]))
else:
    run_date = datetime.date.today()

crawler = PrimapharmeCrawler()
stores = list(crawler.iter_stores(run_date))

n_stores = len(stores)
n_prices = sum(len(s.items) for s in stores)
n_products = len({p.product_id for s in stores for p in s.items})

print("=== primapharme-429 live counts ===")
print(f"date       = {run_date}")
print(f"n_stores   = {n_stores}")
print(f"n_products = {n_products}  (unique product_id across stores)")
print(f"n_prices   = {n_prices}  (sum of items across stores)")
print()
for s in stores:
    print(
        f"  {s.store_id:>5s}  {s.city:20s} {s.zipcode:6s} "
        f"{s.street_address:32s} {len(s.items)} items"
    )

# Exact post-dedupe counts as ChainWriter writes them; these feed the
# EXPECTED entry in crawler/cli/daily.py.
with tempfile.TemporaryDirectory() as td:
    w = ChainWriter(Path(td))
    for s in stores:
        w.add(s)
    w.finish()
    print()
    print("=== ChainWriter post-dedupe counts ===")
    print(f"n_stores   = {w.n_stores}")
    print(f"n_products = {w.n_products}")
    print(f"n_prices   = {w.n_prices}  (prices.csv rows, after dedupe)")
    print(
        f"dups dropped: identical={w.n_dups_identical} "
        f"differing={w.n_dups_differing}"
    )