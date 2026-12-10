"""Scratch evidence run for the Ljekarna Čakovec adapter (issue #973).

Runs CakovecCrawler against the live site and prints the store/product/price
counts that feed the EXPECTED entry in crawler/cli/daily.py. This is a
read-only network fetch of the chain's published price lists; it writes
nothing except this transcript.

Run:  uv run --frozen python evidence/cakovec-973/scratch_counts.py
"""

import datetime
import logging
import sys
from pathlib import Path

# Run from anywhere: put the repo root on the path so `crawler` imports.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crawler.store.cakovec import CakovecCrawler

logging.basicConfig(level=logging.INFO)

crawler = CakovecCrawler()
stores = crawler.get_all_products(datetime.date.today())

n_stores = len(stores)
n_prices = sum(len(s.items) for s in stores)
n_products = len({p.product_id for s in stores for p in s.items})

print("=== cakovec-973 live counts ===")
print(f"n_stores   = {n_stores}")
print(f"n_products = {n_products}  (unique product_id across stores)")
print(f"n_prices   = {n_prices}  (sum of items across stores)")
print()
for s in stores:
    print(
        f"  {s.store_id:22s} {s.name:22s} {s.zipcode} {s.city:18s} {len(s.items)} items"
    )
