"""Scratch evidence run for the Ljekarna Varaždinske županije adapter (#431).

Runs VzzCrawler against the live site and prints the store/product/price
counts that feed the EXPECTED entry in crawler/cli/daily.py. This is a
read-only network fetch of the chain's published price lists; it writes
nothing except this transcript.

The chain publishes each morning (~07:00 h); when today's files are not
out yet, the run uses the newest date the published index carries.

Run:  uv run --frozen python evidence/vzz-431/scratch_counts.py
"""

import datetime
import logging
import re
import sys
from pathlib import Path

# Run from anywhere: put the repo root on the path so `crawler` imports.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crawler.store.vzz import VzzCrawler

logging.basicConfig(level=logging.INFO)

crawler = VzzCrawler()

# Pick the newest published date on the live index (the chain publishes in
# the morning; today's files may not be out yet at run time). The date
# sections carry their date as the heading id.
html = crawler.fetch_text(crawler.INDEX_URL, encodings=["utf-8"])
dates = re.findall(r'id="d-(\d{4}-\d{2}-\d{2})"', html)
newest = max(dates)
run_date = datetime.date.fromisoformat(newest)
print(f"=== vzz-431 live counts (run date {run_date:%Y-%m-%d}) ===")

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
        f"  {s.store_id:6s} {s.name:45s} {s.zipcode or '':8s} "
        f"{s.city or '':25s} {len(s.items)} items"
    )
