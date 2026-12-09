"""Evidence run for cjena-hr#966: full Joukhadar crawl, all branches.

Counts stores and products per branch and writes the summary next to
this script (crawl-summary.txt). Not part of the package; the adapter
itself is crawler/store/joukhadar.py.
"""

import datetime
import logging
from pathlib import Path

from crawler.store.joukhadar import JoukhadarCrawler

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

out = Path(__file__).parent / "crawl-summary.txt"
lines = []
crawler = JoukhadarCrawler()
stores = crawler.get_all_products(datetime.date(2026, 12, 9))
total_products = 0
for store in stores:
    lines.append(f"{store.store_id}\t{store.name}\t{len(store.items)}")
    total_products += len(store.items)
lines.append(f"TOTAL\t{len(stores)} stores\t{total_products} products")
lines.append(f"requests_made\t{crawler.requests_made}")
out.write_text("\n".join(lines) + "\n", encoding="utf-8")
print("\n".join(lines))
