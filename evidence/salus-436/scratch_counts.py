"""Live measurement of the salus chain for daily.py EXPECTED counts.

Downloads every branch goods file the index publishes for the newest
published date and counts stores, distinct product_ids and kept price
rows. Mirrors the vzz/zadar/jagatic scratch_counts pattern (evidence/
vzz-431, evidence/zadar-433, evidence/jagatic-434). The robots.txt gate
is active (the adapter's fetch_polite / fetch_price_file path), and the
base throttles per host at REQUEST_DELAY.

Run from the repo root:
    uv run python -B evidence/salus-436/scratch_counts.py [YYYY-MM-DD]
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import datetime  # noqa: E402

from crawler.store.salus import SalusCrawler  # noqa: E402

crawler = SalusCrawler()

# The platform keeps the last 30 days; walk back from the requested date
# (default: today) to the newest date that publishes goods files, so the
# measurement is against a real published date, not an empty gap.
requested = datetime.date.today()
if len(sys.argv) > 1:
    requested = datetime.date.fromisoformat(sys.argv[1])

date = requested
for _ in range(30):
    try:
        stores = list(crawler.iter_stores(date))
        break
    except Exception as e:
        print(f"{date}: no goods files ({e}); stepping back")
        date -= datetime.timedelta(days=1)
else:
    print(f"No salus price lists in the last 30 days before {requested}")
    raise SystemExit(1)

print(f"measured date: {date}")
n_stores = 0
n_prices = 0
product_ids = set()
for store in stores:
    n_stores += 1
    n = len(store.items)
    n_prices += n
    for p in store.items:
        product_ids.add(p.product_id)
    print(
        f"{store.store_id}: rows={n} name={store.name!r} "
        f"city={store.city!r} zip={store.zipcode!r}"
    )

print(
    f"n_stores={n_stores} n_products(distinct sifra)={len(product_ids)} "
    f"n_prices(rows kept)={n_prices}"
)
