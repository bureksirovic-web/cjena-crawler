"""Scratch evidence run for the Ljekarne Zagrebačke županije adapter (#430).

Runs LjzzCrawler against the live site and prints the store/product/price
counts that feed the EXPECTED entry in crawler/cli/daily.py. This is a
read-only network fetch of the chain's published price lists; it writes
nothing except this transcript.

The chain publishes each morning (~07-08 h); when today's files are not
out yet, the run uses the newest date the published index carries.

Run:  uv run --frozen python evidence/ljzz-430/scratch_counts.py
"""

import datetime
import logging
import re
import sys
from pathlib import Path

# Run from anywhere: put the repo root on the path so `crawler` imports.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crawler.store.ljzz import LjzzCrawler

logging.basicConfig(level=logging.INFO)

crawler = LjzzCrawler()

# Pick the newest published date on the live index (the chain publishes in
# the morning; today's files may not be out yet at run time).
html = crawler.fetch_text(crawler.INDEX_URL, encodings=["utf-8"])
dates = set()
for m in re.finditer(r"_(\d{8})T\d{6}\.csv", html, re.IGNORECASE):
    dates.add(m.group(1))
for m in re.finditer(r"_(\d{8})_\d{4}\.csv", html, re.IGNORECASE):
    dates.add(m.group(1))
newest = max(dates)
run_date = datetime.date(int(newest[:4]), int(newest[4:6]), int(newest[6:8]))
print(f"=== ljzz-430 live counts (run date {run_date:%Y-%m-%d}) ===")

stores = crawler.get_all_products(run_date)

n_stores = len(stores)
n_prices = sum(len(s.items) for s in stores)
n_products = len({p.product_id for s in stores for p in s.items})

print(f"n_stores   = {n_stores}")
print(f"n_products = {n_products}  (unique product_id across stores)")
print(f"n_prices   = {n_prices}  (sum of items across stores)")
print()
for s in stores:
    print(
        f"  {s.store_id:6s} {s.name:30s} {s.zipcode or '':8s} "
        f"{s.city or '':20s} {len(s.items)} items"
    )
