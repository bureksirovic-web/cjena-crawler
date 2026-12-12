"""Live measurement of the shibenik chain for daily.py EXPECTED counts.

Downloads every branch file the index publishes for the requested date
and counts stores, distinct product_ids and kept price rows. Mirrors the
jagatic/zadar/vukovic scratch_counts pattern (evidence/jagatic-434,
evidence/zadar-433, evidence/vukovic-444).

Run from the repo root with the pinned rig interpreter:
    <venv>/bin/python -B evidence/shibenik-435/scratch_counts.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import datetime  # noqa: E402

from crawler.store.shibenik import SibenikCrawler  # noqa: E402

crawler = SibenikCrawler()
date = datetime.date.today()
print(f"requested date: {date}")

n_stores = 0
n_prices = 0
product_ids = set()
for store in crawler.iter_stores(date):
    n_stores += 1
    n = len(store.items)
    n_prices += n
    for p in store.items:
        product_ids.add(p.product_id)
    print(f"{store.store_id}: rows={n} name={store.name!r}")

print(
    f"n_stores={n_stores} n_products(distinct sifra)={len(product_ids)} "
    f"n_prices(rows kept)={n_prices}"
)
